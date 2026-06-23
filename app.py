#!/usr/bin/env python3
"""
WINGO AUTO-BET WEBSITE - dkwin9.com
Flask web dashboard for WinGo color prediction auto-betting.
"""

import re
import time
import json
import hashlib
import uuid
import logging
import requests
import threading
import sqlite3
import os
import random as rnd
from datetime import datetime, timedelta
from flask import Flask, render_template, request, jsonify, session

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

app = Flask(__name__)
app.secret_key = os.urandom(24)

# ============================================================
# CONFIG
# ============================================================

LOGIN_URL   = 'https://api.dkwinapi.com/api/webapi/Login'
BET_URL     = 'https://api.ar-lottery01.com/api/Lottery/WinGoBet'
BALANCE_URL = 'https://api.dkwinapi.com/api/webapi/GetARGameAndPlatWallets'
CURRENT_URL = 'https://draw.ar-lottery01.com/WinGo/WinGo_1M.json'
HISTORY_URL = 'https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json'
PERIOD_URL  = 'https://api.dkwinapi.com/api/webapi/GetGameIssue'

DEVICE_ID = 'd34d7b53b3c0fa7a166abe792cbdbbd5'

# ============================================================
# DATABASE SETUP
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
            username TEXT, password TEXT, token TEXT,
            token_expiry TEXT, lottery_token TEXT, login_time TEXT
        )""")
    for tbl in ['stats', 'settings', 'sessions']:
        cur.execute(f"INSERT OR IGNORE INTO {tbl} (id) VALUES (1)")
    cur.execute("UPDATE stats SET last_reset=date('now') WHERE last_reset IS NULL")
    con.commit()
    con.close()

# ============================================================
# SIGNING  (dkwinapi.com uses MD5 + UUID hex random)
# ============================================================

_SIG_EXCLUDE = {"signature", "track", "xosoBettingData"}

def _make_random_uuid():
    return uuid.uuid4().hex

def _make_random_12():
    return rnd.randint(10**11, 10**12 - 1)

def _sign(payload_dict):
    sorted_keys = sorted(payload_dict.keys())
    filtered = {}
    for k in sorted_keys:
        v = payload_dict[k]
        if v is None or v == "" or isinstance(v, (dict, list)):
            continue
        if k in _SIG_EXCLUDE:
            continue
        filtered[k] = v
    raw = json.dumps(filtered, separators=(',', ':'))
    return hashlib.md5(raw.encode()).hexdigest().upper()

def _signed(base, use_12=False):
    base["random"] = _make_random_12() if use_12 else _make_random_uuid()
    base["signature"] = _sign(base)
    base["timestamp"] = int(time.time())
    return base

# ============================================================
# HEADERS
# ============================================================

def _headers(token="", origin="https://dkwin9.com"):
    return {
        "accept": "application/json, text/plain, */*",
        "ar-origin": origin,
        "authorization": f"Bearer {token}" if token else "",
        "content-type": "application/json;charset=UTF-8",
        "origin": origin,
        "referer": f"{origin}/",
        "user-agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Mobile Safari/537.36",
    }

def _lottery_headers(token):
    return {**_headers(token), "ar-origin": "https://dkwin9.com"}

# ============================================================
# SESSION DB HELPERS
# ============================================================

def get_session_db():
    con = get_db()
    row = con.execute("SELECT * FROM sessions WHERE id=1").fetchone()
    con.close()
    return dict(row) if row else {}

def save_session_db(username, password, token, token_expiry, lottery_token=None):
    con = get_db()
    con.execute(
        "UPDATE sessions SET username=?,password=?,token=?,token_expiry=?,lottery_token=?,login_time=? WHERE id=1",
        (username, password, token, token_expiry, lottery_token, datetime.now().isoformat())
    )
    con.commit(); con.close()

def clear_session_db():
    con = get_db()
    con.execute("UPDATE sessions SET username=NULL,password=NULL,token=NULL,token_expiry=NULL,lottery_token=NULL,login_time=NULL WHERE id=1")
    con.commit(); con.close()

# ============================================================
# AUTH / TOKEN
# ============================================================

def do_login(username, password):
    payload = {
        "username": username, "pwd": password,
        "phonetype": 1, "logintype": "mobile",
        "packId": "", "deviceId": DEVICE_ID,
        "pixelId": "", "fbcId": "", "fbc": "", "fbp": "", "adId": "",
        "language": 0,
    }
    _signed(payload)
    try:
        r = requests.post(LOGIN_URL, json=payload, headers=_headers(), timeout=15)
        if r.status_code != 200:
            return None, None, f"HTTP {r.status_code}"
        data = r.json()
        inner = data.get('data') or {}
        token = (data.get('token') or data.get('accessToken')
                 or inner.get('token') or inner.get('accessToken'))
        lottery_token = None
        lottery_url = inner.get('lotteryLoginUrl', '')
        if lottery_url and 'Token=' in lottery_url:
            try:
                lottery_token = lottery_url.split('Token=', 1)[1].split('&')[0]
            except Exception:
                pass
        if not token:
            return None, None, data.get('msg', 'Login failed')
        return token, lottery_token, None
    except Exception as e:
        return None, None, str(e)

def refresh_token_if_needed():
    sess = get_session_db()
    if not sess.get('username') or not sess.get('password'):
        return sess.get('token'), sess.get('lottery_token')
    expiry = sess.get('token_expiry')
    if expiry:
        try:
            if datetime.now() < datetime.fromisoformat(expiry) - timedelta(minutes=5):
                return sess['token'], sess.get('lottery_token')
        except Exception:
            pass
    token, lottery_token, err = do_login(sess['username'], sess['password'])
    if token:
        expiry = (datetime.now() + timedelta(hours=2)).isoformat()
        save_session_db(sess['username'], sess['password'], token, expiry, lottery_token)
        return token, lottery_token
    return None, None

# ============================================================
# GAME DATA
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

def get_balance(token):
    try:
        payload = _signed({"language": 0})
        r = requests.post(BALANCE_URL, json=payload, headers=_headers(token), timeout=10)
        if r.status_code == 200:
            wallets = r.json().get('data', {}).get('thidGameBalanceList', [])
            result = {"lottery": 0.0, "argame": 0.0}
            for w in wallets:
                code = (w.get('vendorCode') or '').upper()
                bal = float(w.get('balance', 0))
                if code == 'LOTTERY': result['lottery'] = bal
                elif code == 'ARGAME': result['argame'] = bal
            result['total'] = result['lottery'] + result['argame']
            return result
    except Exception:
        pass
    return None

def place_bet(lottery_token, period, bet_type, amount):
    bet_content = "Color_Red" if bet_type.upper() == "RED" else "Color_Green"
    payload = {
        "gameCode": "WinGo_1M",
        "issueNumber": str(period),
        "amount": amount,
        "betMultiple": 1,
        "betContent": bet_content,
        "language": 0,
    }
    payload["random"] = _make_random_12()
    payload["signature"] = _sign(payload)
    payload["timestamp"] = int(time.time())
    try:
        r = requests.post(BET_URL, json=payload, headers=_lottery_headers(lottery_token), timeout=15)
        if r.status_code == 200:
            return r.json()
        return {"code": r.status_code, "msg": f"HTTP {r.status_code}"}
    except Exception as e:
        return {"code": -1, "msg": str(e)}

# ============================================================
# PREDICTION  (same logic as bot)
# ============================================================

def predict_color(history):
    if not history:
        return "GREEN"
    red_count = sum(1 for h in history[:5] if 'red' in (h.get('color') or h.get('colour') or '').lower())
    return "RED" if red_count >= 3 else "GREEN"

def get_colour_from_number(num):
    try:
        n = int(num) % 10
        if n in (1, 3, 7, 9): return "GREEN"
        if n in (2, 4, 6, 8): return "RED"
        if n == 0: return "RED"    # violet+red
        if n == 5: return "GREEN"  # violet+green
    except Exception:
        pass
    return None

# ============================================================
# AUTO-BET ENGINE
# ============================================================

_autobet_thread = None
_autobet_stop = threading.Event()
_autobet_lock = threading.Lock()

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
        con.execute("UPDATE stats SET wins=wins+1,total=total+1,today_wins=today_wins+1,profit=profit+?,today_profit=today_profit+?,balance=? WHERE id=1", (amount, amount, balance))
    else:
        con.execute("UPDATE stats SET losses=losses+1,total=total+1,today_losses=today_losses+1,profit=profit-?,today_profit=today_profit-?,balance=? WHERE id=1", (amount, amount, balance))
    con.commit(); con.close()

def _autobet_loop():
    logging.info("Auto-bet loop started")
    last_period = None
    martingale_step = 1
    base_amount = None

    while not _autobet_stop.is_set():
        try:
            settings = _get_settings()
            if not settings.get('bot_running'):
                break

            main_token, lottery_token = refresh_token_if_needed()
            if not main_token or not lottery_token:
                time.sleep(5)
                continue

            if base_amount is None:
                base_amount = float(settings.get('bet_amount', 10))

            # Get current round
            rnd_data = fetch_current_round()
            if not rnd_data:
                time.sleep(3)
                continue

            current = rnd_data.get('current', {})
            nxt = rnd_data.get('next', {})
            period = nxt.get('issueNumber') or current.get('issueNumber')

            if not period or period == last_period:
                time.sleep(2)
                continue

            # Wait for good betting window (not too late in minute)
            srv_time = rnd_data.get('serverTime', '')
            try:
                sec = int(srv_time[-2:]) if srv_time else 0
            except Exception:
                sec = 0
            if sec >= 50:
                time.sleep(3)
                continue

            # Predict
            history = fetch_recent_history(10)
            color = predict_color(history)

            # Martingale amount
            if settings.get('martingale_on') and martingale_step > 1:
                amount = base_amount * (2 ** (martingale_step - 1))
            else:
                amount = base_amount

            # Place bet
            logging.info(f"Auto-bet: period={period} color={color} amount={amount}")
            resp = place_bet(lottery_token, period, color, amount)

            code = resp.get('code', -1)
            if code == 0:
                last_period = period
                logging.info(f"Bet placed OK: {resp}")
                # Wait for result
                time.sleep(62)
                # Refresh balance
                bal_data = get_balance(main_token)
                balance = bal_data['total'] if bal_data else 0
                # Check history for result
                hist = fetch_recent_history(5)
                won = False
                result_color = None
                for h in hist:
                    if str(h.get('issueNumber')) == str(period):
                        result_color = h.get('colour', '')
                        won = color.lower() in result_color.lower()
                        break
                win_int = 1 if won else 0
                result_str = result_color or 'unknown'
                _save_bet_db(period, color, amount, result_str, win_int, balance)
                if won:
                    martingale_step = 1
                else:
                    martingale_step = martingale_step + 1 if settings.get('martingale_on') else 1
            else:
                logging.warning(f"Bet failed: code={code} msg={resp.get('msg')}")
                time.sleep(5)
        except Exception as e:
            logging.error(f"Auto-bet loop error: {e}")
            time.sleep(5)

    con = get_db()
    con.execute("UPDATE settings SET bot_running=0 WHERE id=1")
    con.commit(); con.close()
    logging.info("Auto-bet loop stopped")

# ============================================================
# FLASK ROUTES
# ============================================================

@app.route('/')
def index():
    sess = get_session_db()
    logged_in = bool(sess.get('token') and sess.get('username'))
    return render_template('index.html', logged_in=logged_in, username=sess.get('username', ''))

@app.route('/api/login', methods=['POST'])
def api_login():
    data = request.json or {}
    username = data.get('username', '').strip()
    password = data.get('password', '').strip()
    if not username or not password:
        return jsonify({"ok": False, "error": "Username and password required"})
    token, lottery_token, err = do_login(username, password)
    if not token:
        return jsonify({"ok": False, "error": err or "Login failed"})
    expiry = (datetime.now() + timedelta(hours=2)).isoformat()
    save_session_db(username, password, token, expiry, lottery_token)
    return jsonify({
        "ok": True,
        "username": username,
        "has_lottery_token": bool(lottery_token)
    })

@app.route('/api/logout', methods=['POST'])
def api_logout():
    con = get_db()
    con.execute("UPDATE settings SET bot_running=0 WHERE id=1")
    con.commit(); con.close()
    _autobet_stop.set()
    clear_session_db()
    return jsonify({"ok": True})

@app.route('/api/status')
def api_status():
    sess = get_session_db()
    if not sess.get('token'):
        return jsonify({"logged_in": False})

    rnd_data = fetch_current_round()
    history = fetch_recent_history(20)
    settings = _get_settings()

    current_period = None
    server_time = None
    countdown = 60
    last_results = []

    if rnd_data:
        nxt = rnd_data.get('next', {})
        current_period = nxt.get('issueNumber')
        server_time = rnd_data.get('serverTime', '')
        try:
            sec = int(server_time[-2:]) if server_time else 0
            countdown = max(0, 60 - sec)
        except Exception:
            countdown = 60

    for h in history[:10]:
        colour = (h.get('color') or h.get('colour') or '').lower()
        number = h.get('number', '')
        if 'violet' in colour and 'red' in colour:
            result_color = 'violet'
        elif 'violet' in colour and 'green' in colour:
            result_color = 'violet'
        elif 'violet' in colour:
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
            "color": result_color,
        })

    prediction = predict_color(history)

    con = get_db()
    stats = con.execute("SELECT * FROM stats WHERE id=1").fetchone()
    bets = con.execute("SELECT * FROM bets ORDER BY id DESC LIMIT 20").fetchall()
    con.close()

    stats_dict = dict(stats) if stats else {}
    bets_list = [dict(b) for b in bets]

    return jsonify({
        "logged_in": True,
        "username": sess.get('username'),
        "current_period": current_period,
        "countdown": countdown,
        "prediction": prediction,
        "last_results": last_results,
        "stats": stats_dict,
        "bets": bets_list,
        "bot_running": bool(settings.get('bot_running')),
        "settings": {
            "bet_amount": settings.get('bet_amount', 10),
            "martingale_on": bool(settings.get('martingale_on')),
            "max_loss": settings.get('max_loss', 0),
            "max_win": settings.get('max_win', 0),
        }
    })

@app.route('/api/balance')
def api_balance():
    main_token, _ = refresh_token_if_needed()
    if not main_token:
        return jsonify({"ok": False, "error": "Not logged in"})
    bal = get_balance(main_token)
    if bal:
        return jsonify({"ok": True, **bal})
    return jsonify({"ok": False, "error": "Failed to fetch balance"})

@app.route('/api/bet', methods=['POST'])
def api_manual_bet():
    data = request.json or {}
    color = data.get('color', 'GREEN').upper()
    amount = float(data.get('amount', 10))
    main_token, lottery_token = refresh_token_if_needed()
    if not lottery_token:
        return jsonify({"ok": False, "error": "Not logged in or no lottery token"})

    rnd_data = fetch_current_round()
    if not rnd_data:
        return jsonify({"ok": False, "error": "Could not get current period"})
    period = rnd_data.get('next', {}).get('issueNumber') or rnd_data.get('current', {}).get('issueNumber')

    resp = place_bet(lottery_token, period, color, amount)
    code = resp.get('code', -1)
    if code == 0:
        return jsonify({"ok": True, "period": period, "color": color, "amount": amount})
    return jsonify({"ok": False, "error": resp.get('msg', 'Bet failed'), "code": code})

@app.route('/api/autobet/start', methods=['POST'])
def api_autobet_start():
    global _autobet_thread, _autobet_stop
    data = request.json or {}
    # Save settings
    con = get_db()
    con.execute("UPDATE settings SET bet_amount=?,martingale_on=?,max_loss=?,max_win=?,bot_running=1 WHERE id=1", (
        float(data.get('bet_amount', 10)),
        1 if data.get('martingale_on') else 0,
        float(data.get('max_loss', 0)),
        float(data.get('max_win', 0)),
    ))
    con.commit(); con.close()

    main_token, lottery_token = refresh_token_if_needed()
    if not lottery_token:
        return jsonify({"ok": False, "error": "Not logged in or no lottery token"})

    _autobet_stop.clear()
    with _autobet_lock:
        if _autobet_thread and _autobet_thread.is_alive():
            return jsonify({"ok": True, "msg": "Already running"})
        _autobet_thread = threading.Thread(target=_autobet_loop, daemon=True)
        _autobet_thread.start()
    return jsonify({"ok": True})

@app.route('/api/autobet/stop', methods=['POST'])
def api_autobet_stop():
    global _autobet_stop
    _autobet_stop.set()
    con = get_db()
    con.execute("UPDATE settings SET bot_running=0 WHERE id=1")
    con.commit(); con.close()
    return jsonify({"ok": True})

@app.route('/api/settings', methods=['POST'])
def api_settings():
    data = request.json or {}
    con = get_db()
    con.execute("UPDATE settings SET bet_amount=?,martingale_on=?,max_loss=?,max_win=? WHERE id=1", (
        float(data.get('bet_amount', 10)),
        1 if data.get('martingale_on') else 0,
        float(data.get('max_loss', 0)),
        float(data.get('max_win', 0)),
    ))
    con.commit(); con.close()
    return jsonify({"ok": True})

@app.route('/api/history')
def api_history():
    limit = min(int(request.args.get('limit', 50)), 200)
    con = get_db()
    rows = con.execute("SELECT * FROM bets ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return jsonify([dict(r) for r in rows])

@app.route('/api/stats/reset', methods=['POST'])
def api_stats_reset():
    con = get_db()
    con.execute("UPDATE stats SET wins=0,losses=0,total=0,today_wins=0,today_losses=0,profit=0,today_profit=0,balance=0,last_reset=date('now') WHERE id=1")
    con.execute("DELETE FROM bets")
    con.commit(); con.close()
    return jsonify({"ok": True})

# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == '__main__':
    init_db()
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
