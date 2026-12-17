"""Shopper sign-ups at https://mylokamania.com/pass

A shopper fills the short form on /pass and presses "Sign up". The sign-up is saved in its own
SQLite file (the master copy) and copied to its own Google Sheet by a background thread.
Brand applications, sponsor enquiries and team applications are never touched.
(The page itself, /pass, is served by app.py; this file adds the thank-you page and the API.)

Environment variables (all optional; the page and the database work without any of them):
  PASS_SHEET_URL       Apps Script web app link (.../exec) of the shoppers Sheet
  PASS_SHEET_SECRET    secret code, identical to SECRET in google-sheet/Shoppers.gs
  PASS_DATABASE_PATH   SQLite file (default: <folder of DATABASE_PATH>/shoppers.db)
  PASS_EXPORT_KEY      lets you download every sign-up as CSV from
                       /pass/export.csv?key=<this key> (disabled when empty)
The sign-up is saved even when the Sheet is not set up yet; rows sync once it is.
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

log = logging.getLogger("lokamania.shoppers")

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO = timezone(timedelta(hours=2))

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

# (key, label shown in the Sheet and the CSV, max length)
FIELDS = [
    ("name", "Full name", 120),
    ("phone", "Phone / WhatsApp", 40),
    ("email", "Email", 160),
]
SHEET_COLUMNS = [("seq", "#"), ("submitted", "Submitted (Cairo)"), ("repeat", "Repeat?")] + [(k, l) for k, l, _ in FIELDS]

SCHEMA = """
CREATE TABLE IF NOT EXISTS signups (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  submitted_at TEXT NOT NULL,
  phone_key TEXT NOT NULL DEFAULT '',
  email_key TEXT NOT NULL DEFAULT '',
  repeat_of INTEGER,
  payload_hash TEXT NOT NULL,
  data TEXT NOT NULL,
  synced INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_sig_synced ON signups(synced);
CREATE INDEX IF NOT EXISTS ix_sig_phone ON signups(phone_key);
CREATE INDEX IF NOT EXISTS ix_sig_email ON signups(email_key);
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


def phone_key(phone):
    """Last 10 digits, so 0100 123 4567 and +20 100 123 4567 count as the same number."""
    return re.sub(r"\D", "", phone)[-10:]


def validate(payload):
    if not isinstance(payload, dict):
        raise ValidationError("Something went wrong. Please try again.")
    clean = {}
    for key, label, limit in FIELDS:
        v = payload.get(key, "")
        v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", v).strip() if isinstance(v, str) else ""
        if len(v) > limit:
            raise ValidationError(f"{label} is too long.")
        if not v:
            raise ValidationError(f"Please fill in: {label}.")
        clean[key] = v
    if not EMAIL_RE.match(clean["email"]):
        raise ValidationError("Please enter a valid email address.")
    if len(re.sub(r"\D", "", clean["phone"])) < 7:
        raise ValidationError("Please enter a valid phone / WhatsApp number.")
    if payload.get("consent") is not True:
        raise ValidationError("Please tick the box so we can contact you.")
    return clean


def create_shoppers_blueprint(project_root: Path, main_db_path: str) -> Blueprint:
    db_path = (os.environ.get("PASS_DATABASE_PATH", "").strip()
               or str(Path(main_db_path).parent / "shoppers.db"))
    export_key = os.environ.get("PASS_EXPORT_KEY", "").strip()
    sheet_url = os.environ.get("PASS_SHEET_URL", "").strip()
    sheet_secret = os.environ.get("PASS_SHEET_SECRET", "").strip()
    lock = threading.Lock()
    hits = defaultdict(deque)
    # Many shoppers can sign up from one venue Wi-Fi (one shared IP), so this limit is generous.
    RATE_MAX, RATE_WINDOW = 60, 10 * 60
    BATCH = 200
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
            else:
                v = d.get(key, "")
            out.append(v)
        return out

    def save(clean):
        pk, ek = phone_key(clean["phone"]), clean["email"].lower()
        digest = sha256(json.dumps(clean, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        now = datetime.now(timezone.utc)
        with lock, conn() as c:
            dup = c.execute("SELECT seq FROM signups WHERE payload_hash=? AND submitted_at>? LIMIT 1",
                            (digest, (now - timedelta(minutes=2)).isoformat(timespec="seconds"))).fetchone()
            if dup:
                return dup["seq"], False
            first = c.execute("SELECT MIN(seq) AS s FROM signups WHERE phone_key=? OR email_key=?",
                              (pk, ek)).fetchone()["s"]
            cur = c.execute(
                "INSERT INTO signups(submitted_at,phone_key,email_key,repeat_of,payload_hash,data) "
                "VALUES (?,?,?,?,?,?)",
                (now.isoformat(timespec="seconds"), pk, ek, first, digest, json.dumps(clean, ensure_ascii=False)))
            return cur.lastrowid, True

    def fetch(where, limit=BATCH):
        with conn() as c:
            return c.execute(f"SELECT * FROM signups WHERE {where} ORDER BY seq LIMIT ?", (limit,)).fetchall()

    def mark(col, seqs):
        with lock, conn() as c:
            c.executemany(f"UPDATE signups SET {col}=1 WHERE seq=?", [(s,) for s in seqs])

    # ------------------------------------------------------------ sheet sync
    state = {"sheet": bool(sheet_url and sheet_secret), "last_error": None, "last_attempt": None,
             "last_ok": None, "pid": None}
    thread_box = {"t": None}
    wake = threading.Event()

    def post_rows(rows):
        body = json.dumps({"secret": sheet_secret, "action": "upsert",
                           "headers": [l for _k, l in SHEET_COLUMNS], "rows": rows}).encode("utf-8")
        req = urllib.request.Request(sheet_url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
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
                        if len(rows) >= BATCH:  # a backlog: keep going without waiting a minute
                            wake.set()
                except Exception as exc:
                    errors.append(f"sheet: {type(exc).__name__}: {exc}")
            if errors:  # retried automatically; the sign-up is already safe in the database
                state["last_error"] = " | ".join(errors)[:300]
                log.warning("Shoppers background job failed: %s", state["last_error"])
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
        t = threading.Thread(target=worker, name="shoppers-worker", daemon=True)
        thread_box["t"] = t
        t.start()
        wake.set()

    ensure_worker()

    # ----------------------------------------------------------------- routes
    bp = Blueprint("shoppers", __name__)

    @bp.get("/pass/thank-you")
    def thank_you():
        resp = Response((project_root / "pass-thank-you.html").read_text(encoding="utf-8"), mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @bp.get("/pass/api/status")
    def status():
        ensure_worker()
        with conn() as c:
            n = c.execute("SELECT COUNT(*) AS n FROM signups").fetchone()["n"]
            p = c.execute("SELECT COUNT(*) AS n FROM signups WHERE synced=0").fetchone()["n"]
        return jsonify(ok=True, signups=n, sheet_configured=state["sheet"], sheet_pending=p,
                       last_error=state["last_error"], last_attempt=state["last_attempt"],
                       last_ok=state["last_ok"], worker_alive=thread_box["t"].is_alive())

    @bp.post("/pass/api/submit")
    def submit():
        if request.content_length and request.content_length > 8 * 1024:
            return jsonify(ok=False, error="That submission was too large."), 413
        ip, now = client_ip(), time.monotonic()
        with lock:
            q = hits[ip]
            while q and now - q[0] > RATE_WINDOW:
                q.popleft()
            if len(q) >= RATE_MAX:
                return jsonify(ok=False, error="Too many sign-ups from this connection. "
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

    @bp.get("/pass/export.csv")
    def export_csv():
        key = request.args.get("key", "")
        if not export_key or not secrets.compare_digest(key, export_key):
            return Response("Not found", status=404)
        with conn() as c:
            rows = c.execute("SELECT * FROM signups ORDER BY seq").fetchall()
        buf = io.StringIO()
        buf.write("\ufeff")
        w = csv.writer(buf)
        w.writerow([l for _k, l in SHEET_COLUMNS])
        for r in rows:
            w.writerow(row_for_sheet(r))
        return Response(buf.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=lokamania_shopper_signups.csv",
            "Cache-Control": "no-store"})

    return bp
