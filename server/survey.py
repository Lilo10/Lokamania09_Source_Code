"""Lokamania 10 brand feedback survey at https://mylokamania.com/survey

Brands open the page, answer, and press Submit. Each answer is saved in its own
SQLite file (the master copy) and then copied to a new Google Sheet by a
background thread. The brand applications are never touched.

Environment variables (all optional except the two Sheet ones for the sync):
  SURVEY_SHEET_URL      Apps Script web app link (.../exec) of the survey Sheet
  SURVEY_SHEET_SECRET   secret code, identical to SECRET in google-sheet/Survey10.gs
  SURVEY_CLOSED         1 = close the survey (page shows "closed", no new answers)
  SURVEY_CLOSE_AT       optional automatic closing time in Cairo time, e.g. 2026-12-20T23:59:59
  SURVEY_DATABASE_PATH  SQLite file (default: <folder of DATABASE_PATH>/survey10.db)
  SURVEY_EXPORT_KEY     optional: lets you download every answer as a CSV from
                        /survey/export.csv?key=<this key> (disabled when empty)

A brand that submits more than once keeps every answer; the later ones are
marked "Repeat of #N" in the Sheet.
"""

from __future__ import annotations

import csv
import io
import json
from contextlib import contextmanager
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from flask import Blueprint, Response, jsonify, request

log = logging.getLogger("lokamania.survey")

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:  # no time-zone data: Egypt in winter is UTC+2
    CAIRO = timezone(timedelta(hours=2))

EVENT = "Lokamania 10"

# ----------------------------------------------------------------------------
# The questions. Keys are what the page sends; labels are the Sheet's column
# titles; options must match the page's answer buttons exactly.
# ----------------------------------------------------------------------------
RATINGS = [
    "Communication before the event",
    "Application and onboarding process",
    "Booth location",
    "Booth setup and load-in",
    "Organizer support during the event",
    "Footfall at your booth",
    "Fit of shoppers to your brand",
    "Marketing and social promotion by Lokamania",
    "Venue and facilities (power, space, access)",
    "Entertainment and activations",
    "Overall organization",
]

YES_NO = ["Yes", "No"]

# (key, sheet label, kind, options/limit, required)
#   kind: text | choice | multi | number
FIELDS = [
    # Slide 1 - Brand details
    ("brand", "Brand name", "text", 120, True),
    ("contact", "Contact name", "text", 120, True),
    ("reach", "WhatsApp", "phone", 40, True),
    ("category", "Category", "choice",
     ["Fashion", "Beauty & skincare", "Accessories & jewelry", "Food & beverage",
      "Lifestyle & home", "Other"], True),
    ("days", "Days attended", "choice", ["All 3 days", "2 days", "1 day"], True),
    ("firstTime", "First Lokamania?", "choice", ["First time", "Returning brand"], True),
    # Slide 2 - Rate the house (RATINGS, inserted here)
    # Slide 3 - What would you change
    ("best", "What worked best", "text", 2000, True),
    ("change", "One thing to change", "text", 2000, True),
    ("focus", "Focus to help you sell more", "multi",
     ["Better-targeted shoppers", "Better booth locations", "More social promotion",
      "Smoother setup / load-in", "Smarter shopper activations"], True),
    # Slide 4 - Next round
    ("returnIntent", "Will join next Lokamania", "choice",
     ["Definitely", "Probably", "Not sure"], True),
    ("venuePref", "Prefers Zayed or New Cairo", "choice",
     ["Zayed", "New Cairo", "No preference"], True),
    ("sizePref", "Preferred size", "choice",
     ["80–100 brands", "150+ brands", "No preference"], True),
    ("seasonPref", "Best edition for sales", "choice",
     ["Winter", "Winter clearance", "Summer", "Summer clearance", "Black Friday"], True),
    ("appeal", "Customers respond most to", "choice",
     ["Discounts and offers", "Exclusive launches and new drops", "A mix of both"], True),
    ("payForVisibility", "Would pay extra for visibility (media package)", "choice",
     ["Yes", "Maybe", "No"], True),
    ("nps", "Would recommend exhibiting", "choice", ["Very likely", "Maybe", "Unlikely"], True),
    ("why", "Reason for that answer", "text", 2000, False),
    ("anything", "Anything else", "text", 2000, False),
    ("mayQuote", "May quote anonymously", "choice", YES_NO, True),
    # Slide 5 - The numbers
    ("totalSalesEGP", "Total sales (EGP)", "number", 0, False),
    ("priceRange", "Item price range", "choice",
     ["500–1,000 EGP", "1,000–1,500 EGP", "1,500–2,500 EGP", "2,500+ EGP"], True),
    ("hasStore", "Has a store", "choice", YES_NO, True),
    ("hasWebsite", "Has a website", "choice", YES_NO, True),
    ("vsOnlineBF", "Lokamania vs online sales this Black Friday", "choice",
     ["Yes, higher", "Similar", "Lower"], "if_website"),
    ("sales", "Sales vs expectation", "choice", ["Below", "As expected", "Above"], True),
    ("blackFridayEffect", "Black Friday effect", "choice",
     ["Better", "About the same", "Worse"], True),
    ("bestDay", "Strongest day", "choice", ["Thu Nov 26", "Fri Nov 27", "Sat Nov 28"], True),
    ("newCustomers", "New customers or followers", "choice",
     ["Few (under 50)", "Some (50–200)", "Many (200+)"], True),
    ("boothSpace", "Customers had enough space", "choice",
     ["Cramped", "Enough", "Plenty of room"], True),
    ("needBiggerSpace", "Needs a bigger space", "choice", ["Yes", "No", "Not sure"], True),
    ("mediaPackage", "Bought a media package", "choice", YES_NO, True),
    ("mediaPackageValue", "Media package value", "choice",
     ["Not worth it", "Worth it", "Great value"], "if_media"),
    ("customerFeedback", "What customers said", "text", 3000, False),
    ("loadOut", "Load-out", "choice", ["Smooth", "Okay", "Messy"], True),
    ("loadOutComment", "Load-out comment", "text", 2000, False),
]
FIELD = {f[0]: f for f in FIELDS}

# Sheet columns in slide order: # | Submitted | Repeat | slide 1 | ratings | the rest.
_SLIDE1 = [f[0] for f in FIELDS[:6]]
_REST = [f[0] for f in FIELDS[6:]]
SHEET_COLUMNS = (
    [("seq", "#"), ("submitted", "Submitted (Cairo)"), ("repeat", "Repeat?")]
    + [(k, FIELD[k][1]) for k in _SLIDE1]
    + [("rating:" + r, "Rating: " + r) for r in RATINGS]
    + [(k, FIELD[k][1]) for k in _REST]
)

# Which columns the Sheet's Summary tab counts (header -> options) and averages.
SUMMARY_CHOICES = [(FIELD[k][1], FIELD[k][3]) for k in (
    "category", "days", "firstTime", "returnIntent", "venuePref", "sizePref", "seasonPref",
    "appeal", "payForVisibility", "nps", "priceRange", "hasWebsite", "vsOnlineBF", "sales",
    "blackFridayEffect", "bestDay", "newCustomers", "boothSpace", "needBiggerSpace",
    "mediaPackage", "mediaPackageValue", "loadOut")]
SUMMARY_RATINGS = ["Rating: " + r for r in RATINGS]
TOTAL_SALES_HEADER = FIELD["totalSalesEGP"][1]

SCHEMA = """
CREATE TABLE IF NOT EXISTS responses(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    submitted_at TEXT NOT NULL,
    brand_key TEXT, phone_key TEXT, repeat_of INTEGER,
    payload_hash TEXT,
    data TEXT NOT NULL,
    synced INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_resp_brand ON responses(brand_key);
CREATE INDEX IF NOT EXISTS idx_resp_phone ON responses(phone_key);
"""


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def to_cairo(iso):
    try:
        return datetime.fromisoformat(iso).astimezone(CAIRO).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return iso or ""


def phone_key(p):
    d = re.sub(r"\D", "", p or "")
    if d.startswith("0020"):
        d = d[4:]
    elif d.startswith("20") and len(d) == 12:
        d = d[2:]
    return d[-10:] if len(d) >= 10 else d


def brand_key(b):
    return re.sub(r"[^0-9a-z؀-ۿ]", "", (b or "").lower())


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd else request.remote_addr) or "?"


class ValidationError(Exception):
    pass


def validate(payload):
    """Return a clean dict of answers or raise ValidationError(message)."""
    if not isinstance(payload, dict):
        raise ValidationError("Something went wrong with the form. Please reload and try again.")
    out = {}

    def text(v, limit):
        return str(v if v is not None else "").strip()[:limit]

    ratings_in = payload.get("ratings") or {}
    if not isinstance(ratings_in, dict):
        ratings_in = {}
    ratings = {}
    for r in RATINGS:
        v = ratings_in.get(r)
        if v in (None, ""):
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ValidationError("A rating was not a number from 1 to 5.")
        if not 1 <= n <= 5:
            raise ValidationError("A rating was not a number from 1 to 5.")
        ratings[r] = n
    out["ratings"] = ratings

    has_site = payload.get("hasWebsite") == "Yes"
    has_media = payload.get("mediaPackage") == "Yes"

    for key, label, kind, spec, required in FIELDS:
        raw = payload.get(key)
        if required == "if_website":
            required = has_site
            if not has_site:
                raw = ""
        elif required == "if_media":
            required = False  # optional even when shown
            if not has_media:
                raw = ""
        if kind in ("text", "phone"):
            val = text(raw, spec)
            if kind == "phone" and val and len(re.sub(r"\D", "", val)) < 10:
                raise ValidationError("Please enter a valid WhatsApp number.")
        elif kind == "number":
            s = text(raw, 40)
            digits = re.sub(r"[^\d.]", "", s.replace(",", ""))
            if not s:
                val = ""
            else:
                try:
                    num = float(digits)
                except ValueError:
                    raise ValidationError("Total sales should be a number.")
                val = int(num) if num == int(num) else num
        elif kind == "choice":
            val = text(raw, 200)
            if val and val not in spec:
                raise ValidationError(f"Please choose one of the options for: {label}.")
        elif kind == "multi":
            vals = raw if isinstance(raw, list) else []
            vals = [text(v, 200) for v in vals]
            if any(v not in spec for v in vals):
                raise ValidationError(f"Please choose from the options for: {label}.")
            if len(vals) > 3:
                raise ValidationError("Please pick up to 3 focus areas.")
            val = "; ".join(dict.fromkeys(vals))
        else:  # pragma: no cover
            val = ""
        if required and val in ("", None):
            raise ValidationError(f"Please answer: {label}.")
        out[key] = val
    return out


# ----------------------------------------------------------------------------
# Blueprint
# ----------------------------------------------------------------------------
def create_survey_blueprint(project_root: Path, main_db_path: str) -> Blueprint:
    db_path = (os.environ.get("SURVEY_DATABASE_PATH", "").strip()
               or str(Path(main_db_path).parent / "survey10.db"))
    backup_dir = Path(db_path).parent / "survey_backups"
    export_key = os.environ.get("SURVEY_EXPORT_KEY", "").strip()
    sheet_url = os.environ.get("SURVEY_SHEET_URL", "").strip()
    sheet_secret = os.environ.get("SURVEY_SHEET_SECRET", "").strip()
    lock = threading.Lock()
    hits = defaultdict(deque)           # ip -> recent submit times
    RATE_MAX, RATE_WINDOW = 25, 10 * 60

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def conn():
        """One short-lived connection: commit on success, roll back on error, ALWAYS close.
        Same safe settings as the main database (rollback journal, no WAL)."""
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

    # ---------------------------------------------------------- open / closed
    def close_at():
        raw = os.environ.get("SURVEY_CLOSE_AT", "").strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            log.warning("SURVEY_CLOSE_AT is not a valid date: %r", raw)
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=CAIRO)

    def is_open():
        if _flag("SURVEY_CLOSED"):
            return False
        end = close_at()
        return not (end and datetime.now(timezone.utc) > end)

    # ---------------------------------------------------------------- storage
    def row_for_sheet(r):
        d = json.loads(r["data"])
        repeat = ""
        if r["repeat_of"]:
            repeat = f"Repeat of #{r['repeat_of']}"
        out = []
        for key, _label in SHEET_COLUMNS:
            if key == "seq":
                v = r["seq"]
            elif key == "submitted":
                v = to_cairo(r["submitted_at"])
            elif key == "repeat":
                v = repeat
            elif key.startswith("rating:"):
                v = d.get("ratings", {}).get(key[7:], "")
            else:
                v = d.get(key, "")
            out.append("" if v is None else v)
        return out

    def save(clean):
        for attempt in range(4):
            try:
                return _save(clean)
            except sqlite3.OperationalError as exc:
                log.warning("Survey save attempt %d failed: %s (db %s)", attempt + 1, exc, db_path)
                if attempt == 3:
                    raise
                time.sleep(0.5 * (attempt + 1))

    def _save(clean):
        bk, pk = brand_key(clean["brand"]), phone_key(clean["reach"])
        digest = sha256(json.dumps(clean, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        now = datetime.now(timezone.utc)
        with lock, conn() as c:
            dups = c.execute(
                "SELECT seq FROM responses WHERE payload_hash=? AND submitted_at>? LIMIT 1",
                (digest, (now - timedelta(minutes=2)).isoformat(timespec="seconds"))).fetchall()
            if dups:
                return dups[0]["seq"], False  # an accidental double click: not a repeat
            first = c.execute(
                "SELECT MIN(seq) AS s FROM responses WHERE (brand_key<>'' AND brand_key=?) "
                "OR (phone_key<>'' AND phone_key=?)", (bk, pk)).fetchall()[0]["s"]
            cur = c.execute(
                "INSERT INTO responses(submitted_at, brand_key, phone_key, repeat_of, "
                "payload_hash, data, synced) VALUES (?,?,?,?,?,?,0)",
                (now.isoformat(timespec="seconds"), bk, pk, first, digest,
                 json.dumps(clean, ensure_ascii=False)))
            return cur.lastrowid, True

    def pending(limit=50):
        with conn() as c:
            return c.execute("SELECT * FROM responses WHERE synced=0 ORDER BY seq LIMIT ?",
                             (limit,)).fetchall()

    def pending_count():
        with conn() as c:
            return c.execute("SELECT COUNT(*) AS n FROM responses WHERE synced=0").fetchone()["n"]

    def mark_synced(seqs):
        with lock, conn() as c:
            c.executemany("UPDATE responses SET synced=1 WHERE seq=?", [(s,) for s in seqs])

    # ------------------------------------------------------------ sheet sync
    state = {"configured": bool(sheet_url and sheet_secret), "last_ok": None, "last_error": None}
    wake = threading.Event()

    def post(rows):
        body = json.dumps({
            "secret": sheet_secret, "action": "upsert",
            "headers": [label for _k, label in SHEET_COLUMNS],
            "rows": rows,
            "summary": {"choices": [{"header": h, "options": o} for h, o in SUMMARY_CHOICES],
                        "ratings": SUMMARY_RATINGS, "totalSales": TOTAL_SALES_HEADER},
        }).encode("utf-8")
        req = urllib.request.Request(sheet_url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:  # follows Google's redirect
            text = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(text)
        except ValueError:
            raise RuntimeError("The Sheet script did not answer with JSON. Check the web app "
                               "link and that access is set to 'Anyone'.")
        if not data.get("ok"):
            raise RuntimeError(f"Sheet script error: {data.get('error') or 'unknown'}")

    def sync_loop():
        backoff = 2
        if _flag("SURVEY_FULL_RESYNC"):
            with lock, conn() as c:
                c.execute("UPDATE responses SET synced=0")
            log.info("Survey: every answer is queued to be re-sent to the Sheet.")
        while True:
            wake.wait(timeout=backoff)
            wake.clear()
            try:
                while True:
                    rows = pending()
                    if not rows:
                        break
                    post([row_for_sheet(r) for r in rows])
                    mark_synced([r["seq"] for r in rows])
                state["last_ok"] = time.time()
                state["last_error"] = None
                backoff = 15  # idle check; new answers wake us at once
            except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
                state["last_error"] = str(exc)[:300]
                log.warning("Survey sheet sync failed: %s", exc)
                backoff = min(max(backoff * 2, 10), 300)
            except Exception as exc:  # never let the thread die
                state["last_error"] = f"Unexpected error: {exc}"[:300]
                log.exception("Survey sheet sync crashed")
                backoff = 60

    if state["configured"]:
        threading.Thread(target=sync_loop, name="survey-sync", daemon=True).start()
        log.info("Survey: Google Sheet sync on")
    else:
        log.info("Survey: Google Sheet sync NOT configured "
                 "(set SURVEY_SHEET_URL and SURVEY_SHEET_SECRET). Answers are still saved.")

    # ---------------------------------------------------------------- backups
    def backup_loop():
        while True:
            try:
                stamp = datetime.now(CAIRO).strftime("%Y%m%d")
                dest = backup_dir / f"survey10_{stamp}.db"
                if not dest.exists():
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    src = sqlite3.connect(db_path, timeout=30)
                    dst = sqlite3.connect(dest, timeout=30)
                    try:
                        with dst:
                            src.backup(dst)
                    finally:
                        src.close()
                        dst.close()
                    log.info("Survey backup written: %s", dest)
                for old in sorted(backup_dir.glob("survey10_*.db"))[:-30]:
                    old.unlink()
            except Exception:
                log.exception("Survey backup failed")
            time.sleep(6 * 60 * 60)

    threading.Thread(target=backup_loop, name="survey-backup", daemon=True).start()

    # ----------------------------------------------------------------- routes
    bp = Blueprint("survey", __name__)

    @bp.get("/survey")
    @bp.get("/survey/")
    def page():
        html = (project_root / "survey.html").read_text(encoding="utf-8")
        if not is_open():
            html = html.replace('data-survey="open"', 'data-survey="closed"', 1)
        resp = Response(html, mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @bp.get("/survey/api/status")
    def status():
        db_ok, db_error = True, ""
        try:
            with conn() as c:
                c.execute("BEGIN IMMEDIATE")   # can we take the write lock right now?
                c.rollback()
        except Exception as exc:  # shown here so a problem is visible without reading logs
            db_ok, db_error = False, f"{type(exc).__name__}: {exc}"[:200]
        return jsonify(ok=True, open=is_open(), sheet_sync=state["configured"],
                       pending=pending_count() if db_ok else None,
                       db_writable=db_ok, db_error=db_error, db_file=str(db_path))

    @bp.post("/survey/api/submit")
    def submit():
        if request.content_length and request.content_length > 64 * 1024:
            return jsonify(ok=False, error="That submission was too large."), 413
        if not is_open():
            return jsonify(ok=False, closed=True,
                           error="This survey is now closed. Thank you for your interest."), 410
        ip = client_ip()
        now = time.monotonic()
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
            return jsonify(ok=True)  # honeypot: a bot filled the hidden field; pretend success
        try:
            clean = validate(payload)
        except ValidationError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        seq, created = save(clean)
        if created:
            wake.set()
        return jsonify(ok=True, number=seq)

    @bp.get("/survey/export.csv")
    def export_csv():
        key = request.args.get("key", "")
        if not export_key or not secrets.compare_digest(key, export_key):
            return Response("Not found", status=404)
        with conn() as c:
            rows = c.execute("SELECT * FROM responses ORDER BY seq").fetchall()
        buf = io.StringIO()
        buf.write("﻿")  # so Excel reads Arabic and symbols correctly
        w = csv.writer(buf)
        w.writerow([label for _k, label in SHEET_COLUMNS])
        for r in rows:
            w.writerow(row_for_sheet(r))
        return Response(buf.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=lokamania10_survey.csv",
            "Cache-Control": "no-store"})

    return bp
