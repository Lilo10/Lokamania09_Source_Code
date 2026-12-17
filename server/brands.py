"""Brand applications at https://mylokamania.com/brand_applications

A brand fills the 3-step form and presses "Submit application". The application is saved in its
own SQLite file (the master copy), gets a reference like LM-7K3F9Q, and is copied to its own
Google Sheet by a background thread. Sponsors, team and shopper data are never touched, and the
old Lokamania 10 applications and /admin dashboard are left exactly as they are.

Environment variables (all optional; the page and the database work without any of them):
  BRANDS_SHEET_URL       Apps Script web app link (.../exec) of the brands Sheet
  BRANDS_SHEET_SECRET    secret code, identical to SECRET in google-sheet/Brands.gs
  BRANDS_DATABASE_PATH   SQLite file (default: <folder of DATABASE_PATH>/brands.db)
  BRANDS_EXPORT_KEY      lets you download every application as CSV from
                         /brand_applications/export.csv?key=<this key> (disabled when empty)
The application is saved even when the Sheet is not set up yet; rows sync once it is.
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

log = logging.getLogger("lokamania.brands")

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO = timezone(timedelta(hours=2))

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

# Keep in step with the form in brands.html and with CATEGORIES in Brands.gs.
CATEGORIES = {
    "Fashion": ["Men's wear", "Women's wear", "Unisex", "Sportswear", "Kids wear"],
    "Beauty": ["Perfume", "Make-up", "Cosmetics", "Skincare", "Hair care"],
    "Fashion Accessories": ["Accessories", "Watches", "Glasses", "Headwear & caps", "Bags"],
    "Home & Lifestyle": ["Home decor", "Candles", "Plants", "Other lifestyle"],
    "Food & Beverages": ["Packaged food", "Desserts", "Beverages", "Other food & beverage"],
    "Art & Stationery": ["Art", "Stationery", "Other"],
    "Other": [],  # "Other" asks the brand to describe the category instead
}
SPACES = {"kiosk": "Kiosk (2 x 2 m)", "booth": "Booth (2 x 2.5 m)"}
REGISTRATION = ["Yes", "No", "Working on it"]
STAFF = ["1", "2", "3", "4 or more"]
PRICE_RANGES = ["Under EGP 500", "EGP 500\u20131,500", "EGP 1,500\u20133,000", "Above EGP 3,000"]
JOINED = ["No, this is my first time", "1\u20134 times", "5+ times", "I've joined all previous editions"]
STATUSES = ["New", "Under review", "Contacted", "Accepted", "Waitlisted", "Rejected", "Payment pending", "Confirmed"]

# (key, label in the Sheet and the CSV, max length) for the answers
FIELDS = [
    ("brand", "Brand name", 200),
    ("launch_year", "Brand launch year", 4),
    ("registration", "Commercial registration", 20),
    ("contact", "Contact person", 200),
    ("phone", "Phone / WhatsApp", 40),
    ("email", "Email", 200),
    ("instagram", "Instagram", 200),
    ("website", "Website / catalogue", 300),
    ("about", "About the brand", 2000),
    ("category", "Main category", 60),
    ("subcategory", "Subcategory", 200),
    ("space", "Space", 40),
    ("staff", "Team at the stand", 20),
    ("price_range", "Typical price range", 40),
    ("joined", "Joined before?", 60),
]
# The first column is the row key the Sheet script matches on. Status and Team notes belong to
# the team: the website never overwrites them once typed in.
SHEET_COLUMNS = ([("reference", "Reference"), ("submitted", "Submitted (Cairo)"), ("repeat", "Repeat?"),
                  ("status", "Status"), ("notes_team", "Team notes")] + [(k, l) for k, l, _ in FIELDS])

SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  reference TEXT UNIQUE NOT NULL,
  submitted_at TEXT NOT NULL,
  phone_key TEXT NOT NULL DEFAULT '',
  email_key TEXT NOT NULL DEFAULT '',
  ig_key TEXT NOT NULL DEFAULT '',
  repeat_of TEXT,
  payload_hash TEXT NOT NULL,
  data TEXT NOT NULL,
  synced INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_bapp_synced ON applications(synced);
"""

REF_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I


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


def ig_key(v):
    v = (v or "").strip().lower()
    v = re.sub(r"^https?://", "", v)
    v = re.sub(r"^(www\.)?instagram\.com/", "", v)
    return v.strip("@/ ").split("?")[0]


def _text(payload, key, limit, label):
    v = payload.get(key, "")
    v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", v).strip() if isinstance(v, str) else ""
    if len(v) > limit:
        raise ValidationError(f"{label} is too long.")
    return v


def validate(payload):
    if not isinstance(payload, dict):
        raise ValidationError("Something went wrong. Please try again.")
    now_year = datetime.now().year
    clean = {}
    clean["brand"] = _text(payload, "brand", 200, "Brand name")
    if not clean["brand"]:
        raise ValidationError("Brand name is required.")
    year = _text(payload, "launchYear", 4, "Brand launch year")
    if not re.fullmatch(r"\d{4}", year) or not 1900 <= int(year) <= now_year:
        raise ValidationError(f"Brand launch year must be a year between 1900 and {now_year}.")
    clean["launch_year"] = year
    clean["registration"] = _text(payload, "registration", 20, "Commercial registration")
    if clean["registration"] not in REGISTRATION:
        raise ValidationError("Please choose your commercial registration status.")
    clean["contact"] = _text(payload, "contact", 200, "Contact person")
    if not re.search(r"\S\s+\S", clean["contact"]):
        raise ValidationError("Please enter the contact person's first and last name.")
    clean["phone"] = _text(payload, "phone", 40, "Phone / WhatsApp")
    if len(re.sub(r"\D", "", clean["phone"])) < 8:
        raise ValidationError("Please enter a valid phone / WhatsApp number.")
    clean["email"] = _text(payload, "email", 200, "Email")
    if not EMAIL_RE.match(clean["email"]):
        raise ValidationError("Please enter a valid email address.")
    clean["instagram"] = _text(payload, "instagram", 200, "Instagram")
    if not clean["instagram"]:
        raise ValidationError("Instagram is required.")
    clean["website"] = _text(payload, "website", 300, "Website")
    if clean["website"] and not re.match(r"^[^\s@]+\.[^\s@]{2,}", clean["website"]):
        raise ValidationError("Website should look like a link, e.g. brand.com")
    clean["about"] = _text(payload, "about", 2000, "About the brand")
    if not clean["about"]:
        raise ValidationError("About the brand is required.")
    cat = payload.get("category")
    if not isinstance(cat, str) or cat not in CATEGORIES:
        raise ValidationError("Please choose a main category.")
    clean["category"] = cat
    if cat == "Other":
        clean["subcategory"] = _text(payload, "otherCategory", 200, "Your category")
        if not clean["subcategory"]:
            raise ValidationError("Please describe your category.")
    else:
        clean["subcategory"] = _text(payload, "subcategory", 200, "Subcategory")
        if clean["subcategory"] not in CATEGORIES[cat]:
            raise ValidationError("Please choose a subcategory.")
    space = payload.get("space")
    if not isinstance(space, str) or space not in SPACES:
        raise ValidationError("Please choose a space.")
    clean["space"] = SPACES[space]
    clean["staff"] = _text(payload, "staff", 20, "Team members at the stand")
    if clean["staff"] not in STAFF:
        raise ValidationError("Please answer: Team members at the stand.")
    clean["price_range"] = _text(payload, "priceRange", 40, "Typical price range")
    if clean["price_range"] not in PRICE_RANGES:
        raise ValidationError("Please choose a typical price range.")
    clean["joined"] = _text(payload, "joined", 60, "Joined before")
    if clean["joined"] not in JOINED:
        raise ValidationError("Please tell us if you've joined Lokamania before.")
    if payload.get("confirmAccurate") is not True or payload.get("agreeContact") is not True:
        raise ValidationError("Please tick both confirmation boxes.")
    return clean


def create_brands_blueprint(project_root: Path, main_db_path: str) -> Blueprint:
    db_path = (os.environ.get("BRANDS_DATABASE_PATH", "").strip()
               or str(Path(main_db_path).parent / "brands.db"))
    export_key = os.environ.get("BRANDS_EXPORT_KEY", "").strip()
    sheet_url = os.environ.get("BRANDS_SHEET_URL", "").strip()
    sheet_secret = os.environ.get("BRANDS_SHEET_SECRET", "").strip()
    lock = threading.Lock()
    hits = defaultdict(deque)
    RATE_MAX, RATE_WINDOW = 20, 10 * 60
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
            if key == "reference":
                v = r["reference"]
            elif key == "submitted":
                v = to_cairo(r["submitted_at"])
            elif key == "repeat":
                v = f"Repeat of {r['repeat_of']}" if r["repeat_of"] else ""
            elif key == "status":
                v = "New"
            elif key == "notes_team":
                v = ""
            else:
                v = d.get(key, "")
            out.append(v)
        return out

    def new_reference(c):
        for _ in range(50):
            ref = "LM-" + "".join(secrets.choice(REF_ALPHABET) for _ in range(6))
            if not c.execute("SELECT 1 FROM applications WHERE reference=?", (ref,)).fetchone():
                return ref
        raise RuntimeError("Could not make a unique reference")

    def save(clean):
        pk, ek, ik = phone_key(clean["phone"]), clean["email"].lower(), ig_key(clean["instagram"])
        digest = sha256(json.dumps(clean, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        now = datetime.now(timezone.utc)
        with lock, conn() as c:
            dup = c.execute("SELECT reference FROM applications WHERE payload_hash=? AND submitted_at>? LIMIT 1",
                            (digest, (now - timedelta(minutes=2)).isoformat(timespec="seconds"))).fetchone()
            if dup:
                return dup["reference"], False
            first = c.execute(
                "SELECT reference FROM applications WHERE phone_key=? OR email_key=? OR (ig_key<>'' AND ig_key=?) "
                "ORDER BY seq LIMIT 1", (pk, ek, ik)).fetchone()
            ref = new_reference(c)
            c.execute(
                "INSERT INTO applications(reference,submitted_at,phone_key,email_key,ig_key,repeat_of,payload_hash,data) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (ref, now.isoformat(timespec="seconds"), pk, ek, ik, first["reference"] if first else None,
                 digest, json.dumps(clean, ensure_ascii=False)))
            return ref, True

    def fetch(where, limit=50):
        with conn() as c:
            return c.execute(f"SELECT * FROM applications WHERE {where} ORDER BY seq LIMIT ?", (limit,)).fetchall()

    def mark(col, refs):
        with lock, conn() as c:
            c.executemany(f"UPDATE applications SET {col}=1 WHERE reference=?", [(s,) for s in refs])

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
                        mark("synced", [r["reference"] for r in rows])
                except Exception as exc:
                    errors.append(f"sheet: {type(exc).__name__}: {exc}")
            if errors:  # retried automatically; the application is already safe in the database
                state["last_error"] = " | ".join(errors)[:300]
                log.warning("Brands background job failed: %s", state["last_error"])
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
        t = threading.Thread(target=worker, name="brands-worker", daemon=True)
        thread_box["t"] = t
        t.start()
        wake.set()

    ensure_worker()

    # ----------------------------------------------------------------- routes
    bp = Blueprint("brands", __name__)

    def page(name):
        resp = Response((project_root / name).read_text(encoding="utf-8"), mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @bp.get("/brand_applications")
    @bp.get("/brand_applications/")
    def brands_page():
        return page("brands.html")

    @bp.get("/brand_applications/thank-you")
    def thank_you():
        return page("brands-thank-you.html")

    @bp.get("/brand_applications/api/status")
    def status():
        ensure_worker()
        with conn() as c:
            n = c.execute("SELECT COUNT(*) AS n FROM applications").fetchone()["n"]
            p = c.execute("SELECT COUNT(*) AS n FROM applications WHERE synced=0").fetchone()["n"]
        return jsonify(ok=True, applications=n, sheet_configured=state["sheet"], sheet_pending=p,
                       last_error=state["last_error"], last_attempt=state["last_attempt"],
                       last_ok=state["last_ok"], worker_alive=thread_box["t"].is_alive())

    @bp.post("/brand_applications/api/submit")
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
        if isinstance(payload, dict) and payload.get("company"):
            return jsonify(ok=True)  # honeypot: a bot filled the hidden field
        try:
            clean = validate(payload)
        except ValidationError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        ref, created = save(clean)
        ensure_worker()
        if created:
            wake.set()
        return jsonify(ok=True, reference=ref)

    @bp.get("/brand_applications/export.csv")
    def export_csv():
        key = request.args.get("key", "")
        if not export_key or not secrets.compare_digest(key, export_key):
            return Response("Not found", status=404)
        with conn() as c:
            rows = c.execute("SELECT * FROM applications ORDER BY seq").fetchall()
        buf = io.StringIO()
        buf.write("\ufeff")
        w = csv.writer(buf)
        w.writerow([l for _k, l in SHEET_COLUMNS])
        for r in rows:
            w.writerow(row_for_sheet(r))
        return Response(buf.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=lokamania_brand_applications.csv",
            "Cache-Control": "no-store"})

    return bp
