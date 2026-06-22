#!/usr/bin/env python3
"""
WINGO AUTO-BET BOT - dkwin9.com
Premium system, token-based login, martingale, inline buttons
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

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
from datetime import datetime, timedelta
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

# ============================================================
# CONFIG
# ============================================================

BOT_TOKEN = "8875019660:AAF-eeTNeFflg-rsjHAH6mC7OhaT9PdFeJ0"
bot = telebot.TeleBot(BOT_TOKEN)

# API endpoints
LOGIN_URL    = 'https://api.dkwinapi.com/api/webapi/Login'
BET_URL      = 'https://api.ar-lottery01.com/api/Lottery/WinGoBet'  # FIXED
BALANCE_URL  = 'https://api.dkwinapi.com/api/webapi/GetARGameAndPlatWallets'
RESULT_URL   = 'https://api.ar-lottery01.com/api/Lottery/GetWinLossResult'
HISTORY_URL  = 'https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json'
CURRENT_URL  = 'https://draw.ar-lottery01.com/WinGo/WinGo_1M.json'

DEVICE_ID       = 'd34d7b53b3c0fa7a166abe792cbdbbd5'
DEFAULT_AMOUNT  = 1
DEFAULT_CHANNEL = '-1004387854784'

# ============================================================
# PREMIUM SYSTEM
# ============================================================

PREMIUM_FILE = 'premium.txt'

def is_premium(user_id):
    if not os.path.exists(PREMIUM_FILE):
        return True
    try:
        with open(PREMIUM_FILE, 'r') as f:
            premium_users = [line.strip() for line in f if line.strip()]
            return str(user_id) in premium_users
    except:
        return False

def add_premium(user_id):
    if is_premium(user_id):
        return False
    with open(PREMIUM_FILE, 'a') as f:
        f.write(f"{user_id}\n")
    return True

def remove_premium(user_id):
    if not os.path.exists(PREMIUM_FILE):
        return False
    with open(PREMIUM_FILE, 'r') as f:
        lines = [line.strip() for line in f if line.strip()]
    if str(user_id) not in lines:
        return False
    lines.remove(str(user_id))
    with open(PREMIUM_FILE, 'w') as f:
        f.write("\n".join(lines))
    return True

def get_premium_users():
    if not os.path.exists(PREMIUM_FILE):
        return []
    with open(PREMIUM_FILE, 'r') as f:
        return [line.strip() for line in f if line.strip()]

# ============================================================
# DATABASE
# ============================================================

def init_db():
    con = sqlite3.connect('wingo_bot.db')
    cur = con.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            period TEXT,
            bet_type TEXT,
            amount INTEGER,
            result TEXT,
            win INTEGER,
            balance INTEGER,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS stats (
            id INTEGER PRIMARY KEY CHECK (id=1),
            wins INTEGER DEFAULT 0,
            losses INTEGER DEFAULT 0,
            total INTEGER DEFAULT 0,
            today_wins INTEGER DEFAULT 0,
            today_losses INTEGER DEFAULT 0,
            profit INTEGER DEFAULT 0,
            today_profit INTEGER DEFAULT 0,
            best_streak INTEGER DEFAULT 0,
            worst_streak INTEGER DEFAULT 0,
            balance INTEGER DEFAULT 0,
            last_reset DATE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            id INTEGER PRIMARY KEY CHECK (id=1),
            bet_amount INTEGER DEFAULT 1,
            martingale_on INTEGER DEFAULT 0,
            martingale_step INTEGER DEFAULT 1,
            channel_id TEXT DEFAULT '-1004387854784',
            notifications_on INTEGER DEFAULT 1,
            bot_running INTEGER DEFAULT 0,
            admin_chat_id INTEGER DEFAULT NULL
        )
    """)
    
    # Check if admin_chat_id column exists, if not add it
    cur.execute("PRAGMA table_info(settings)")
    columns = [row[1] for row in cur.fetchall()]
    if 'admin_chat_id' not in columns:
        cur.execute("ALTER TABLE settings ADD COLUMN admin_chat_id INTEGER DEFAULT NULL")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY CHECK (id=1),
            username TEXT,
            password TEXT,
            token TEXT,
            token_expiry TEXT,
            lottery_token TEXT,
            login_time TEXT
        )
    """)

    # Add missing columns for existing DBs
    cur.execute("PRAGMA table_info(sessions)")
    session_cols = [row[1] for row in cur.fetchall()]
    if 'password' not in session_cols:
        cur.execute("ALTER TABLE sessions ADD COLUMN password TEXT DEFAULT NULL")
    if 'lottery_token' not in session_cols:
        cur.execute("ALTER TABLE sessions ADD COLUMN lottery_token TEXT DEFAULT NULL")

    cur.execute("INSERT OR IGNORE INTO stats (id,last_reset) VALUES (1,date('now'))")
    cur.execute("INSERT OR IGNORE INTO settings (id) VALUES (1)")
    cur.execute("INSERT OR IGNORE INTO sessions (id) VALUES (1)")
    con.commit()
    con.close()

# ============================================================
# DATABASE HELPERS
# ============================================================

def save_bet(period, bet_type, amount, result, win, balance):
    con = sqlite3.connect('wingo_bot.db')
    con.execute("""
        INSERT INTO bets (period, bet_type, amount, result, win, balance, created_at)
        VALUES (?,?,?,?,?,?,?)
    """, (period, bet_type, amount, result, win, balance, datetime.now().isoformat()))
    con.commit()
    con.close()

def update_stats(win, amount):
    con = sqlite3.connect('wingo_bot.db')
    today = datetime.now().date().isoformat()
    cur = con.execute("SELECT last_reset FROM stats WHERE id=1")
    last_reset = cur.fetchone()[0]
    if last_reset != today:
        con.execute(
            "UPDATE stats SET today_wins=0, today_losses=0, today_profit=0, last_reset=? WHERE id=1",
            (today,)
        )
    if win:
        con.execute(
            "UPDATE stats SET wins=wins+1, total=total+1, today_wins=today_wins+1, "
            "profit=profit+?, today_profit=today_profit+? WHERE id=1",
            (amount, amount)
        )
    else:
        con.execute(
            "UPDATE stats SET losses=losses+1, total=total+1, today_losses=today_losses+1, "
            "profit=profit-?, today_profit=today_profit-? WHERE id=1",
            (amount, amount)
        )
    con.commit()
    con.close()

def update_balance(balance):
    con = sqlite3.connect('wingo_bot.db')
    con.execute("UPDATE stats SET balance=? WHERE id=1", (balance,))
    con.commit()
    con.close()

def get_stats():
    con = sqlite3.connect('wingo_bot.db')
    row = con.execute("SELECT * FROM stats WHERE id=1").fetchone()
    con.close()
    if row:
        return {
            "wins": row[1], "losses": row[2], "total": row[3],
            "today_wins": row[4], "today_losses": row[5],
            "profit": row[6], "today_profit": row[7],
            "best_streak": row[8], "worst_streak": row[9],
            "balance": row[10]
        }
    return None

def get_setting(key):
    con = sqlite3.connect('wingo_bot.db')
    row = con.execute(f"SELECT {key} FROM settings WHERE id=1").fetchone()
    con.close()
    return row[0] if row else None

def update_setting(key, value):
    con = sqlite3.connect('wingo_bot.db')
    con.execute(f"UPDATE settings SET {key}=? WHERE id=1", (value,))
    con.commit()
    con.close()

def get_session():
    con = sqlite3.connect('wingo_bot.db')
    row = con.execute("SELECT username, password, token, token_expiry, lottery_token FROM sessions WHERE id=1").fetchone()
    con.close()
    if row:
        return {"username": row[0], "password": row[1], "token": row[2], "token_expiry": row[3], "lottery_token": row[4]}
    return None

def save_session(username, token, token_expiry, password=None, lottery_token=None):
    con = sqlite3.connect('wingo_bot.db')
    con.execute(
        "UPDATE sessions SET username=?, password=?, token=?, token_expiry=?, lottery_token=?, login_time=? WHERE id=1",
        (username, password, token, token_expiry, lottery_token, datetime.now().isoformat())
    )
    con.commit()
    con.close()

def clear_session():
    con = sqlite3.connect('wingo_bot.db')
    con.execute(
        "UPDATE sessions SET username=NULL, password=NULL, token=NULL, token_expiry=NULL, lottery_token=NULL, login_time=NULL WHERE id=1"
    )
    con.commit()
    con.close()

def auto_refresh_token():
    """
    Re-login if the main token is expired. Returns (main_token, lottery_token) tuple.
    lottery_token is what ar-lottery01.com needs for betting.
    """
    session = get_session()
    if not session or not session.get('username') or not session.get('password'):
        logging.warning("auto_refresh_token: no stored credentials")
        if session:
            return session.get('token'), session.get('lottery_token')
        return None, None

    # Check if main token is still valid (with 5 min buffer)
    expiry = session.get('token_expiry')
    if expiry:
        try:
            expiry_dt = datetime.fromisoformat(expiry)
            if datetime.now() < expiry_dt - timedelta(minutes=5):
                return session['token'], session.get('lottery_token')
        except Exception:
            pass

    logging.info("auto_refresh_token: token expired, re-logging in...")
    _notify_admin("🔄 Token expired — auto re-logging in...")

    new_main, new_lottery = login(session['username'], session['password'])
    if new_main:
        new_expiry = (datetime.now() + timedelta(hours=2)).isoformat()
        save_session(session['username'], new_main, new_expiry,
                     password=session['password'], lottery_token=new_lottery)
        logging.info("auto_refresh_token: re-login successful")
        _notify_admin("✅ Auto re-login successful — resuming bets.")
        return new_main, new_lottery
    else:
        logging.error("auto_refresh_token: re-login FAILED")
        _notify_admin("❌ Auto re-login FAILED — please login again manually.")
        return None, None

def get_bet_history(limit=20):
    con = sqlite3.connect('wingo_bot.db')
    rows = con.execute("""
        SELECT period, bet_type, amount, result, win, balance, created_at
        FROM bets ORDER BY id DESC LIMIT ?
    """, (limit,)).fetchall()
    con.close()
    return rows

# ============================================================
# LOGIN — rebuilt from JS source (index-BwMOg3tz.js)
# Real algorithm:
#   1. random = uuid4().hex  (set on payload first)
#   2. Sort all payload keys alphabetically
#   3. Exclude: empty string, None, keys in {signature, track, xosoBettingData}
#   4. Keep 0 values
#   5. signature = MD5(JSON.stringify(filtered_sorted)).upper()
#   6. timestamp is set AFTER signature (so NOT included in signature)
# ============================================================

_SIG_EXCLUDE = {"signature", "track", "xosoBettingData"}

def _make_random():
    """32-char lowercase hex string — matches real API format."""
    return uuid.uuid4().hex

def _make_signature(payload_dict):
    """
    Compute signature from a payload dict (without timestamp/signature set yet).
    Mirrors the interceptor logic found in the frontend JS bundle.
    """
    sorted_keys = sorted(payload_dict.keys())
    filtered = {}
    for k in sorted_keys:
        v = payload_dict[k]
        if v is None or v == "":
            continue
        if k in _SIG_EXCLUDE:
            continue
        filtered[k] = v
    raw = json.dumps(filtered, separators=(',', ':'))
    return hashlib.md5(raw.encode()).hexdigest().upper()

def _login_headers():
    return {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-US",
        "ar-origin": "https://dkwin9.com",
        "ar-real-ip": "",
        "authorization": "",
        "content-type": "application/json;charset=UTF-8",
        "origin": "https://dkwin9.com",
        "priority": "u=1, i",
        "referer": "https://dkwin9.com/",
        "sec-ch-ua": '"Chromium";v="127", "Not)A;Brand";v="99", "Microsoft Edge Simulate";v="127", "Lemur";v="127"',
        "sec-ch-ua-mobile": "?1",
        "sec-ch-ua-platform": '"Android"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "cross-site",
        "user-agent": (
            "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/127.0.0.0 Mobile Safari/537.36"
        ),
    }

def login(username, password):
    """
    POST to LOGIN_URL.
    Returns the bearer token string on success, None on failure.
    """
    payload = {
        "username":  username,
        "pwd":       password,
        "phonetype": 1,
        "logintype": "mobile",
        "packId":    "",
        "deviceId":  DEVICE_ID,
        "pixelId":   "",
        "fbcId":     "",
        "fbc":       "",
        "fbp":       "",
        "adId":      "",
        "language":  0,
        "random":    _make_random(),
    }
    payload["signature"] = _make_signature(payload)
    payload["timestamp"] = int(time.time())

    try:
        resp = requests.post(
            LOGIN_URL,
            json=payload,
            headers=_login_headers(),
            timeout=15
        )
        if resp.status_code == 200:
            data = resp.json()
            inner = data.get('data') or {}
            # Main platform token (for dkwinapi.com endpoints)
            main_token = (
                data.get('token')
                or data.get('accessToken')
                or inner.get('token')
                or inner.get('accessToken')
            )
            # Lottery token — embedded in lotteryLoginUrl as ?Token=<jwt>
            lottery_token = None
            lottery_url = inner.get('lotteryLoginUrl', '')
            if lottery_url and 'Token=' in lottery_url:
                try:
                    lottery_token = lottery_url.split('Token=', 1)[1].split('&')[0]
                except Exception:
                    pass
            logging.info(f"LOGIN main_token: {str(main_token)[:30] if main_token else 'NONE'}")
            logging.info(f"LOGIN lottery_token: {str(lottery_token)[:30] if lottery_token else 'NONE'}")
            return main_token, lottery_token
        logging.error(f"LOGIN failed HTTP {resp.status_code}: {resp.text[:300]}")
        return None, None
    except Exception as e:
        logging.error(f"LOGIN exception: {e}")
        return None, None

# ============================================================
# API FUNCTIONS  (balance / bet / result / history)
# ============================================================

def _api_headers(token):
    return {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-US",
        "ar-origin": "https://dkwin9.com",  # FIXED: Added ar-origin
        "authorization": f"Bearer {token}",
        "content-type": "application/json;charset=UTF-8",
        "origin": "https://dkwin9.com",
        "priority": "u=1, i",
        "referer": "https://dkwin9.com/",
        "sec-ch-ua": '"Chromium";v="127", "Not)A;Brand";v="99", "Microsoft Edge Simulate";v="127", "Lemur";v="127"',
        "sec-ch-ua-mobile": "?1",
        "sec-ch-ua-platform": '"Android"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "cross-site",
        "user-agent": (
            "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/127.0.0.0 Mobile Safari/537.36"
        ),
    }

def _signed_payload(base_dict):
    """Add random, signature, timestamp to any API payload dict."""
    base_dict["random"] = _make_random()
    base_dict["signature"] = _make_signature(base_dict)
    base_dict["timestamp"] = int(time.time())
    return base_dict

def get_balance(token):
    """
    Returns dict: {"lottery": float, "argame": float, "total": float}
    Uses POST to GetARGameAndPlatWallets (language=0 integer as per curl).
    """
    try:
        payload = _signed_payload({"language": 0})
        resp = requests.post(
            BALANCE_URL,
            json=payload,
            headers=_api_headers(token),
            timeout=10
        )
        if resp.status_code == 200:
            data = resp.json().get('data', {})
            wallets = data.get('thidGameBalanceList', [])
            result = {"lottery": 0.0, "argame": 0.0}
            for w in wallets:
                code = (w.get('vendorCode') or '').upper()
                bal  = float(w.get('balance', 0))
                if code == 'LOTTERY':
                    result['lottery'] = bal
                elif code == 'ARGAME':
                    result['argame'] = bal
            result['total'] = result['lottery'] + result['argame']
            return result
        return None
    except Exception:
        return None

def get_current_period(token):
    """
    Fetch the live current period from GetGameIssue.
    Returns (issueNumber, seconds_elapsed) or (None, None).
    typeId=1 → WinGo 1Min
    """
    try:
        payload = _signed_payload({"typeId": 1, "language": 0})
        resp = requests.post(
            "https://api.dkwinapi.com/api/webapi/GetGameIssue",
            json=payload,
            headers=_api_headers(token),
            timeout=10
        )
        if resp.status_code == 200:
            data = resp.json().get('data', {})
            issue = data.get('issueNumber')
            svc   = data.get('serviceTime', '')
            try:
                from datetime import datetime as _dt
                sec = _dt.strptime(svc, '%Y-%m-%d %H:%M:%S').second
            except Exception:
                sec = 0
            return issue, sec
        return None, None
    except Exception:
        return None, None

def place_bet(token, period, bet_type, amount):
    """
    POST to WinGoBet (correct endpoint).
    betContent: 'Color_Red' or 'Color_Green'
    gameCode: 'WinGo_1M' for 1-minute game
    """
    # Convert to the format the API expects
    bet_content = "Color_Red" if bet_type.upper() == "RED" else "Color_Green"
    
    payload = {
        "gameCode": "WinGo_1M",
        "issueNumber": str(period),
        "amount": amount,
        "betMultiple": 1,
        "betContent": bet_content,
        "language": "en",
    }
    
    # Add signature and timestamp
    payload["random"] = _make_random()
    payload["signature"] = _make_signature(payload)
    payload["timestamp"] = int(time.time())
    
    try:
        resp = requests.post(
            BET_URL,
            json=payload,
            headers=_api_headers(token),
            timeout=15
        )
        if resp.status_code == 200:
            data = resp.json()
            logging.info(f"place_bet response: {data}")
            return data
        logging.warning(
            f"place_bet HTTP {resp.status_code} | "
            f"headers: {dict(resp.headers)} | "
            f"body: {resp.text[:500]}"
        )
        return {"code": resp.status_code, "msg": f"HTTP {resp.status_code}", "msgCode": -1}
    except requests.exceptions.Timeout:
        logging.error("place_bet: request timed out")
        return {"code": -1, "msg": "Request timed out", "msgCode": -1}
    except requests.exceptions.ConnectionError as e:
        logging.error(f"place_bet: connection error — {e}")
        return {"code": -1, "msg": "Connection error", "msgCode": -1}
    except Exception as e:
        logging.error(f"place_bet: unexpected exception — {e}")
        return {"code": -1, "msg": f"Error: {e}", "msgCode": -1}

def get_result(token, period):
    params = _signed_payload({"issueNumber": period, "language": "en"})
    try:
        resp = requests.get(
            RESULT_URL,
            params=params,
            headers=_api_headers(token),
            timeout=10
        )
        if resp.status_code == 200:
            return resp.json()
        return None
    except Exception:
        return None

def fetch_history():
    try:
        resp = requests.get(
            f"{HISTORY_URL}?ts={int(time.time()*1000)}",
            timeout=10
        )
        if resp.status_code == 200:
            data = resp.json()
            if 'data' in data and 'list' in data['data']:
                return data['data']['list']
        return []
    except Exception:
        return []

def fetch_current_round():
    try:
        resp = requests.get(
            f"{CURRENT_URL}?ts={int(time.time()*1000)}",
            timeout=10
        )
        if resp.status_code == 200:
            return resp.json()
        return None
    except Exception:
        return None

# ============================================================
# AUTO-BET ENGINE
# ============================================================

# period → {bet_type, amount}  — in-memory pending bets
_pending_bets = {}
_pending_lock = threading.Lock()


def parse_prediction(text):
    """
    Parse a PREDICTION channel message.
    Expected format:
        🎯 Period: 011064
        🎨 Color: 🔴 RED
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
    Expected format:
        🎯 Period: 011064
        ✅ WIN!   or   ❌ LOSS!
    Returns (period_str, True=win/False=loss) or (None, None).
    """
    period_m = re.search(r'Period[:\s]+(\d+)', text)
    win_m    = re.search(r'(✅\s*WIN|❌\s*LOSS)', text)
    if period_m and win_m:
        won = 'WIN' in win_m.group(1).upper()
        return period_m.group(1).strip(), won
    return None, None


def _notify_admin(text):
    """Send a message to the admin chat (the user who pressed Start Bot)."""
    admin_chat_id = get_setting('admin_chat_id')
    if admin_chat_id and get_setting('notifications_on'):
        try:
            bot.send_message(int(admin_chat_id), text, parse_mode='Markdown')
        except Exception:
            pass


def do_auto_bet(period_hint, color):
    """
    Place a bet for the given color respecting martingale.
    Uses main token (dkwinapi.com) for balance/period checks.
    Uses lottery_token (ar-lottery01.com) for the actual bet.
    """
    # ── Tokens: auto-refresh if expired ────────────────────────────────────
    main_token, lottery_token = auto_refresh_token()
    if not main_token:
        _notify_admin("⚠️ Auto-bet skipped — not logged in.")
        return
    if not lottery_token:
        _notify_admin("⚠️ Auto-bet skipped — no lottery token. Please re-login.")
        return

    # ── Balance guard ──────────────────────────────────────────────────────
    base_amount   = get_setting('bet_amount')
    martingale_on = get_setting('martingale_on')
    step          = get_setting('martingale_step') or 1
    amount        = base_amount * (2 ** (step - 1)) if martingale_on else base_amount

    bal = get_balance(main_token)
    lottery_bal = bal.get('lottery', 0.0) if bal else 0.0
    if lottery_bal < amount:
        color_icon = "🔴" if color == "RED" else "🟢"
        _notify_admin(
            f"⚠️ *BET SKIPPED — Insufficient Lottery Balance*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🎨 Color: {color_icon} {color} | Need ৳{amount}\n"
            f"💳 Lottery wallet: ৳{lottery_bal:.2f}\n"
            f"👉 Top up your *Lottery wallet* on dkwin9.com to enable auto-betting."
        )
        return

    # ── Live period (uses main token on dkwinapi.com) ───────────────────────
    live_period, sec = get_current_period(main_token)
    if live_period and sec is not None and sec < 4:
        time.sleep(4 - sec)
        live_period, sec = get_current_period(main_token)
    period = live_period or period_hint

    # ── Bet uses lottery_token on ar-lottery01.com ──────────────────────────
    resp = place_bet(lottery_token, period, color, amount)

    # ── On 401: force re-login and retry once with fresh lottery token ──────
    if resp and resp.get('code') == 401:
        logging.warning("do_auto_bet: 401 on bet — forcing full re-login...")
        session = get_session()
        if session and session.get('username') and session.get('password'):
            new_main, new_lottery = login(session['username'], session['password'])
            if new_main and new_lottery:
                new_expiry = (datetime.now() + timedelta(hours=2)).isoformat()
                save_session(session['username'], new_main, new_expiry,
                             password=session['password'], lottery_token=new_lottery)
                lottery_token = new_lottery
                resp = place_bet(lottery_token, period, color, amount)
            else:
                _notify_admin("❌ Token refresh failed after 401 — please re-login manually.")
                return
        else:
            _notify_admin("❌ Got 401 — no credentials stored. Please re-login.")
            return

    # Retry once if round-start transition (msgCode 405)
    if resp and resp.get('msgCode') == 405:
        time.sleep(5)
        live_period2, _ = get_current_period(main_token)
        if live_period2:
            period = live_period2
        resp = place_bet(lottery_token, period, color, amount)

    color_icon = "🔴" if color == "RED" else "🟢"
    if resp and resp.get('code') == 0:
        with _pending_lock:
            _pending_bets[period] = {'bet_type': color, 'amount': amount}
        _notify_admin(
            f"🎲 *BET PLACED*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 Period: `{period[-6:]}`\n"
            f"🎨 Color: {color_icon} {color}\n"
            f"💰 Amount: ৳{amount}\n"
            f"📈 Martingale Step: {step}/7\n"
            f"💳 Lottery: ৳{lottery_bal:.2f}"
        )
    else:
        msg_code = (resp or {}).get('msgCode', -1)
        err      = (resp or {}).get('msg', 'No response from server')
        if msg_code == 405:
            hint = "\n_(Betting window closed — will retry next signal)_"
        elif msg_code == -1:
            hint = "\n_(Network/server error — check bot logs)_"
        else:
            hint = ""
        logging.error(f"BET FAILED period={period} color={color} amount={amount} resp={resp}")
        _notify_admin(
            f"❌ *BET FAILED*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 Period: `{period[-6:]}`\n"
            f"🎨 Color: {color_icon} {color} | ৳{amount}\n"
            f"Reason: {err}{hint}"
        )


def handle_auto_result(period, won):
    """
    Called when a RESULT message arrives for a period we bet on.
    Updates stats + martingale + notifies admin.
    """
    with _pending_lock:
        bet_info = _pending_bets.pop(period, None)

    if not bet_info:
        return

    amount   = bet_info['amount']
    bet_type = bet_info['bet_type']

    update_stats(won, amount)

    # Martingale step management
    if get_setting('martingale_on'):
        if won:
            update_setting('martingale_step', 1)
        else:
            step = get_setting('martingale_step') or 1
            update_setting('martingale_step', min(step + 1, 7))

    stats      = get_stats()
    wr         = stats['wins'] / stats['total'] * 100 if stats['total'] > 0 else 0
    next_step  = get_setting('martingale_step') or 1
    base       = get_setting('bet_amount')
    next_amt   = base * (2 ** (next_step - 1)) if get_setting('martingale_on') else base
    color_icon = "🔴" if bet_type == "RED" else "🟢"

    _notify_admin(
        f"{'✅' if won else '❌'} *AUTO-BET RESULT*\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 Period: `{period}`\n"
        f"🎨 Bet: {color_icon} {bet_type} | ৳{amount}\n"
        f"{'✅ WIN!' if won else '❌ LOSS!'}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 {stats['wins']}W / {stats['losses']}L | WR: {wr:.1f}%\n"
        f"💰 Today Profit: ৳{stats['today_profit']:,}\n"
        f"🎯 Next Bet: ৳{next_amt}"
    )


@bot.channel_post_handler(func=lambda msg: True)
def handle_channel_post(message):
    """Handle posts from the configured prediction channel."""
    if not get_setting('bot_running'):
        return

    # Only process from our configured channel
    if str(message.chat.id) != str(get_setting('channel_id')):
        return

    text = message.text or message.caption or ''

    if '🔮 PREDICTION' in text or 'PREDICTION' in text:
        period, color = parse_prediction(text)
        if period and color:
            threading.Thread(
                target=do_auto_bet, args=(period, color), daemon=True
            ).start()

    elif '📢 RESULT' in text or 'WIN' in text or 'LOSS' in text:
        period, won = parse_result(text)
        if period:
            threading.Thread(
                target=handle_auto_result, args=(period, won), daemon=True
            ).start()


# ============================================================
# KEYBOARDS
# ============================================================

def get_main_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("🔑 Login", callback_data="login"),
        InlineKeyboardButton("💰 Balance", callback_data="balance")
    )
    keyboard.add(
        InlineKeyboardButton("▶️ Start Bot", callback_data="start_bot"),
        InlineKeyboardButton("⏹️ Stop Bot", callback_data="stop_bot")
    )
    keyboard.add(
        InlineKeyboardButton("🎯 Bet Red", callback_data="bet_red"),
        InlineKeyboardButton("🎯 Bet Green", callback_data="bet_green")
    )
    keyboard.add(
        InlineKeyboardButton("📊 Stats", callback_data="stats"),
        InlineKeyboardButton("⚙️ Settings", callback_data="settings")
    )
    keyboard.add(
        InlineKeyboardButton("📈 Martingale", callback_data="martingale"),
        InlineKeyboardButton("📋 History", callback_data="history")
    )
    keyboard.add(
        InlineKeyboardButton("📡 Prediction Channel", callback_data="channel")
    )
    keyboard.add(
        InlineKeyboardButton("👑 Premium Management", callback_data="premium_menu")
    )
    return keyboard

def get_settings_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("💰 Change Amount", callback_data="change_amount"),
        InlineKeyboardButton("📈 Martingale", callback_data="martingale_settings")
    )
    keyboard.add(
        InlineKeyboardButton("📡 Change Channel", callback_data="change_channel"),
        InlineKeyboardButton("🔔 Toggle Notify", callback_data="toggle_notify")
    )
    keyboard.add(
        InlineKeyboardButton("🔙 Back", callback_data="back_main")
    )
    return keyboard

def get_martingale_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("▶️ Enable", callback_data="mg_enable"),
        InlineKeyboardButton("⏹️ Disable", callback_data="mg_disable")
    )
    keyboard.add(
        InlineKeyboardButton("🔄 Reset", callback_data="mg_reset"),
        InlineKeyboardButton("🔙 Back", callback_data="back_settings")
    )
    return keyboard

def get_amount_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=3)
    keyboard.add(
        InlineKeyboardButton("1",   callback_data="amt_1"),
        InlineKeyboardButton("5",   callback_data="amt_5"),
        InlineKeyboardButton("10",  callback_data="amt_10")
    )
    keyboard.add(
        InlineKeyboardButton("20",  callback_data="amt_20"),
        InlineKeyboardButton("50",  callback_data="amt_50"),
        InlineKeyboardButton("100", callback_data="amt_100")
    )
    keyboard.add(
        InlineKeyboardButton("✏️ Custom", callback_data="amt_custom"),
        InlineKeyboardButton("🔙 Back",   callback_data="back_settings")
    )
    return keyboard

def get_stats_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("📈 Today",    callback_data="stats_today"),
        InlineKeyboardButton("📊 Week",     callback_data="stats_week"),
        InlineKeyboardButton("📅 All Time", callback_data="stats_all")
    )
    keyboard.add(
        InlineKeyboardButton("🔙 Back", callback_data="back_main")
    )
    return keyboard

def get_history_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("📂 View All",  callback_data="history_all"),
        InlineKeyboardButton("📥 Export CSV", callback_data="export_csv")
    )
    keyboard.add(
        InlineKeyboardButton("🔙 Back", callback_data="back_main")
    )
    return keyboard

def get_channel_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("📝 Enter Channel", callback_data="enter_channel"),
        InlineKeyboardButton("🔙 Back",           callback_data="back_settings")
    )
    return keyboard

def get_premium_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("➕ Add User",    callback_data="premium_add"),
        InlineKeyboardButton("➖ Remove User", callback_data="premium_remove")
    )
    keyboard.add(
        InlineKeyboardButton("📋 List Users", callback_data="premium_list"),
        InlineKeyboardButton("🔙 Back",        callback_data="back_main")
    )
    return keyboard

# ============================================================
# BOT HANDLERS
# ============================================================

@bot.message_handler(commands=['testbet'])
def testbet_command(message):
    """Manually place a ৳1 test bet on GREEN to verify the API works."""
    user_id = message.from_user.id
    if not is_premium(user_id):
        bot.reply_to(message, "❌ Access Denied")
        return

    session = get_session()
    if not session or not session['token']:
        bot.reply_to(message, "⚠️ Not logged in. Use 🔑 Login first.")
        return

    main_token    = session['token']
    lottery_token = session.get('lottery_token')
    wait = bot.reply_to(message, "🔄 Running test bet (৳1 GREEN)...")

    # Check balance using main token
    bal = get_balance(main_token)
    bal_line = f"Lottery: ৳{bal['lottery']:.2f}" if bal else "balance fetch failed"

    # Get current period using main token
    period, sec = get_current_period(main_token)
    period_line = str(period) if period else "period fetch failed"

    # Place ৳1 bet using lottery token on ar-lottery01.com
    if not lottery_token:
        resp = {"code": -1, "msg": "No lottery token — re-login required"}
    else:
        resp = place_bet(lottery_token, period or "test", "GREEN", 1)

    result_text = (
        f"🧪 *TEST BET RESULT*\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💳 {bal_line}\n"
        f"🎯 Period: `{period_line}`\n"
        f"📤 Response code: `{resp.get('code')}`\n"
        f"📝 Message: `{resp.get('msg')}`\n"
        f"🔑 Lottery token: `{'✅ present' if lottery_token else '❌ missing'}`\n"
    )
    bot.edit_message_text(result_text, wait.chat.id, wait.message_id, parse_mode='Markdown')


@bot.message_handler(commands=['start'])
def start_command(message):
    user_id = message.from_user.id
    if not is_premium(user_id):
        bot.reply_to(
            message,
            "❌ ACCESS DENIED\n\nYou are not authorized to use this bot.\nContact Owner : @sheen_a1626"
        )
        return

    # Register this chat as the notification target
    update_setting('admin_chat_id', message.chat.id)

    session = get_session()
    stats   = get_stats()

    status_text = "🟢 ONLINE" if get_setting('bot_running') else "🔴 OFFLINE"
    balance     = stats['balance'] if stats else 0
    amount      = get_setting('bet_amount')
    channel     = get_setting('channel_id')
    martingale  = "ON" if get_setting('martingale_on') else "OFF"
    logged_in   = "✅ Logged in" if (session and session['token']) else "❌ Not logged in"
    step        = get_setting('martingale_step') or 1
    next_bet    = amount * (2 ** (step - 1)) if get_setting('martingale_on') else amount

    text = (
        f"🎯 *WINGO AUTO-BOT v2.0*\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Status: {status_text}\n"
        f"Session: {logged_in}\n"
        f"Balance: ৳{balance:,}\n"
        f"Bet: ৳{amount}  |  Next: ৳{next_bet}\n"
        f"Channel: `{channel}`\n"
        f"Strategy: 📈 Martingale ({martingale}) Step {step}/7\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Use the buttons below to control the bot."
    )

    bot.reply_to(message, text, parse_mode='Markdown', reply_markup=get_main_keyboard())


@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    user_id = call.from_user.id
    if not is_premium(user_id):
        bot.answer_callback_query(call.id, "Access Denied")
        return

    data = call.data

    # ---- MAIN MENU ------------------------------------------------

    if data == "login":
        msg = bot.send_message(
            call.message.chat.id,
            "🔑 *LOGIN*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "Send your credentials in this format:\n\n"
            "`username:password`\n\n"
            "Example: `8801xxxxxxxxx:abcd1234`",
            parse_mode='Markdown'
        )
        bot.register_next_step_handler(msg, process_login)
        bot.answer_callback_query(call.id)

    elif data == "balance":
        session = get_session()
        if not session or not session['token']:
            bot.answer_callback_query(call.id, "⚠️ Please login first")
            return
        bal = get_balance(session['token'])
        if bal:
            update_balance(bal['total'])
        text = (
            f"💰 *BALANCE*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🎰 Lottery Wallet: ৳{bal['lottery']:,.2f}\n"
            f"🎮 AR Game Wallet: ৳{bal['argame']:,.2f}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 Total: ৳{bal['total']:,.2f}"
        ) if bal else "❌ Failed to fetch balance."
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown',
            reply_markup=InlineKeyboardMarkup().add(
                InlineKeyboardButton("🔄 Refresh", callback_data="balance"),
                InlineKeyboardButton("🔙 Back",    callback_data="back_main")
            )
        )
        bot.answer_callback_query(call.id)

    elif data == "start_bot":
        session = get_session()
        if not session or not session['token']:
            bot.answer_callback_query(call.id, "⚠️ Please login first before starting")
            return
        update_setting('bot_running', 1)
        update_setting('admin_chat_id', call.message.chat.id)
        channel = get_setting('channel_id')
        amount  = get_setting('bet_amount')
        mg      = "ON" if get_setting('martingale_on') else "OFF"
        step    = get_setting('martingale_step') or 1
        next_b  = amount * (2 ** (step - 1)) if get_setting('martingale_on') else amount
        text = (
            f"▶️ *BOT STARTED*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"📡 Monitoring: `{channel}`\n"
            f"💰 Bet Amount: ৳{amount}\n"
            f"🎯 Next Bet: ৳{next_b}\n"
            f"📈 Martingale: {mg} (Step {step}/7)\n\n"
            f"Bot will place bets automatically when a prediction arrives.\n"
            f"You will receive a notification for every bet placed and result."
        )
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_main_keyboard()
        )
        bot.answer_callback_query(call.id, "✅ Bot started")

    elif data == "stop_bot":
        update_setting('bot_running', 0)
        stats = get_stats()
        wr    = stats['wins'] / stats['total'] * 100 if stats and stats['total'] > 0 else 0
        text = (
            f"⏹️ *BOT STOPPED*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"📊 Session Summary:\n"
            f"✅ Today Wins: {stats['today_wins'] if stats else 0}\n"
            f"❌ Today Losses: {stats['today_losses'] if stats else 0}\n"
            f"💰 Today Profit: ৳{stats['today_profit'] if stats else 0:,}\n"
            f"📈 Win Rate: {wr:.1f}%\n\n"
            f"Use Start Bot to resume."
        )
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_main_keyboard()
        )
        bot.answer_callback_query(call.id, "⏹️ Bot stopped")

    elif data == "bet_red":
        session = get_session()
        if not session or not session['token']:
            bot.answer_callback_query(call.id, "⚠️ Please login first")
            return
        amount = get_setting('bet_amount')
        current = fetch_current_round()
        if not current:
            bot.answer_callback_query(call.id, "Failed to fetch current round")
            return
        period = current.get('issueNumber') or current.get('data', {}).get('issueNumber')
        result = place_bet(session['token'], period, "RED", amount)
        if result and result.get('code') == 0:
            bot.answer_callback_query(call.id, f"✅ Bet ৳{amount} on RED placed!")
        else:
            bot.answer_callback_query(call.id, f"❌ Bet failed: {result.get('msg', 'Unknown error')}")

    elif data == "bet_green":
        session = get_session()
        if not session or not session['token']:
            bot.answer_callback_query(call.id, "⚠️ Please login first")
            return
        amount = get_setting('bet_amount')
        current = fetch_current_round()
        if not current:
            bot.answer_callback_query(call.id, "Failed to fetch current round")
            return
        period = current.get('issueNumber') or current.get('data', {}).get('issueNumber')
        result = place_bet(session['token'], period, "GREEN", amount)
        if result and result.get('code') == 0:
            bot.answer_callback_query(call.id, f"✅ Bet ৳{amount} on GREEN placed!")
        else:
            bot.answer_callback_query(call.id, f"❌ Bet failed: {result.get('msg', 'Unknown error')}")

    elif data == "stats":
        stats = get_stats()
        if not stats:
            bot.answer_callback_query(call.id, "No stats available")
            return
        wr   = stats['wins'] / stats['total'] * 100 if stats['total'] > 0 else 0
        text = (
            f"📊 *STATISTICS*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"📅 Total Bets: {stats['total']}\n"
            f"✅ Wins: {stats['wins']}\n"
            f"❌ Losses: {stats['losses']}\n"
            f"📈 Win Rate: {wr:.1f}%\n"
            f"💰 Profit: ৳{stats['profit']:,}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📊 TODAY\n"
            f"✅ Wins: {stats['today_wins']}\n"
            f"❌ Losses: {stats['today_losses']}\n"
            f"💰 Profit: ৳{stats['today_profit']:,}"
        )
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_stats_keyboard()
        )
        bot.answer_callback_query(call.id)

    elif data == "settings":
        _show_settings(call)

    elif data == "martingale":
        on       = "ON" if get_setting('martingale_on') else "OFF"
        step     = get_setting('martingale_step')
        next_bet = get_setting('bet_amount') * (2 ** (step - 1))
        text = (
            f"📈 *MARTINGALE*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Status: {on}\nStep: {step}/7\nNext Bet: ৳{next_bet}"
        )
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_martingale_keyboard()
        )
        bot.answer_callback_query(call.id)

    elif data == "history":
        history = get_bet_history(10)
        if not history:
            text = "📋 *HISTORY*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\nNo bets placed yet."
        else:
            text = "📋 *HISTORY (Last 10)*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            for h in history:
                period, bet_type, amount, result, win, balance, created = h
                win_text = "✅ WIN" if win else "❌ LOSS"
                text += f"📅 {period} | {bet_type} | ৳{amount} | {win_text}\n"
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_history_keyboard()
        )
        bot.answer_callback_query(call.id)

    elif data == "channel":
        channel = get_setting('channel_id')
        text = (
            f"📡 *PREDICTION CHANNEL*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Current Channel: {channel}\n\n"
            f"Enter the channel username or ID where predictions are posted."
        )
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_channel_keyboard()
        )
        bot.answer_callback_query(call.id)

    # ---- SETTINGS ------------------------------------------------

    elif data == "change_amount":
        amount = get_setting('bet_amount')
        text = (
            f"💰 *CHANGE BET AMOUNT*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Current: ৳{amount}\n\nSelect a new amount:"
        )
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_amount_keyboard()
        )
        bot.answer_callback_query(call.id)

    elif data == "martingale_settings":
        on       = "ON" if get_setting('martingale_on') else "OFF"
        step     = get_setting('martingale_step')
        next_bet = get_setting('bet_amount') * (2 ** (step - 1))
        text = (
            f"📈 *MARTINGALE SETTINGS*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Status: {on}\nStep: {step}/7\nNext Bet: ৳{next_bet}"
        )
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_martingale_keyboard()
        )
        bot.answer_callback_query(call.id)

    elif data == "change_channel":
        msg = bot.send_message(
            call.message.chat.id,
            "📡 *CHANGE CHANNEL*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "Enter the channel username or ID:\n\n"
            "Format: `@channelusername` or `-1001234567890`",
            parse_mode='Markdown'
        )
        bot.register_next_step_handler(msg, process_channel)
        bot.answer_callback_query(call.id)

    elif data == "toggle_notify":
        current = get_setting('notifications_on')
        new_val = 0 if current else 1
        update_setting('notifications_on', new_val)
        bot.answer_callback_query(call.id, f"Notifications {'ON' if new_val else 'OFF'}")
        _show_settings(call)

    # ---- MARTINGALE ------------------------------------------------

    elif data == "mg_enable":
        update_setting('martingale_on', 1)
        update_setting('martingale_step', 1)
        bot.answer_callback_query(call.id, "Martingale enabled")
        _show_settings(call)

    elif data == "mg_disable":
        update_setting('martingale_on', 0)
        bot.answer_callback_query(call.id, "Martingale disabled")
        _show_settings(call)

    elif data == "mg_reset":
        update_setting('martingale_step', 1)
        bot.answer_callback_query(call.id, "Martingale reset to step 1")
        _show_settings(call)

    # ---- AMOUNT ------------------------------------------------

    elif data.startswith("amt_") and data != "amt_custom":
        try:
            amount = int(data.split("_")[1])
            update_setting('bet_amount', amount)
            bot.answer_callback_query(call.id, f"Bet amount set to ৳{amount}")
            _show_settings(call)
        except ValueError:
            bot.answer_callback_query(call.id, "Invalid amount")

    elif data == "amt_custom":
        msg = bot.send_message(call.message.chat.id, "Enter custom bet amount (in BDT):")
        bot.register_next_step_handler(msg, process_custom_amount)
        bot.answer_callback_query(call.id)

    # ---- STATS ------------------------------------------------

    elif data.startswith("stats_"):
        stats = get_stats()
        if not stats:
            bot.answer_callback_query(call.id, "No data")
            return
        wr = stats['wins'] / stats['total'] * 100 if stats['total'] > 0 else 0

        if data == "stats_today":
            text = (
                f"📊 *TODAY'S STATS*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"✅ Wins: {stats['today_wins']}\n"
                f"❌ Losses: {stats['today_losses']}\n"
                f"💰 Profit: ৳{stats['today_profit']:,}"
            )
        elif data == "stats_week":
            week_ago = (datetime.now() - timedelta(days=7)).isoformat()
            con  = sqlite3.connect('wingo_bot.db')
            rows = con.execute(
                "SELECT COUNT(*), SUM(win), SUM(amount) FROM bets WHERE created_at > ?",
                (week_ago,)
            ).fetchone()
            con.close()
            total  = rows[0] or 0
            wins   = rows[1] or 0
            profit = rows[2] or 0
            wr2    = wins / total * 100 if total > 0 else 0
            text = (
                f"📊 *WEEKLY STATS*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"📅 Total: {total}\n"
                f"✅ Wins: {wins}\n"
                f"❌ Losses: {total - wins}\n"
                f"📈 Win Rate: {wr2:.1f}%\n"
                f"💰 Profit: ৳{profit:,}"
            )
        else:
            text = (
                f"📊 *ALL TIME STATS*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"📅 Total: {stats['total']}\n"
                f"✅ Wins: {stats['wins']}\n"
                f"❌ Losses: {stats['losses']}\n"
                f"📈 Win Rate: {wr:.1f}%\n"
                f"💰 Profit: ৳{stats['profit']:,}"
            )

        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_stats_keyboard()
        )
        bot.answer_callback_query(call.id)

    # ---- HISTORY ------------------------------------------------

    elif data == "history_all":
        history = get_bet_history(50)
        if not history:
            text = "📋 No bets placed yet."
        else:
            text = "📋 *HISTORY (Last 50)*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            for h in history[:50]:
                period, bet_type, amount, result, win, balance, created = h
                win_text = "✅" if win else "❌"
                text += f"{win_text} {period} | {bet_type} | ৳{amount}\n"
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_history_keyboard()
        )
        bot.answer_callback_query(call.id)

    elif data == "export_csv":
        history = get_bet_history(1000)
        if not history:
            bot.answer_callback_query(call.id, "No data to export")
            return
        filename = f"bets_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        with open(filename, 'w') as f:
            f.write("Period,Bet Type,Amount,Result,Win,Balance,Created\n")
            for h in history:
                f.write(f"{h[0]},{h[1]},{h[2]},{h[3]},{h[4]},{h[5]},{h[6]}\n")
        with open(filename, 'rb') as f:
            bot.send_document(call.message.chat.id, f, caption="📊 Bet History Export")
        os.remove(filename)
        bot.answer_callback_query(call.id)

    # ---- PREMIUM ------------------------------------------------

    elif data == "premium_menu":
        users = get_premium_users()
        text  = (
            f"👑 *PREMIUM MANAGEMENT*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Total Users: {len(users)}"
        )
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_premium_keyboard()
        )
        bot.answer_callback_query(call.id)

    elif data == "premium_add":
        msg = bot.send_message(
            call.message.chat.id,
            "Enter the user ID to add:\n\nExample: `8405636687`",
            parse_mode='Markdown'
        )
        bot.register_next_step_handler(msg, process_add_premium)
        bot.answer_callback_query(call.id)

    elif data == "premium_remove":
        msg = bot.send_message(
            call.message.chat.id,
            "Enter the user ID to remove:\n\nExample: `8405636687`",
            parse_mode='Markdown'
        )
        bot.register_next_step_handler(msg, process_remove_premium)
        bot.answer_callback_query(call.id)

    elif data == "premium_list":
        users = get_premium_users()
        if not users:
            text = "📋 No premium users."
        else:
            text = "📋 *PREMIUM USERS*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n" + "\n".join(users)
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            parse_mode='Markdown', reply_markup=get_premium_keyboard()
        )
        bot.answer_callback_query(call.id)

    # ---- BACK ------------------------------------------------

    elif data == "back_main":
        bot.answer_callback_query(call.id)
        _show_main(call.message)

    elif data == "back_settings":
        bot.answer_callback_query(call.id)
        _show_settings(call)

# ============================================================
# SHARED UI HELPERS
# ============================================================

def _show_main(message):
    session    = get_session()
    stats      = get_stats()
    status_text = "🟢 ONLINE" if get_setting('bot_running') else "🔴 OFFLINE"
    balance    = stats['balance'] if stats else 0
    amount     = get_setting('bet_amount')
    channel    = get_setting('channel_id')
    martingale = "ON" if get_setting('martingale_on') else "OFF"
    logged_in  = "✅ Logged in" if (session and session['token']) else "❌ Not logged in"

    text = (
        f"🎯 *WINGO AUTO-BOT v2.0*\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Status: {status_text}\n"
        f"Session: {logged_in}\n"
        f"Balance: ৳{balance:,}\n"
        f"Bet: ৳{amount}\n"
        f"Channel: {channel}\n"
        f"Strategy: 📈 Martingale ({martingale})\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Use the buttons below to control the bot."
    )
    bot.send_message(message.chat.id, text, parse_mode='Markdown', reply_markup=get_main_keyboard())


def _show_settings(call):
    amount     = get_setting('bet_amount')
    martingale = "ON" if get_setting('martingale_on') else "OFF"
    channel    = get_setting('channel_id')
    notify     = "ON" if get_setting('notifications_on') else "OFF"
    text = (
        f"⚙️ *SETTINGS*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"💰 Bet Amount: ৳{amount}\n"
        f"📈 Martingale: {martingale}\n"
        f"📡 Channel: {channel}\n"
        f"🔔 Notifications: {notify}"
    )
    bot.edit_message_text(
        text, call.message.chat.id, call.message.message_id,
        parse_mode='Markdown', reply_markup=get_settings_keyboard()
    )

# ============================================================
# STEP HANDLERS
# ============================================================

def process_login(message):
    try:
        creds = message.text.strip()
        if ':' not in creds:
            bot.reply_to(
                message,
                "❌ Invalid format. Use: `username:password`",
                parse_mode='Markdown'
            )
            return

        username, password = creds.split(':', 1)
        wait_msg = bot.reply_to(message, "🔄 Logging in, please wait...")

        main_token, lottery_token = login(username, password)
        if main_token:
            token_expiry = (datetime.now() + timedelta(hours=2)).isoformat()
            save_session(username, main_token, token_expiry, password=password, lottery_token=lottery_token)
            bal = get_balance(main_token)
            if bal:
                update_balance(bal['total'])
            bal_line = f"৳{bal['total']:,.2f} (Lottery: ৳{bal['lottery']:,.2f} | AR: ৳{bal['argame']:,.2f})" if bal else "N/A"
            lottery_ok = "✅" if lottery_token else "❌ missing"
            text = (
                f"✅ *LOGIN SUCCESSFUL*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"👤 User: `{username}`\n"
                f"💰 Balance: {bal_line}\n"
                f"🎰 Lottery Token: {lottery_ok}\n"
                f"⏳ Token valid until: {token_expiry[:19]}"
            )
            bot.edit_message_text(
                text, wait_msg.chat.id, wait_msg.message_id,
                parse_mode='Markdown',
                reply_markup=InlineKeyboardMarkup().add(
                    InlineKeyboardButton("🏠 Main Menu", callback_data="back_main")
                )
            )
        else:
            bot.edit_message_text(
                "❌ *LOGIN FAILED*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                "Invalid credentials or server error. Please try again.",
                wait_msg.chat.id, wait_msg.message_id,
                parse_mode='Markdown'
            )
    except Exception as e:
        bot.reply_to(message, f"❌ Error: {str(e)}")


def process_channel(message):
    channel = message.text.strip()
    if not channel.startswith('@') and not channel.startswith('-100'):
        bot.reply_to(
            message,
            "❌ Invalid channel format. Use: `@channelusername` or `-1001234567890`",
            parse_mode='Markdown'
        )
        return
    update_setting('channel_id', channel)
    bot.reply_to(
        message,
        f"✅ *CHANNEL UPDATED*\n━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\nNew Channel: {channel}",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup().add(
            InlineKeyboardButton("🔙 Back", callback_data="back_settings")
        )
    )


def process_custom_amount(message):
    try:
        amount = int(message.text.strip())
        if amount < 1:
            bot.reply_to(message, "❌ Amount must be at least 1 BDT")
            return
        update_setting('bet_amount', amount)
        bot.reply_to(
            message,
            f"✅ Bet amount set to ৳{amount}",
            reply_markup=InlineKeyboardMarkup().add(
                InlineKeyboardButton("🔙 Back", callback_data="back_settings")
            )
        )
    except Exception:
        bot.reply_to(message, "❌ Invalid amount. Please enter a number.")


def process_add_premium(message):
    try:
        user_id = int(message.text.strip())
        if add_premium(user_id):
            bot.reply_to(message, f"✅ User `{user_id}` added to premium list.", parse_mode='Markdown')
        else:
            bot.reply_to(message, f"⚠️ User `{user_id}` is already in premium list.", parse_mode='Markdown')
    except Exception:
        bot.reply_to(message, "❌ Invalid user ID. Please enter a valid number.")


def process_remove_premium(message):
    try:
        user_id = int(message.text.strip())
        if remove_premium(user_id):
            bot.reply_to(message, f"✅ User `{user_id}` removed from premium list.", parse_mode='Markdown')
        else:
            bot.reply_to(message, f"⚠️ User `{user_id}` not found in premium list.", parse_mode='Markdown')
    except Exception:
        bot.reply_to(message, "❌ Invalid user ID. Please enter a valid number.")

# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    init_db()
    print("🤖 WINGO Auto-Bot Started")
    print("📡 Monitoring...")
    bot.infinity_polling(timeout=10, long_polling_timeout=5)