"""Lokamania 10 booth: vouchers, Loka Haul cards and the raffle.

Staff open https://mylokamania.com/booth on any laptop and sign in with
BOOTH_PASSWORD. Every laptop sees the same list, so a person can only get one
voucher and a voucher number can only be given once.

Data lives in its own SQLite file next to the main database
(BOOTH_DATABASE_PATH, default: <folder of DATABASE_PATH>/booth10.db), so the
brand applications are never touched. A copy is saved every 5 minutes.

Attendee sign-ups are read automatically every 2 minutes from the Loka Haul
form's Google Sheet, through a small Apps Script (google-sheet/LokaHaul_Signups.gs):
  SIGNUP_SHEET_URL     the Apps Script web app link (…/exec)
  SIGNUP_SHEET_SECRET  the same secret code written in the script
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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from flask import Blueprint, Response, jsonify, request, send_from_directory

log = logging.getLogger("lokamania.booth")

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO = timezone(timedelta(hours=2))

SESSION_SECONDS = 12 * 60 * 60
MAX_ATTEMPTS, LOCKOUT_SECONDS = 8, 10 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS signups(
    phone TEXT PRIMARY KEY, name TEXT, email TEXT, source TEXT, added_at TEXT);
CREATE TABLE IF NOT EXISTS brands(name TEXT, first INTEGER, last INTEGER);
CREATE TABLE IF NOT EXISTS vouchers(
    number INTEGER PRIMARY KEY, phone TEXT UNIQUE, name TEXT, brand TEXT,
    laptop TEXT, given_at TEXT);
CREATE TABLE IF NOT EXISTS entries(number INTEGER PRIMARY KEY, laptop TEXT, entered_at TEXT);
CREATE TABLE IF NOT EXISTS winners(number INTEGER PRIMARY KEY, prize TEXT, drawn_at TEXT);
CREATE TABLE IF NOT EXISTS undo_log(at TEXT, laptop TEXT, what TEXT);
"""


def now():
    return datetime.now(CAIRO).strftime("%a %d %b %H:%M")


def fmt(n):
    return str(n).zfill(4)


def clean_phone(p):
    d = re.sub(r"\D", "", p or "")
    if d.startswith("0020"):
        d = d[4:]
    elif d.startswith("20") and len(d) == 12:
        d = d[2:]
    if len(d) == 10 and d.startswith("1"):
        d = "0" + d
    return d


def to_int(v):
    d = re.sub(r"\D", "", str(v or ""))
    return int(d) if d else None


def create_booth_blueprint(project_root: Path, main_db_path: str) -> Blueprint:
    password = os.environ.get("BOOTH_PASSWORD", "").strip()
    db_path = os.environ.get("BOOTH_DATABASE_PATH", "").strip() or str(Path(main_db_path).parent / "booth10.db")
    backup_dir = Path(db_path).parent / "booth_backups"
    lock = threading.Lock()
    tokens: dict[str, float] = {}
    failures: dict[str, list] = {}

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    def conn():
        c = sqlite3.connect(db_path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    with conn() as c:
        c.executescript(SCHEMA)

    bp = Blueprint("booth", __name__)

    # ------------------------------------------------------------ login
    def client_key():
        return (request.headers.get("X-Forwarded-For", "") or request.remote_addr or "?").split(",")[0].strip()

    def signed_in():
        auth = request.headers.get("Authorization", "")
        tok = auth[7:] if auth.startswith("Bearer ") else request.args.get("t", "")
        exp = tokens.get(tok)
        return bool(exp and exp > time.time())

    def password_ok(p):
        return bool(password) and secrets.compare_digest(str(p or ""), password)

    # ------------------------------------------------------------ helpers
    def brand_for(number, c):
        r = c.execute("SELECT name FROM brands WHERE ? BETWEEN first AND last", (number,)).fetchone()
        return r["name"] if r else None

    def res(color, msg, small="", **kw):
        return dict(color=color, msg=msg, small=small, **kw)

    # ------------------------------------------------------------ actions
    def check_phone(d):
        phone = clean_phone(d.get("phone"))
        if len(phone) < 8:
            return res("red", "That phone number looks wrong. Type it again.")
        with conn() as c:
            v = c.execute("SELECT * FROM vouchers WHERE phone=?", (phone,)).fetchone()
            if v:
                return res("red", f"STOP. {v['name']} already has voucher {fmt(v['number'])} ({v['brand']}).",
                           f"Given {v['given_at']} on {v['laptop']}. Do not give another voucher.")
            s = c.execute("SELECT * FROM signups WHERE phone=?", (phone,)).fetchone()
        if s:
            return res("green", f"OK. {s['name']} is signed up.", "Take ANY voucher from the box and type its number.",
                       next="voucher", phone=phone)
        return res("yellow", "Not on the list yet.",
                   "Ask to see the \"You're in!\" screen on their phone. If they have it, type their name below and press Enter. "
                   "If not, ask them to fill the form first.", next="addname", phone=phone)

    def add_signup(d):
        phone, name = clean_phone(d.get("phone")), (d.get("name") or "").strip()
        if len(phone) < 8:
            return res("red", "Start again with the phone number.")
        if len(name) < 2:
            return res("red", "Type their full name.", next="addname")
        with lock, conn() as c:
            c.execute("INSERT OR IGNORE INTO signups VALUES(?,?,?,?,?)", (phone, name, "", "booth", now()))
        return res("green", f"OK. {name} is added.", "Take ANY voucher from the box and type its number.",
                   next="voucher", phone=phone)

    def give_voucher(d):
        phone, number, laptop = clean_phone(d.get("phone")), to_int(d.get("number")), d.get("laptop") or "?"
        if number is None:
            return res("red", "Type the number printed on the voucher.", next="voucher")
        with lock, conn() as c:
            s = c.execute("SELECT name FROM signups WHERE phone=?", (phone,)).fetchone()
            if not s:
                return res("red", "Start again with the phone number.")
            brand = brand_for(number, c)
            if not brand:
                return res("red", f"{fmt(number)} is not a real voucher number.",
                           "Check the number and type it again. Still red? Set this voucher aside and use another.", next="voucher")
            v = c.execute("SELECT * FROM vouchers WHERE number=?", (number,)).fetchone()
            if v:
                return res("red", f"Voucher {fmt(number)} was already given to {v['name']}.",
                           "Set this voucher aside and take a different one.", next="voucher")
            v = c.execute("SELECT * FROM vouchers WHERE phone=?", (phone,)).fetchone()
            if v:
                return res("red", f"STOP. {v['name']} already has voucher {fmt(v['number'])} ({v['brand']}).",
                           "Do not give another voucher.")
            c.execute("INSERT INTO vouchers VALUES(?,?,?,?,?,?)", (number, phone, s["name"], brand, laptop, now()))
        return res("green", f"SAVED. Voucher {fmt(number)} · {brand} · {s['name']}", "Hand over the voucher. Done.", done=True)

    def card(d):
        number = to_int(d.get("number"))
        if number is None:
            return res("red", "Type the number printed on the card.")
        with conn() as c:
            v = c.execute("SELECT * FROM vouchers WHERE number=?", (number,)).fetchone()
            if not v:
                return res("red", f"REFUSE. Card {fmt(number)} was never given out.", "Give the card back. It cannot enter the raffle.")
            e = c.execute("SELECT * FROM entries WHERE number=?", (number,)).fetchone()
        if e:
            return res("red", f"REFUSE. Card {fmt(number)} is already in the raffle.", f"Entered {e['entered_at']}.")
        return res("green", f"Card {fmt(number)} belongs to {v['name']}.",
                   f"Phone ends in …{v['phone'][-3:]}. Now count the stickers.", next="stickers", number=number)

    def enter(d):
        number, laptop = to_int(d.get("number")), d.get("laptop") or "?"
        with lock, conn() as c:
            if number is None or not c.execute("SELECT 1 FROM vouchers WHERE number=?", (number,)).fetchone():
                return res("red", "This card was never given out.")
            try:
                c.execute("INSERT INTO entries VALUES(?,?,?)", (number, laptop, now()))
            except sqlite3.IntegrityError:
                return res("red", f"Card {fmt(number)} is already in the raffle.")
            total = c.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        return res("green", f"ENTERED. Card {fmt(number)} is in the raffle.",
                   f"Put the card in the raffle box. ({total} cards in the raffle)", done=True)

    def lookup(d):
        q = (d.get("q") or "").strip()
        digits = re.sub(r"\D", "", q)
        with conn() as c:
            if digits and len(digits) <= 5:
                rows = c.execute("SELECT * FROM vouchers WHERE number=?", (int(digits),)).fetchall()
            elif digits:
                rows = c.execute("SELECT * FROM vouchers WHERE phone=?", (clean_phone(q),)).fetchall()
            else:
                rows = c.execute("SELECT * FROM vouchers WHERE name LIKE ? ORDER BY name LIMIT 25", (f"%{q}%",)).fetchall()
            out = []
            for v in rows:
                e = c.execute("SELECT 1 FROM entries WHERE number=?", (v["number"],)).fetchone()
                w = c.execute("SELECT prize FROM winners WHERE number=?", (v["number"],)).fetchone()
                out.append(dict(number=fmt(v["number"]), name=v["name"], phone=v["phone"], brand=v["brand"],
                                given=v["given_at"], laptop=v["laptop"], entered=bool(e), prize=w["prize"] if w else ""))
        return {"rows": out}

    def undo(d):
        if not password_ok(d.get("password")):
            return res("red", "Wrong password. Nothing was changed.")
        number, what, laptop = to_int(d.get("number")), d.get("what"), d.get("laptop") or "?"
        with lock, conn() as c:
            v = c.execute("SELECT * FROM vouchers WHERE number=?", (number,)).fetchone()
            if not v:
                return res("red", "Nothing to undo.")
            if c.execute("SELECT 1 FROM winners WHERE number=?", (number,)).fetchone():
                return res("red", "This card already won a prize. It can't be undone.")
            entered = c.execute("SELECT 1 FROM entries WHERE number=?", (number,)).fetchone()
            if what == "entry":
                if not entered:
                    return res("red", "This card is not in the raffle.")
                c.execute("DELETE FROM entries WHERE number=?", (number,))
                msg = f"Raffle entry for card {fmt(number)} removed. Take the card back out of the box."
            else:
                if entered:
                    return res("red", "Undo the raffle entry first.")
                c.execute("DELETE FROM vouchers WHERE number=?", (number,))
                msg = f"Voucher {fmt(number)} is free again, and {v['name']} can collect a voucher."
            c.execute("INSERT INTO undo_log VALUES(?,?,?)", (now(), laptop, f"{what} {fmt(number)} {v['name']} {v['phone']}"))
        return res("green", msg)

    def winner(d):
        number, prize = to_int(d.get("number")), (d.get("prize") or "").strip()
        if not prize:
            return res("red", "Type the prize first.")
        with lock, conn() as c:
            if number is None or not c.execute("SELECT 1 FROM entries WHERE number=?", (number,)).fetchone():
                return res("red", f"Card {fmt(number or 0)} is NOT a valid raffle entry. Draw again.")
            v = c.execute("SELECT * FROM vouchers WHERE number=?", (number,)).fetchone()
            prev = c.execute("SELECT prize FROM winners WHERE number=?", (number,)).fetchone()
            if prev:
                return res("red", f"{v['name']} already won {prev['prize']}. Draw again.")
            c.execute("INSERT INTO winners VALUES(?,?,?)", (number, prize, now()))
        return res("green", f"WINNER: {v['name']} · card {fmt(number)} · {prize}", f"Phone: {v['phone']}")

    def brands(d):
        if not password_ok(d.get("password")):
            return res("red", "Wrong password. Brands were not changed.")
        parsed, errors = [], []
        for i, ln in enumerate((d.get("text") or "").strip().splitlines(), 1):
            parts = [p.strip() for p in re.split(r"[,\t;]", ln) if p.strip()]
            if not parts:
                continue
            if len(parts) < 3 or to_int(parts[-2]) is None or to_int(parts[-1]) is None:
                errors.append(f"Line {i}: write it as  Brand, first number, last number"); continue
            a, b = sorted((to_int(parts[-2]), to_int(parts[-1])))
            parsed.append((", ".join(parts[:-2]), a, b))
        parsed.sort(key=lambda x: x[1])
        for x, y in zip(parsed, parsed[1:]):
            if y[1] <= x[2]:
                errors.append(f"{x[0]} ({fmt(x[1])}–{fmt(x[2])}) overlaps {y[0]} ({fmt(y[1])}–{fmt(y[2])})")
        if errors:
            return res("red", "Not saved. Fix these:", " · ".join(errors))
        with lock, conn() as c:
            given = c.execute("SELECT number FROM vouchers").fetchall()
            orphans = [fmt(r[0]) for r in given if not any(a <= r[0] <= b for _, a, b in parsed)]
            if orphans:
                return res("red", "Not saved. These vouchers were already given out and would have no brand:",
                           ", ".join(orphans[:20]))
            c.execute("DELETE FROM brands")
            c.executemany("INSERT INTO brands VALUES(?,?,?)", parsed)
        return res("green", f"Saved {len(parsed)} brands.")

    def import_csv(d):
        rows = list(csv.reader(io.StringIO(d.get("csv") or "")))
        if not rows:
            return res("red", "That file is empty.")
        head = [h.lower() for h in rows[0]]

        def col(*keys):
            return next((i for i, h in enumerate(head) if any(k in h for k in keys)), None)
        ip, iname, imail = col("phone", "mobile", "whatsapp"), col("full name", "name"), col("email")
        if ip is None or iname is None:
            return res("red", "Couldn't find the Phone and Name columns.",
                       "Download the form responses as CSV (File → Download → CSV) and try again.")
        added = 0
        with lock, conn() as c:
            for r in rows[1:]:
                if len(r) <= max(ip, iname):
                    continue
                ph = clean_phone(r[ip])
                if len(ph) < 8 or not r[iname].strip():
                    continue
                email = r[imail].strip() if imail is not None and imail < len(r) else ""
                added += c.execute("INSERT OR IGNORE INTO signups VALUES(?,?,?,?,?)",
                                   (ph, r[iname].strip(), email, "form", now())).rowcount
            total = c.execute("SELECT COUNT(*) FROM signups").fetchone()[0]
        return res("green", f"Imported {added} new sign-ups.", f"{total} people on the list in total.")

    actions = dict(check_phone=check_phone, add_signup=add_signup, give_voucher=give_voucher, card=card,
                   enter=enter, lookup=lookup, undo=undo, winner=winner, brands=brands, import_csv=import_csv)

    def stats():
        with conn() as c:
            bl = []
            for b in c.execute("SELECT * FROM brands ORDER BY first"):
                g = c.execute("SELECT COUNT(*) FROM vouchers WHERE number BETWEEN ? AND ?", (b["first"], b["last"])).fetchone()[0]
                bl.append(dict(name=b["name"], first=fmt(b["first"]), last=fmt(b["last"]), total=b["last"] - b["first"] + 1, given=g))
            n = lambda t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            return dict(signups=n("signups"), given=n("vouchers"), entries=n("entries"), brands=bl,
                        sheet=dict(configured=sync_state["configured"], last_ok=sync_state["last_ok"], error=sync_state["error"]),
                        brand_text="\n".join(f"{b['name']}, {b['first']}, {b['last']}" for b in bl))

    def export(kind):
        q = {
            "entries": "SELECT printf('%04d',v.number) AS card, v.name, v.phone, v.brand, e.entered_at, e.laptop "
                       "FROM entries e JOIN vouchers v USING(number) ORDER BY e.rowid",
            "winners": "SELECT printf('%04d',v.number) AS card, v.name, v.phone, w.prize, w.drawn_at "
                       "FROM winners w JOIN vouchers v USING(number) ORDER BY w.rowid",
            "vouchers": "SELECT printf('%04d',number) AS voucher, name, phone, brand, laptop, given_at FROM vouchers ORDER BY rowid",
            "signups": "SELECT name, phone, email, source, added_at FROM signups ORDER BY rowid",
        }.get(kind)
        if not q:
            return None
        with conn() as c:
            cur = c.execute(q)
            buf = io.StringIO(); w = csv.writer(buf)
            w.writerow([x[0] for x in cur.description]); w.writerows(cur.fetchall())
        return buf.getvalue()

    # ------------------------------------------------------------ backups
    def backup_loop():
        while True:
            time.sleep(300)
            try:
                backup_dir.mkdir(parents=True, exist_ok=True)
                dest = backup_dir / f"booth10_{datetime.now(CAIRO):%Y%m%d_%H%M}.db"
                with lock:
                    src, dst = sqlite3.connect(db_path), sqlite3.connect(dest)
                    src.backup(dst); dst.close(); src.close()
                for old in sorted(backup_dir.glob("booth10_*.db"))[:-300]:
                    old.unlink()
            except Exception:
                log.exception("Booth backup failed")

    threading.Thread(target=backup_loop, name="booth-backup", daemon=True).start()

    # ------------------------------------------------------------ sheet sync
    sheet_url = os.environ.get("SIGNUP_SHEET_URL", "").strip()
    sheet_secret = os.environ.get("SIGNUP_SHEET_SECRET", "").strip()
    sync_state = {"configured": bool(sheet_url and sheet_secret), "last_ok": "", "error": "", "next_row": 1}
    sync_wake = threading.Event()

    def pull_sheet():
        url = sheet_url + ("&" if "?" in sheet_url else "?") + urlencode({"key": sheet_secret, "since": sync_state["next_row"]})
        with urlopen(url, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
        if not data.get("ok"):
            raise RuntimeError(data.get("error") or "The sheet said no")
        added = 0
        with lock, conn() as c:
            for name, phone, email in data.get("rows", []):
                ph = clean_phone(phone)
                if len(ph) >= 8 and str(name).strip():
                    added += c.execute("INSERT OR IGNORE INTO signups VALUES(?,?,?,?,?)",
                                       (ph, str(name).strip(), str(email or "").strip(), "form", now())).rowcount
        sync_state["next_row"] = int(data.get("next") or sync_state["next_row"])
        sync_state["last_ok"], sync_state["error"] = now(), ""
        return added

    def sync_loop():
        while True:
            try:
                n = pull_sheet()
                if n:
                    log.info("Booth: %s new sign-ups from the sheet", n)
            except Exception as e:
                sync_state["error"] = str(e)[:200]
                log.warning("Booth sheet sync failed: %s", e)
            sync_wake.wait(120); sync_wake.clear()

    if sync_state["configured"]:
        threading.Thread(target=sync_loop, name="booth-sheet-sync", daemon=True).start()

    def sync_now(d):
        if not sync_state["configured"]:
            return res("red", "Automatic sign-ups are not set up on the server yet.", "Use Import sign-ups below, or add SIGNUP_SHEET_URL and SIGNUP_SHEET_SECRET on Render.")
        try:
            n = pull_sheet()
        except Exception as e:
            sync_state["error"] = str(e)[:200]
            return res("red", "Couldn't read the Google Sheet.", sync_state["error"])
        return res("green", "Up to date. " + ("No new sign-ups." if n == 0 else f"{n} new sign-up{'s' if n != 1 else ''} added."))

    actions["sync_now"] = sync_now

    # ------------------------------------------------------------ routes
    @bp.get("/booth")
    @bp.get("/booth/")
    def page():
        return send_from_directory(project_root, "booth.html")

    @bp.post("/booth/api/login")
    def login():
        key = client_key(); t = time.time()
        recent = [x for x in failures.get(key, []) if t - x < LOCKOUT_SECONDS]
        failures[key] = recent
        if not password:
            return jsonify(ok=False, error="The booth is not set up yet (BOOTH_PASSWORD is missing on the server).")
        if len(recent) >= MAX_ATTEMPTS:
            return jsonify(ok=False, error="Too many wrong tries. Wait 10 minutes.")
        if not password_ok((request.get_json(silent=True) or {}).get("password")):
            recent.append(t)
            return jsonify(ok=False, error="Wrong password.")
        tok = secrets.token_urlsafe(24)
        tokens[tok] = t + SESSION_SECONDS
        for k in [k for k, v in tokens.items() if v < t]:
            tokens.pop(k, None)
        return jsonify(ok=True, token=tok)

    @bp.get("/booth/api/stats")
    def get_stats():
        if not signed_in():
            return jsonify(ok=False, login=True), 401
        return jsonify(stats())

    @bp.post("/booth/api/<name>")
    def act(name):
        if not signed_in():
            return jsonify(ok=False, login=True), 401
        fn = actions.get(name)
        if not fn:
            return jsonify(res("red", "Unknown action")), 404
        try:
            return jsonify(fn(request.get_json(silent=True) or {}))
        except Exception as e:
            log.exception("Booth action %s failed", name)
            return jsonify(res("red", "Something went wrong. Try again.", str(e)))

    @bp.get("/booth/export/<kind>")
    def download(kind):
        if not signed_in():
            return "Please sign in to the booth first.", 401
        body = export(kind)
        if body is None:
            return "Unknown download.", 404
        stamp = datetime.now(CAIRO).strftime("%d%b-%H%M")
        return Response("﻿" + body, mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="lokamania10-{kind}-{stamp}.csv"',
                                 "Cache-Control": "no-store"})

    log.info("Booth ready: database %s, password %s", db_path, "set" if password else "MISSING")
    return bp
