#!/usr/bin/env python3
"""
WINGO AUTO-BET WEBSITE
Flask web dashboard — uses headless Chromium (Playwright) to log into
dkwin9.com, confirm the disclaimer, and place Big/Small bets directly
on the game page.
"""

import re
import time
import json
import math
import random
import logging
import threading
import sqlite3
import os
import requests
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from flask import Flask, render_template, request, jsonify

import browser_bot as bb

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

app = Flask(__name__)
app.secret_key = os.urandom(24)

HISTORY_URL = 'https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json'
CURRENT_URL = 'https://draw.ar-lottery01.com/WinGo/WinGo_1M.json'

# ============================================================
# BIG / SMALL MAPS
# ============================================================

def get_size(n):
    return "Big" if int(n) >= 5 else "Small"

def get_size_emoji(n):
    return "🟢" if int(n) >= 5 else "🔴"

# In-memory latest prediction (thread-safe)
_latest_prediction = {"period": None, "size": None, "confidence": 0,
                       "prob_big": 50, "prob_small": 50, "time": None}
_prediction_lock   = threading.Lock()
_last_checked_issue = None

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
    cur.execute("DROP TABLE IF EXISTS predictions")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS predictions (
            issue TEXT PRIMARY KEY,
            size_category TEXT,
            confidence INTEGER,
            breakdown TEXT,
            created_at TEXT
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_results (
            issue TEXT PRIMARY KEY,
            actual_number INTEGER,
            actual_category TEXT,
            predicted_category TEXT,
            win INTEGER,
            created_at TEXT
        )""")
    for col, default in [('max_loss', 0), ('max_win', 0)]:
        try:
            cur.execute(f"ALTER TABLE settings ADD COLUMN {col} REAL DEFAULT {default}")
        except Exception:
            pass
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
# BIG/SMALL AI ENGINE
# Multi-model ensemble: Markov chains (order 1-3), Frequency
# reversion, Streak/anti-streak, Alternation rhythm, Recency
# ============================================================

class SizeAI:
    CATS   = ["Small", "Big"]
    PRIORS = {"Small": 0.50, "Big": 0.50}

    def __init__(self, cats):
        self.cats = cats
        self.n    = len(cats)

    def markov(self):
        s = defaultdict(float)
        if self.n >= 2:
            t = defaultdict(Counter)
            for i in range(self.n - 1):
                t[self.cats[i]][self.cats[i+1]] += 1
            last = self.cats[-1]
            if last in t:
                tot = sum(t[last].values())
                for c, v in t[last].items():
                    s[c] += (v / tot) * 45
        if self.n >= 3:
            t2 = defaultdict(Counter)
            for i in range(self.n - 2):
                t2[(self.cats[i], self.cats[i+1])][self.cats[i+2]] += 1
            k = (self.cats[-2], self.cats[-1])
            if k in t2:
                tot = sum(t2[k].values())
                for c, v in t2[k].items():
                    s[c] += (v / tot) * 30
        if self.n >= 4:
            t3 = defaultdict(Counter)
            for i in range(self.n - 3):
                t3[(self.cats[i], self.cats[i+1], self.cats[i+2])][self.cats[i+3]] += 1
            k = (self.cats[-3], self.cats[-2], self.cats[-1])
            if k in t3:
                tot = sum(t3[k].values())
                for c, v in t3[k].items():
                    s[c] += (v / tot) * 20
        return s

    def reversion(self):
        s = defaultdict(float)
        window = min(self.n, 60)
        freq = Counter(self.cats[-window:])
        for cat, prior in self.PRIORS.items():
            deficit = window * prior - freq.get(cat, 0)
            if deficit > 0:
                s[cat] += deficit * 2.5
        return s

    def streak(self):
        s = defaultdict(float)
        if self.n < 3:
            return s
        last = self.cats[-1]
        streak_len = 0
        for c in reversed(self.cats):
            if c == last:
                streak_len += 1
            else:
                break
        if streak_len >= 3:
            for cat in self.CATS:
                if cat != last:
                    s[cat] += min(streak_len * 4, 20)
        elif streak_len == 2:
            s[last] += 5
        return s

    def alternation(self):
        s = defaultdict(float)
        if self.n < 6:
            return s
        recent = self.cats[-8:]
        alt_rate = sum(1 for i in range(1, len(recent)) if recent[i] != recent[i-1]) / (len(recent) - 1)
        last = self.cats[-1]
        if alt_rate > 0.70:
            for cat in self.CATS:
                if cat != last:
                    s[cat] += 15
        elif alt_rate < 0.35:
            s[last] += 10
        return s

    def recency(self):
        s = defaultdict(float)
        for i, cat in enumerate(self.cats):
            s[cat] += (i + 1) / self.n
        for cat in self.CATS:
            s[cat] = -s[cat] * 3
        return s

    @staticmethod
    def softmax_sample(scores, cats, temperature=1.15):
        raw     = [scores.get(c, 0.0) for c in cats]
        mn      = min(raw)
        shifted = [r - mn for r in raw]
        exp_s   = [math.exp(v / temperature) for v in shifted]
        total   = sum(exp_s)
        probs   = [e / total for e in exp_s]
        # Always pick the highest-probability outcome — no randomness
        chosen  = cats[probs.index(max(probs))]
        return chosen, {c: round(probs[i], 4) for i, c in enumerate(cats)}

    def predict(self):
        if self.n < 5:
            cat = random.choices(self.CATS, weights=[0.50, 0.50])[0]
            return {"size_category": cat, "confidence": 50,
                    "probs": self.PRIORS.copy(), "signals": {}}

        m1 = self.markov()
        m2 = self.reversion()
        m3 = self.streak()
        m4 = self.alternation()
        m5 = self.recency()

        combined = defaultdict(float)
        for model_dict, weight in [(m1,40),(m2,20),(m3,20),(m4,15),(m5,5)]:
            vals = [model_dict.get(c, 0.0) for c in self.CATS]
            mn, mx = min(vals), max(vals)
            span = mx - mn if mx != mn else 1
            for cat in self.CATS:
                combined[cat] += ((model_dict.get(cat, 0.0) - mn) / span) * weight

        for cat in self.CATS:
            combined[cat] = combined[cat] * 0.85 + self.PRIORS[cat] * 15

        chosen, probs = self.softmax_sample(combined, self.CATS, temperature=1.15)
        confidence = max(52, min(90, int(probs[chosen] * 100)))

        return {
            "size_category": chosen,
            "confidence": confidence,
            "probs": probs,
            "signals": {
                "markov_top":  max(m1, key=m1.get) if m1 else None,
                "streak_top":  max(m3, key=m3.get) if m3 else None,
                "revert_top":  max(m2, key=m2.get) if m2 else None,
                "alt_top":     max(m4, key=m4.get) if m4 else None,
            }
        }


def _ai_predict_from_history(rounds):
    numbers = []
    for item in rounds:
        try:
            numbers.append(int(item.get("number", 0)))
        except Exception:
            pass
    if not numbers:
        return None
    # rounds come newest-first from the API; reverse so cats are chronological
    # (oldest → newest), which is what SizeAI expects for correct Markov/streak/recency
    cats = [get_size(n) for n in reversed(numbers)]
    return SizeAI(cats).predict()


# ---- Prediction DB helpers ----

def _pred_db_save(issue, size_cat, confidence, breakdown):
    try:
        con = get_db()
        con.execute(
            "INSERT OR REPLACE INTO predictions (issue,size_category,confidence,breakdown,created_at) VALUES (?,?,?,?,?)",
            (issue, size_cat, confidence, json.dumps(breakdown), datetime.now().isoformat())
        )
        con.commit()
        con.close()
    except Exception as e:
        logging.error(f"_pred_db_save: {e}")

def _pred_db_get(issue):
    try:
        con = get_db()
        row = con.execute("SELECT * FROM predictions WHERE issue=?", (issue,)).fetchone()
        con.close()
        if row:
            return {"issue": row[0], "size_category": row[1], "confidence": row[2],
                    "breakdown": json.loads(row[3]) if row[3] else {}}
    except Exception:
        pass
    return None

def _pred_db_delete(issue):
    try:
        con = get_db()
        con.execute("DELETE FROM predictions WHERE issue=?", (issue,))
        con.commit()
        con.close()
    except Exception as e:
        logging.error(f"_pred_db_delete: {e}")

def _pred_db_save_result(issue, actual_num, pred):
    actual_cat = get_size(actual_num)
    win = 1 if pred["size_category"] == actual_cat else 0
    try:
        con = get_db()
        con.execute(
            "INSERT OR REPLACE INTO ai_results (issue,actual_number,actual_category,predicted_category,win,created_at) VALUES (?,?,?,?,?,?)",
            (issue, actual_num, actual_cat, pred["size_category"], win, datetime.now().isoformat())
        )
        con.commit()
        con.close()
    except Exception as e:
        logging.error(f"_pred_db_save_result: {e}")
    return win, actual_cat

def get_prediction_stats():
    try:
        con = get_db()
        row = con.execute("SELECT COUNT(*),SUM(win) FROM ai_results").fetchone()
        total = row[0] or 0
        wins  = int(row[1] or 0)
        losses = total - wins
        win_rate = round(wins / total * 100, 1) if total > 0 else 0.0
        recent = con.execute(
            "SELECT issue,actual_number,actual_category,predicted_category,win "
            "FROM ai_results ORDER BY issue DESC LIMIT 20"
        ).fetchall()
        con.close()
        return {
            "total":    total,
            "resolved": total,
            "wins":     wins,
            "losses":   losses,
            "pending":  0,
            "win_rate": win_rate,
            "recent":   [dict(r) for r in recent],
        }
    except Exception as e:
        logging.error(f"get_prediction_stats: {e}")
        return {"total":0,"resolved":0,"wins":0,"losses":0,"pending":0,"win_rate":0.0,"recent":[]}


# ---- Background prediction loop ----

def _prediction_thread_loop():
    global _last_checked_issue
    logging.info("[AI] Big/Small prediction loop started")
    while True:
        try:
            current = fetch_current_round()
            rounds  = fetch_recent_history(100)

            if current and rounds:
                live_issue  = (current.get("current") or current.get("next") or {}).get("issueNumber")
                latest_done = rounds[0]
                done_issue  = latest_done.get("issueNumber", "")

                # --- record result of just-finished round ---
                if done_issue and done_issue != _last_checked_issue:
                    pred = _pred_db_get(done_issue)
                    if pred:
                        actual_num = int(latest_done.get("number", 0))
                        win, actual_cat = _pred_db_save_result(done_issue, actual_num, pred)
                        _pred_db_delete(done_issue)
                        stats = get_prediction_stats()
                        outcome = "WIN" if win else "LOSS"
                        logging.info(f"[AI-RESULT] {done_issue}: actual={actual_cat} pred={pred['size_category']} → {outcome} | WR={stats['win_rate']}%")
                    _last_checked_issue = done_issue

                # --- generate prediction for current live round ---
                if live_issue and not _pred_db_get(live_issue):
                    result = _ai_predict_from_history(rounds)
                    if result:
                        _pred_db_save(
                            live_issue,
                            result["size_category"],
                            result["confidence"],
                            {"probs": result["probs"], "signals": result["signals"]}
                        )
                        with _prediction_lock:
                            _latest_prediction["period"]     = live_issue
                            _latest_prediction["size"]       = result["size_category"]
                            _latest_prediction["confidence"] = result["confidence"]
                            _latest_prediction["prob_big"]   = int(result["probs"].get("Big",   0.5) * 100)
                            _latest_prediction["prob_small"] = int(result["probs"].get("Small", 0.5) * 100)
                            _latest_prediction["time"]       = datetime.now().isoformat()
                        logging.info(f"[AI-PRED] {live_issue}: {result['size_category']} ({result['confidence']}%)")
                elif live_issue:
                    saved = _pred_db_get(live_issue)
                    if saved:
                        probs = saved["breakdown"].get("probs", {})
                        with _prediction_lock:
                            if _latest_prediction["period"] != live_issue:
                                _latest_prediction["period"]     = live_issue
                                _latest_prediction["size"]       = saved["size_category"]
                                _latest_prediction["confidence"] = saved["confidence"]
                                _latest_prediction["prob_big"]   = int(probs.get("Big",   0.5) * 100)
                                _latest_prediction["prob_small"] = int(probs.get("Small", 0.5) * 100)
                                _latest_prediction["time"]       = datetime.now().isoformat()

        except Exception as e:
            logging.error(f"[AI-LOOP] {e}")
        time.sleep(8)

# ============================================================
# AUTO-BET ENGINE
# ============================================================

_autobet_thread = None
_autobet_stop   = threading.Event()
_autobet_lock   = threading.Lock()

_AUTOBET_RELOGIN_RETRIES = 3   # attempts before giving up

def _autobet_relogin(session):
    """
    Fetch saved credentials from DB and re-login, then navigate back to game.
    Called when the browser session expires while auto-bet is running.
    Returns True if re-login succeeded, False otherwise.
    """
    con = get_db()
    row = con.execute("SELECT username, password FROM sessions WHERE id=1").fetchone()
    con.close()

    if not row or not row['username'] or not row['password']:
        logging.error("Auto-bet re-login: no saved credentials found — stopping bot")
        return False

    username = row['username']
    password = row['password']
    logging.warning(f"Auto-bet re-login: attempting to log back in as {username}")

    for attempt in range(1, _AUTOBET_RELOGIN_RETRIES + 1):
        try:
            ok, err = session.login(username, password)
            if ok:
                logging.info(f"Auto-bet re-login: succeeded on attempt {attempt}")
                try:
                    session.navigate_to_game()
                    time.sleep(2)
                except Exception as nav_err:
                    logging.warning(f"Auto-bet re-login: game nav after re-login: {nav_err}")
                return True
            logging.error(f"Auto-bet re-login: attempt {attempt} failed — {err}")
        except Exception as e:
            logging.error(f"Auto-bet re-login: attempt {attempt} exception — {e}")
        time.sleep(10)

    logging.error("Auto-bet re-login: all attempts exhausted — stopping bot")
    return False


def _autobet_loop():
    logging.info("Auto-bet loop started (browser mode)")
    session = bb.get_session()
    last_period     = None
    martingale_step = 1
    base_amount     = None

    session.navigate_to_game()
    time.sleep(2)

    while not _autobet_stop.is_set():
        try:
            settings = _get_settings()
            if not settings.get('bot_running'):
                break

            if not session.is_logged_in:
                logging.warning("Auto-bet: session expired — attempting auto re-login")
                if not _autobet_relogin(session):
                    break
                continue   # restart loop iteration with fresh session

            if base_amount is None:
                base_amount = float(settings.get('bet_amount', 10))

            rnd_data = fetch_current_round()
            if not rnd_data:
                time.sleep(3)
                continue

            period = (rnd_data.get('current') or {}).get('issueNumber') or \
                     (rnd_data.get('next')    or {}).get('issueNumber')

            if not period or period == last_period:
                time.sleep(2)
                continue

            srv_time = rnd_data.get('serverTime', '')
            try:
                if isinstance(srv_time, (int, float)):
                    sec = int(srv_time / 1000) % 60
                elif ':' in str(srv_time):
                    sec = int(str(srv_time).split(':')[-1].split('.')[0])
                else:
                    sec = 0
            except Exception:
                sec = 0
            if sec >= 45:
                time.sleep(3)
                continue

            # predict — wait until the prediction is for THIS period (max 16s)
            size = None
            for _ in range(8):
                with _prediction_lock:
                    if _latest_prediction.get("period") == period:
                        size = _latest_prediction.get("size")
                        break
                time.sleep(2)
            if not size:
                # prediction never arrived for this period — generate inline
                rounds_now = fetch_recent_history(100)
                if rounds_now:
                    inline = _ai_predict_from_history(rounds_now)
                    size = inline["size_category"] if inline else "Big"
                else:
                    size = "Big"
            logging.info(f"Auto-bet: prediction for {period} → {size}")

            # martingale
            if settings.get('martingale_on') and martingale_step > 1:
                amount = base_amount * (2 ** (martingale_step - 1))
            else:
                amount = base_amount

            logging.info(f"Auto-bet: placing bet — period={period} size={size} amount={amount}")
            ok, msg = session.place_bet(size.upper(), amount)

            # If bet failed due to session expiry, re-login and retry once
            if not ok and msg and "not logged in" in str(msg).lower():
                logging.warning("Auto-bet: bet rejected — session expired, re-logging in")
                if _autobet_relogin(session):
                    logging.info("Auto-bet: re-login OK, retrying bet for same period")
                    ok, msg = session.place_bet(size.upper(), amount)
                else:
                    break

            if ok:
                last_period = period
                logging.info(f"Bet placed OK: {msg}")

                time.sleep(62)

                hist = fetch_recent_history(10)
                won = False
                result_size = 'unknown'
                for h in hist:
                    if str(h.get('issueNumber')) == str(period):
                        try:
                            actual_cat = get_size(int(h.get('number', -1)))
                        except Exception:
                            actual_cat = 'unknown'
                        result_size = actual_cat
                        won = (actual_cat.upper() == size.upper())
                        break

                win_int = 1 if won else 0
                balance = session.get_balance() or 0.0
                _save_bet_db(period, size, amount, result_size, win_int, balance)
                logging.info(f"Result: period={period} bet={size} actual={result_size} won={won} balance={balance}")

                if won:
                    martingale_step = 1
                else:
                    if settings.get('martingale_on'):
                        martingale_step += 1
                    else:
                        martingale_step = 1

                logging.info("Auto-bet: waiting 5s after result before next bet...")
                time.sleep(5)
                try:
                    session.navigate_to_game()
                    time.sleep(2)
                except Exception as nav_err:
                    logging.warning(f"Re-navigate after result: {nav_err}")
            else:
                logging.warning(f"Bet failed: {msg}")
                try:
                    session.navigate_to_game()
                except Exception:
                    pass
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

    con = get_db()
    con.execute("UPDATE sessions SET username=?,password=? WHERE id=1", (username, password))
    con.commit()
    con.close()

    session = bb.get_session()
    ok, err = session.login(username, password)
    if not ok:
        return jsonify({"ok": False, "error": err or "Login failed"})

    session.navigate_to_game()
    return jsonify({"ok": True, "username": username})

@app.route('/api/logout', methods=['POST'])
def api_logout():
    _autobet_stop.set()
    con = get_db()
    con.execute("UPDATE settings SET bot_running=0 WHERE id=1")
    con.commit()
    con.close()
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
        current_round  = rnd_data.get('current', {})
        current_period = current_round.get('issueNumber')
        end_time_ms    = current_round.get('endTime', 0)
        try:
            if end_time_ms:
                remaining = int(end_time_ms / 1000) - int(time.time())
                countdown = max(0, min(60, remaining))
            else:
                countdown = 60
        except Exception:
            countdown = 60

    for h in history[:10]:
        number = h.get('number', '')
        try:
            size_cat = get_size(int(number))
        except Exception:
            size_cat = 'Small'
        last_results.append({
            "period": h.get('issueNumber', ''),
            "number": number,
            "size":   size_cat,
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
    size   = data.get('size', 'BIG').upper()
    amount = float(data.get('amount', 10))

    session = bb.get_session()
    if not session.is_logged_in:
        return jsonify({"ok": False, "error": "Not logged in"})

    rnd_data = fetch_current_round()
    period   = None
    if rnd_data:
        period = (rnd_data.get('next', {}).get('issueNumber')
                  or rnd_data.get('current', {}).get('issueNumber'))

    ok, msg = session.place_bet(size, amount)
    if ok:
        return jsonify({"ok": True, "period": period, "size": size, "amount": amount})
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

@app.route('/api/browser/auto_relogin', methods=['POST'])
def api_auto_relogin():
    """
    Manually trigger auto-relogin check.
    Checks whether the current browser session is still alive and,
    if it has expired, automatically logs back in using stored credentials.
    """
    session = bb.get_session()
    ok, err = session.auto_relogin()
    if ok:
        return jsonify({"ok": True, "message": "Session active or re-login successful"})
    return jsonify({"ok": False, "error": err or "Re-login failed"})

@app.route('/api/browser/screenshot')
def api_screenshot():
    import base64
    session = bb.get_session()
    if not session.is_logged_in or not session._page:
        return jsonify({"ok": False, "error": "No active browser session"})
    try:
        png = session.screenshot_png()
        if not png:
            return jsonify({"ok": False, "error": "Screenshot failed"})
        b64 = base64.b64encode(png).decode()
        return jsonify({"ok": True, "image": f"data:image/png;base64,{b64}"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

# ============================================================
# STARTUP — runs whether launched via `python app.py` or gunicorn
# ============================================================

def _startup():
    init_db()
    threading.Thread(target=_prediction_thread_loop, daemon=True).start()

_startup()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
