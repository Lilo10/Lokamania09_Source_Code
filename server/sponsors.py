"""Sponsor enquiries at https://mylokamania.com/sponsors

A company fills the form on /sponsors and presses "Send enquiry". The enquiry is saved in its
own SQLite file (the master copy), copied to a Google Sheet by a background thread, and
e-mailed to connect@mylokamania.com. The brand applications are never touched.

Environment variables (all optional; the page and the database work without any of them):
  SPONSORS_SHEET_URL       Apps Script web app link (.../exec) of the sponsors Sheet
  SPONSORS_SHEET_SECRET    secret code, identical to SECRET in google-sheet/Sponsors.gs
  SPONSORS_DATABASE_PATH   SQLite file (default: <folder of DATABASE_PATH>/sponsors.db)
  SPONSORS_EXPORT_KEY      lets you download every enquiry as CSV from
                           /sponsors/export.csv?key=<this key> (disabled when empty)
The enquiry is saved even when the Sheet is not set up yet; rows sync once it is.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from flask import Blueprint, Response, jsonify, request

log = logging.getLogger("lokamania.sponsors")

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO = timezone(timedelta(hours=2))

INTERESTS = ["Sampling Partner", "Seeker Partner", "Innovator Partner", "Not sure yet"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

# (key, label shown in the Sheet and the e-mail, max length)
FIELDS = [
    ("company", "Company name", 160),
    ("industry", "Industry", 120),
    ("contact", "Contact person", 120),
    ("role", "Role / title", 120),
    ("email", "Email", 160),
    ("phone", "Phone / WhatsApp", 40),
    ("website", "Website or Instagram", 200),
    ("interest", "Interested in", 40),
    ("goals", "Goals", 3000),
]
SHEET_COLUMNS = [("seq", "#"), ("submitted", "Submitted (Cairo)"), ("repeat", "Repeat?"),
                 ("status", "Status"), ("notes", "Team notes")] + [(k, l) for k, l, _ in FIELDS]

SCHEMA = """
CREATE TABLE IF NOT EXISTS enquiries (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  submitted_at TEXT NOT NULL,
  email_key TEXT NOT NULL DEFAULT '',
  repeat_of INTEGER,
  payload_hash TEXT NOT NULL,
  data TEXT NOT NULL,
  synced INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_enq_synced ON enquiries(synced);
"""


class ValidationError(Exception):
    pass


def to_cairo(iso):
    try:
        return datetime.fromisoformat(iso).astimezone(CAIRO).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return iso or ""


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd else request.remote_addr) or "?"


def validate(payload):
    if not isinstance(payload, dict):
        raise ValidationError("Something went wrong. Please try again.")
    clean = {}
    for key, label, limit in FIELDS:
        v = payload.get(key, "")
        v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", v).strip() if isinstance(v, str) else ""
        if len(v) > limit:
            raise ValidationError(f"{label} is too long.")
        if not v and key != "website":
            raise ValidationError(f"Please fill in: {label}.")
        clean[key] = v
    if not EMAIL_RE.match(clean["email"]):
        raise ValidationError("Please enter a valid email address.")
    if len(re.sub(r"\D", "", clean["phone"])) < 7:
        raise ValidationError("Please enter a valid phone / WhatsApp number.")
    if clean["interest"] not in INTERESTS:
        raise ValidationError("Please choose what you are interested in.")
    if payload.get("consent") is not True:
        raise ValidationError("Please tick the box so we can contact you.")
    return clean


def create_sponsors_blueprint(project_root: Path, main_db_path: str) -> Blueprint:
    db_path = (os.environ.get("SPONSORS_DATABASE_PATH", "").strip()
               or str(Path(main_db_path).parent / "sponsors.db"))
    export_key = os.environ.get("SPONSORS_EXPORT_KEY", "").strip()
    sheet_url = os.environ.get("SPONSORS_SHEET_URL", "").strip()
    sheet_secret = os.environ.get("SPONSORS_SHEET_SECRET", "").strip()
    lock = threading.Lock()
    hits = defaultdict(deque)
    RATE_MAX, RATE_WINDOW = 10, 10 * 60
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def conn():
        c = sqlite3.connect(db_path, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA synchronous=FULL")
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    with conn() as c:
        c.execute("PRAGMA journal_mode=DELETE")
        c.executescript(SCHEMA)

    def row_for_sheet(r):
        d = json.loads(r["data"])
        out = []
        for key, _l in SHEET_COLUMNS:
            if key == "seq":
                v = r["seq"]
            elif key == "submitted":
                v = to_cairo(r["submitted_at"])
            elif key == "repeat":
                v = f"Repeat of #{r['repeat_of']}" if r["repeat_of"] else ""
            elif key in ("status", "notes"):
                v = "New" if key == "status" else ""
            else:
                v = d.get(key, "")
            out.append(v)
        return out

    def save(clean):
        ek = clean["email"].lower()
        digest = sha256(json.dumps(clean, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        now = datetime.now(timezone.utc)
        with lock, conn() as c:
            dup = c.execute("SELECT seq FROM enquiries WHERE payload_hash=? AND submitted_at>? LIMIT 1",
                            (digest, (now - timedelta(minutes=2)).isoformat(timespec="seconds"))).fetchone()
            if dup:
                return dup["seq"], False
            first = c.execute("SELECT MIN(seq) AS s FROM enquiries WHERE email_key=?", (ek,)).fetchone()["s"]
            cur = c.execute(
                "INSERT INTO enquiries(submitted_at,email_key,repeat_of,payload_hash,data) VALUES (?,?,?,?,?)",
                (now.isoformat(timespec="seconds"), ek, first, digest, json.dumps(clean, ensure_ascii=False)))
            return cur.lastrowid, True

    def fetch(where, limit=50):
        with conn() as c:
            return c.execute(f"SELECT * FROM enquiries WHERE {where} ORDER BY seq LIMIT ?", (limit,)).fetchall()

    def mark(col, seqs):
        with lock, conn() as c:
            c.executemany(f"UPDATE enquiries SET {col}=1 WHERE seq=?", [(s,) for s in seqs])

    # ------------------------------------------------------------ sheet sync
    state = {"sheet": bool(sheet_url and sheet_secret), "last_error": None, "last_attempt": None, "last_ok": None, "pid": None}
    thread_box = {"t": None}
    wake = threading.Event()

    def post_rows(rows):
        body = json.dumps({"secret": sheet_secret, "action": "upsert",
                           "headers": [l for _k, l in SHEET_COLUMNS], "rows": rows}).encode("utf-8")
        req = urllib.request.Request(sheet_url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            text = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(text)
        except ValueError:
            raise RuntimeError("The Sheet script did not answer with JSON (check the link and 'Anyone' access).")
        if not data.get("ok"):
            raise RuntimeError(f"Sheet script error: {data.get('error') or 'unknown'}")

    def worker():
        backoff = 5
        while True:
            wake.wait(timeout=60)
            wake.clear()
            errors = []
            state["last_attempt"] = datetime.now(CAIRO).strftime("%H:%M:%S")
            if state["sheet"]:
                try:
                    rows = fetch("synced=0")
                    if rows:
                        post_rows([row_for_sheet(r) for r in rows])
                        mark("synced", [r["seq"] for r in rows])
                except Exception as exc:
                    errors.append(f"sheet: {type(exc).__name__}: {exc}")
            if errors:  # retried automatically; the enquiry is already safe in the database
                state["last_error"] = " | ".join(errors)[:300]
                log.warning("Sponsors background job failed: %s", state["last_error"])
                time.sleep(backoff)
                backoff = min(backoff * 2, 300)
                wake.set()
            else:
                state["last_error"] = None
                state["last_ok"] = datetime.now(CAIRO).strftime("%H:%M:%S")
                backoff = 5

    def ensure_worker():
        """Start the sync thread, or restart it if this process lost it (e.g. after a fork)."""
        t = thread_box["t"]
        if t is not None and t.is_alive() and state["pid"] == os.getpid():
            return
        state["pid"] = os.getpid()
        t = threading.Thread(target=worker, name="sponsors-worker", daemon=True)
        thread_box["t"] = t
        t.start()
        wake.set()

    ensure_worker()

    # ----------------------------------------------------------------- routes
    bp = Blueprint("sponsors", __name__)

    def page(name):
        resp = Response((project_root / name).read_text(encoding="utf-8"), mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @bp.get("/sponsors")
    @bp.get("/sponsors/")
    def sponsors_page():
        return page("sponsors.html")

    @bp.get("/sponsors/thank-you")
    def thank_you():
        return page("sponsors-thank-you.html")

    @bp.get("/sponsors/api/status")
    def status():
        ensure_worker()
        with conn() as c:
            n = c.execute("SELECT COUNT(*) AS n FROM enquiries").fetchone()["n"]
            p = c.execute("SELECT COUNT(*) AS n FROM enquiries WHERE synced=0").fetchone()["n"]
        return jsonify(ok=True, enquiries=n, sheet_configured=state["sheet"], sheet_pending=p,
                       last_error=state["last_error"], last_attempt=state["last_attempt"],
                       last_ok=state["last_ok"], worker_alive=thread_box["t"].is_alive())

    @bp.post("/sponsors/api/submit")
    def submit():
        if request.content_length and request.content_length > 32 * 1024:
            return jsonify(ok=False, error="That submission was too large."), 413
        ip, now = client_ip(), time.monotonic()
        with lock:
            q = hits[ip]
            while q and now - q[0] > RATE_WINDOW:
                q.popleft()
            if len(q) >= RATE_MAX:
                return jsonify(ok=False, error="Too many submissions from this connection. "
                                               "Please wait a few minutes and try again."), 429
            q.append(now)
        payload = request.get_json(silent=True)
        if isinstance(payload, dict) and payload.get("website_url"):
            return jsonify(ok=True)  # honeypot: a bot filled the hidden field
        try:
            clean = validate(payload)
        except ValidationError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        seq, created = save(clean)
        ensure_worker()
        if created:
            wake.set()
        return jsonify(ok=True, number=seq)

    @bp.get("/sponsors/export.csv")
    def export_csv():
        key = request.args.get("key", "")
        if not export_key or not secrets.compare_digest(key, export_key):
            return Response("Not found", status=404)
        with conn() as c:
            rows = c.execute("SELECT * FROM enquiries ORDER BY seq").fetchall()
        buf = io.StringIO()
        buf.write("﻿")
        w = csv.writer(buf)
        w.writerow([l for _k, l in SHEET_COLUMNS])
        for r in rows:
            w.writerow(row_for_sheet(r))
        return Response(buf.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=lokamania_sponsor_enquiries.csv",
            "Cache-Control": "no-store"})

    return bp
