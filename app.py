#!/usr/bin/env python3
"""
WINGO AUTO-BET WEBSITE
Flask web dashboard — uses headless Chromium (Playwright) to log into
dkwin9.com, confirm the disclaimer, and place Red/Green bets directly
on the game page.
"""

import re
import time
import json
import logging
import threading
import sqlite3
import os
import requests
from datetime import datetime, timedelta
from flask import Flask, render_template, request, jsonify

import browser_bot as bb

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

app = Flask(__name__)
app.secret_key = os.urandom(24)

HISTORY_URL = 'https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json'
CURRENT_URL = 'https://draw.ar-lottery01.com/WinGo/WinGo_1M.json'

# ============================================================
# TELEGRAM PREDICTION CONFIG (from bot.py)
# ============================================================
BOT_TOKEN  = "8875019660:AAF-eeTNeFflg-rsjHAH6mC7OhaT9PdFeJ0"
CHANNEL_ID = '-1004387854784'
TG_API     = f"https://api.telegram.org/bot{BOT_TOKEN}"

# In-memory latest prediction
_latest_prediction = {"period": None, "color": None, "time": None}
_prediction_lock   = threading.Lock()
_tg_offset         = 0

# ============================================================
# DATABASE
# ============================================================

def get_db():
    con = sqlite3.connect('wingo_bot.db')
    con.row_factory = sqlite3.Row
    return con

def init_db():
    con = get_db()
    cur = con.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            period TEXT, bet_type TEXT, amount REAL,
            result TEXT, win INTEGER, balance REAL, created_at TEXT
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS stats (
            id INTEGER PRIMARY KEY CHECK (id=1),
            wins INTEGER DEFAULT 0, losses INTEGER DEFAULT 0,
            total INTEGER DEFAULT 0, today_wins INTEGER DEFAULT 0,
            today_losses INTEGER DEFAULT 0, profit REAL DEFAULT 0,
            today_profit REAL DEFAULT 0, balance REAL DEFAULT 0,
            last_reset DATE
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            id INTEGER PRIMARY KEY CHECK (id=1),
            bet_amount REAL DEFAULT 10,
            martingale_on INTEGER DEFAULT 0,
            martingale_step INTEGER DEFAULT 1,
            bot_running INTEGER DEFAULT 0,
            max_loss REAL DEFAULT 0,
            max_win REAL DEFAULT 0
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY CHECK (id=1),
            username TEXT, password TEXT
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            period TEXT UNIQUE,
            predicted_color TEXT,
            actual_color TEXT,
            won INTEGER,
            created_at TEXT,
            resolved_at TEXT
        )""")
    for tbl in ['stats', 'settings', 'sessions']:
        cur.execute(f"INSERT OR IGNORE INTO {tbl} (id) VALUES (1)")
    cur.execute("UPDATE stats SET last_reset=date('now') WHERE last_reset IS NULL")
    con.commit()
    con.close()

# ============================================================
# SETTINGS / STATS HELPERS
# ============================================================

def _get_settings():
    con = get_db()
    row = con.execute("SELECT * FROM settings WHERE id=1").fetchone()
    con.close()
    return dict(row) if row else {}

def _save_bet_db(period, bet_type, amount, result, win, balance):
    con = get_db()
    con.execute(
        "INSERT INTO bets (period,bet_type,amount,result,win,balance,created_at) VALUES (?,?,?,?,?,?,?)",
        (period, bet_type, amount, result, win, balance, datetime.now().isoformat())
    )
    today = datetime.now().date().isoformat()
    last = con.execute("SELECT last_reset FROM stats WHERE id=1").fetchone()[0]
    if last != today:
        con.execute("UPDATE stats SET today_wins=0,today_losses=0,today_profit=0,last_reset=? WHERE id=1", (today,))
    if win:
        con.execute("UPDATE stats SET wins=wins+1,total=total+1,today_wins=today_wins+1,"
                    "profit=profit+?,today_profit=today_profit+?,balance=? WHERE id=1", (amount, amount, balance))
    else:
        con.execute("UPDATE stats SET losses=losses+1,total=total+1,today_losses=today_losses+1,"
                    "profit=profit-?,today_profit=today_profit-?,balance=? WHERE id=1", (amount, amount, balance))
    con.commit()
    con.close()

# ============================================================
# GAME DATA (public JSON — no auth needed)
# ============================================================

def fetch_current_round():
    try:
        r = requests.get(f"{CURRENT_URL}?ts={int(time.time()*1000)}", timeout=8)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None

def fetch_recent_history(count=20):
    try:
        r = requests.get(f"{HISTORY_URL}?ts={int(time.time()*1000)}", timeout=8)
        if r.status_code == 200:
            data = r.json()
            items = data.get('data', {}).get('list', data.get('list', []))
            return items[:count]
    except Exception:
        pass
    return []

# ============================================================
# TELEGRAM PREDICTION SYSTEM (mirrors bot.py logic)
# ============================================================

def parse_prediction(text):
    """
    Parse a PREDICTION channel message.
    Format:  🎯 Period: 011064 / 🎨 Color: 🔴 RED
    Returns (period_str, 'RED'|'GREEN') or (None, None).
    """
    period_m = re.search(r'Period[:\s]+(\d+)', text)
    color_m  = re.search(r'Color[:\s🔴🟢]+\s*(RED|GREEN)', text, re.IGNORECASE)
    if period_m and color_m:
        return period_m.group(1).strip(), color_m.group(1).upper()
    return None, None

def parse_result(text):
    """
    Parse a RESULT channel message.
    Format:  🎯 Period: 011064 / ✅ WIN!  or  ❌ LOSS!
    Returns (period_str, True=win/False=loss) or (None, None).
    """
    period_m = re.search(r'Period[:\s]+(\d+)', text)
    win_m    = re.search(r'(✅\s*WIN|❌\s*LOSS)', text)
    if period_m and win_m:
        won = 'WIN' in win_m.group(1).upper()
        return period_m.group(1).strip(), won
    return None, None

def _save_prediction_db(period, color):
    try:
        con = get_db()
        con.execute(
            "INSERT OR IGNORE INTO predictions (period, predicted_color, created_at) VALUES (?,?,?)",
            (period, color, datetime.now().isoformat())
        )
        con.commit()
        con.close()
    except Exception as e:
        logging.error(f"_save_prediction_db error: {e}")

def _update_prediction_result_db(period, won):
    try:
        con = get_db()
        con.execute(
            "UPDATE predictions SET won=?, resolved_at=? WHERE period=?",
            (1 if won else 0, datetime.now().isoformat(), period)
        )
        con.commit()
        con.close()
    except Exception as e:
        logging.error(f"_update_prediction_result_db error: {e}")

def _poll_telegram():
    """Fetch new channel posts via getUpdates and extract predictions/results."""
    global _tg_offset
    try:
        resp = requests.get(
            f"{TG_API}/getUpdates",
            params={"offset": _tg_offset, "timeout": 5, "allowed_updates": ["channel_post"]},
            timeout=12
        )
        if resp.status_code != 200:
            return
        updates = resp.json().get("result", [])
        for upd in updates:
            _tg_offset = upd["update_id"] + 1
            post = upd.get("channel_post", {})
            chat_id = str(post.get("chat", {}).get("id", ""))
            if chat_id != str(CHANNEL_ID):
                continue
            text = post.get("text", "") or post.get("caption", "")
            if not text:
                continue

            if "PREDICTION" in text.upper() or "🔮" in text or "Color" in text:
                period, color = parse_prediction(text)
                if period and color:
                    with _prediction_lock:
                        _latest_prediction["period"] = period
                        _latest_prediction["color"]  = color
                        _latest_prediction["time"]   = datetime.now().isoformat()
                    _save_prediction_db(period, color)
                    logging.info(f"[TG-PRED] period={period} color={color}")

            if "WIN" in text.upper() or "LOSS" in text.upper() or "RESULT" in text.upper():
                period, won = parse_result(text)
                if period is not None:
                    _update_prediction_result_db(period, won)
                    logging.info(f"[TG-RESULT] period={period} won={won}")
    except Exception as e:
        logging.error(f"_poll_telegram error: {e}")

def _prediction_thread_loop():
    """Background thread: continuously poll Telegram for new predictions."""
    logging.info("Telegram prediction poller started")
    while True:
        _poll_telegram()
        time.sleep(10)

def get_prediction_stats():
    """Return prediction accuracy stats from DB."""
    try:
        con = get_db()
        total    = con.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
        resolved = con.execute("SELECT COUNT(*) FROM predictions WHERE won IS NOT NULL").fetchone()[0]
        wins     = con.execute("SELECT COUNT(*) FROM predictions WHERE won=1").fetchone()[0]
        recent   = con.execute(
            "SELECT period, predicted_color, actual_color, won, created_at, resolved_at "
            "FROM predictions ORDER BY id DESC LIMIT 20"
        ).fetchall()
        con.close()
        losses   = resolved - wins
        win_rate = round(wins / resolved * 100, 1) if resolved > 0 else 0.0
        return {
            "total":    total,
            "resolved": resolved,
            "wins":     wins,
            "losses":   losses,
            "pending":  total - resolved,
            "win_rate": win_rate,
            "recent":   [dict(r) for r in recent],
        }
    except Exception as e:
        logging.error(f"get_prediction_stats error: {e}")
        return {"total": 0, "resolved": 0, "wins": 0, "losses": 0, "pending": 0, "win_rate": 0.0, "recent": []}

# ============================================================
# AUTO-BET ENGINE
# ============================================================

_autobet_thread = None
_autobet_stop   = threading.Event()
_autobet_lock   = threading.Lock()

def _autobet_loop():
    logging.info("Auto-bet loop started (browser mode)")
    session = bb.get_session()
    last_period    = None
    martingale_step = 1
    base_amount    = None

    # navigate to game page first
    session.navigate_to_game()
    time.sleep(2)

    while not _autobet_stop.is_set():
        try:
            settings = _get_settings()
            if not settings.get('bot_running'):
                break

            if not session.is_logged_in:
                logging.warning("Auto-bet: browser not logged in, stopping")
                break

            if base_amount is None:
                base_amount = float(settings.get('bet_amount', 10))

            # get round data from public API (fast, no auth)
            rnd_data = fetch_current_round()
            if not rnd_data:
                time.sleep(3)
                continue

            nxt    = rnd_data.get('next', {})
            period = nxt.get('issueNumber') or rnd_data.get('current', {}).get('issueNumber')

            if not period or period == last_period:
                time.sleep(2)
                continue

            # check server time — don't bet in last 10 seconds of period
            srv_time = rnd_data.get('serverTime', '')
            try:
                sec = int(srv_time[-2:]) if srv_time else 0
            except Exception:
                sec = 0
            if sec >= 50:
                time.sleep(3)
                continue

            # predict — use latest Telegram channel signal
            with _prediction_lock:
                color = _latest_prediction.get("color") or "GREEN"

            # martingale
            if settings.get('martingale_on') and martingale_step > 1:
                amount = base_amount * (2 ** (martingale_step - 1))
            else:
                amount = base_amount

            # ── PLACE BET VIA BROWSER ──────────────────────────────────────
            logging.info(f"Auto-bet: period={period} color={color} amount={amount}")
            ok, msg = session.place_bet(color, amount)

            if ok:
                last_period = period
                logging.info(f"Bet placed OK: {msg}")

                # wait for round to finish
                time.sleep(62)

                # check result from public history API
                hist = fetch_recent_history(5)
                won = False
                result_color = None
                for h in hist:
                    if str(h.get('issueNumber')) == str(period):
                        result_color = h.get('colour', '')
                        won = color.lower() in result_color.lower()
                        break

                win_int    = 1 if won else 0
                result_str = result_color or 'unknown'
                balance    = session.get_balance() or 0.0
                _save_bet_db(period, color, amount, result_str, win_int, balance)

                if won:
                    martingale_step = 1
                else:
                    martingale_step = (martingale_step + 1) if settings.get('martingale_on') else 1
            else:
                logging.warning(f"Bet failed: {msg}")
                # try re-navigating to game page
                session.navigate_to_game()
                time.sleep(5)

        except Exception as e:
            logging.error(f"Auto-bet loop error: {e}")
            time.sleep(5)

    con = get_db()
    con.execute("UPDATE settings SET bot_running=0 WHERE id=1")
    con.commit()
    con.close()
    logging.info("Auto-bet loop stopped")

# ============================================================
# FLASK ROUTES
# ============================================================

@app.route('/')
def index():
    session = bb.get_session()
    return render_template('index.html',
                           logged_in=session.is_logged_in,
                           username=session.username or '')

@app.route('/api/login', methods=['POST'])
def api_login():
    data     = request.json or {}
    username = data.get('username', '').strip()
    password = data.get('password', '').strip()
    if not username or not password:
        return jsonify({"ok": False, "error": "Username and password required"})

    # save credentials for display / restart purposes
    con = get_db()
    con.execute("UPDATE sessions SET username=?,password=? WHERE id=1", (username, password))
    con.commit()
    con.close()

    session = bb.get_session()
    ok, err = session.login(username, password)
    if not ok:
        return jsonify({"ok": False, "error": err or "Login failed"})

    # after login, navigate to game page
    session.navigate_to_game()

    return jsonify({"ok": True, "username": username})

@app.route('/api/logout', methods=['POST'])
def api_logout():
    # stop auto-bet
    _autobet_stop.set()
    con = get_db()
    con.execute("UPDATE settings SET bot_running=0 WHERE id=1")
    con.commit()
    con.close()

    # close browser session
    bb.get_session().close()
    return jsonify({"ok": True})

@app.route('/api/status')
def api_status():
    session = bb.get_session()
    if not session.is_logged_in:
        return jsonify({"logged_in": False})

    rnd_data = fetch_current_round()
    history  = fetch_recent_history(20)
    settings = _get_settings()

    current_period = None
    countdown      = 60
    last_results   = []

    if rnd_data:
        nxt            = rnd_data.get('next', {})
        current_period = nxt.get('issueNumber')
        srv_time       = rnd_data.get('serverTime', '')
        try:
            sec       = int(srv_time[-2:]) if srv_time else 0
            countdown = max(0, 60 - sec)
        except Exception:
            countdown = 60

    for h in history[:10]:
        colour = (h.get('color') or h.get('colour') or '').lower()
        number = h.get('number', '')
        if 'violet' in colour:
            result_color = 'violet'
        elif 'green' in colour:
            result_color = 'green'
        elif 'red' in colour:
            result_color = 'red'
        else:
            result_color = 'green'
        last_results.append({
            "period": h.get('issueNumber', ''),
            "number": number,
            "color":  result_color,
        })

    with _prediction_lock:
        prediction = dict(_latest_prediction)

    con   = get_db()
    stats = con.execute("SELECT * FROM stats WHERE id=1").fetchone()
    bets  = con.execute("SELECT * FROM bets ORDER BY id DESC LIMIT 20").fetchall()
    con.close()

    pred_stats = get_prediction_stats()

    return jsonify({
        "logged_in":      True,
        "username":       session.username,
        "current_period": current_period,
        "countdown":      countdown,
        "prediction":     prediction,
        "prediction_stats": pred_stats,
        "last_results":   last_results,
        "stats":          dict(stats) if stats else {},
        "bets":           [dict(b) for b in bets],
        "bot_running":    bool(settings.get('bot_running')),
        "settings": {
            "bet_amount":    settings.get('bet_amount', 10),
            "martingale_on": bool(settings.get('martingale_on')),
            "max_loss":      settings.get('max_loss', 0),
            "max_win":       settings.get('max_win', 0),
        }
    })

@app.route('/api/balance')
def api_balance():
    session = bb.get_session()
    if not session.is_logged_in:
        return jsonify({"ok": False, "error": "Not logged in"})
    bal = session.get_balance()
    if bal is not None:
        return jsonify({"ok": True, "total": bal, "lottery": bal, "argame": 0})
    return jsonify({"ok": False, "error": "Could not read balance from page"})

@app.route('/api/bet', methods=['POST'])
def api_manual_bet():
    data   = request.json or {}
    color  = data.get('color', 'GREEN').upper()
    amount = float(data.get('amount', 10))

    session = bb.get_session()
    if not session.is_logged_in:
        return jsonify({"ok": False, "error": "Not logged in"})

    # get current period from public API
    rnd_data = fetch_current_round()
    period   = None
    if rnd_data:
        period = (rnd_data.get('next', {}).get('issueNumber')
                  or rnd_data.get('current', {}).get('issueNumber'))

    ok, msg = session.place_bet(color, amount)
    if ok:
        return jsonify({"ok": True, "period": period, "color": color, "amount": amount})
    return jsonify({"ok": False, "error": msg})

@app.route('/api/autobet/start', methods=['POST'])
def api_autobet_start():
    global _autobet_thread, _autobet_stop

    session = bb.get_session()
    if not session.is_logged_in:
        return jsonify({"ok": False, "error": "Not logged in — please login first"})

    data = request.json or {}
    con  = get_db()
    con.execute("UPDATE settings SET bet_amount=?,martingale_on=?,max_loss=?,max_win=?,bot_running=1 WHERE id=1", (
        float(data.get('bet_amount', 10)),
        1 if data.get('martingale_on') else 0,
        float(data.get('max_loss', 0)),
        float(data.get('max_win', 0)),
    ))
    con.commit()
    con.close()

    _autobet_stop.clear()
    with _autobet_lock:
        if _autobet_thread and _autobet_thread.is_alive():
            return jsonify({"ok": True, "msg": "Already running"})
        _autobet_thread = threading.Thread(target=_autobet_loop, daemon=True)
        _autobet_thread.start()
    return jsonify({"ok": True})

@app.route('/api/autobet/stop', methods=['POST'])
def api_autobet_stop():
    _autobet_stop.set()
    con = get_db()
    con.execute("UPDATE settings SET bot_running=0 WHERE id=1")
    con.commit()
    con.close()
    return jsonify({"ok": True})

@app.route('/api/settings', methods=['POST'])
def api_settings():
    data = request.json or {}
    con  = get_db()
    con.execute("UPDATE settings SET bet_amount=?,martingale_on=?,max_loss=?,max_win=? WHERE id=1", (
        float(data.get('bet_amount', 10)),
        1 if data.get('martingale_on') else 0,
        float(data.get('max_loss', 0)),
        float(data.get('max_win', 0)),
    ))
    con.commit()
    con.close()
    return jsonify({"ok": True})

@app.route('/api/history')
def api_history():
    limit = min(int(request.args.get('limit', 50)), 200)
    con   = get_db()
    rows  = con.execute("SELECT * FROM bets ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return jsonify([dict(r) for r in rows])

@app.route('/api/stats/reset', methods=['POST'])
def api_stats_reset():
    con = get_db()
    con.execute("UPDATE stats SET wins=0,losses=0,total=0,today_wins=0,today_losses=0,"
                "profit=0,today_profit=0,balance=0,last_reset=date('now') WHERE id=1")
    con.execute("DELETE FROM bets")
    con.commit()
    con.close()
    return jsonify({"ok": True})

@app.route('/api/prediction/stats')
def api_prediction_stats():
    with _prediction_lock:
        latest = dict(_latest_prediction)
    stats = get_prediction_stats()
    stats["latest"] = latest
    return jsonify(stats)

@app.route('/api/browser/screenshot')
def api_screenshot():
    """Return a base64 screenshot of the current browser page (debug)."""
    import base64
    session = bb.get_session()
    if not session.is_logged_in or not session._page:
        return jsonify({"ok": False, "error": "No active browser session"})
    try:
        with session._lock:
            png = session._page.screenshot()
        b64 = base64.b64encode(png).decode()
        return jsonify({"ok": True, "image": f"data:image/png;base64,{b64}"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == '__main__':
    init_db()
    threading.Thread(target=_prediction_thread_loop, daemon=True).start()
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
