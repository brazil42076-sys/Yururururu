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
# COLOR / CATEGORY MAPS  (matches attached ColorAI bot)
# ============================================================
COLOR_MAP = {
    0:"Red Purple", 1:"Green", 2:"Red",   3:"Green", 4:"Red",
    5:"Green Purple", 6:"Red", 7:"Green", 8:"Red",   9:"Green"
}
CATEGORY_MAP = {
    0:"red", 1:"green", 2:"red",  3:"green", 4:"red",
    5:"green", 6:"red", 7:"green", 8:"red",  9:"green"
}
PRED_EMOJI = {"red": "🔴", "green": "🟢"}

def get_category(n):
    return CATEGORY_MAP.get(int(n), "unknown")

# In-memory latest prediction (thread-safe)
_latest_prediction = {"period": None, "color": None, "confidence": 0,
                       "prob_red": 50, "prob_green": 50, "time": None}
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
            color_category TEXT,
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
# COLOR AI ENGINE  (ported from attached color_predictor bot)
# Multi-model ensemble: Markov chains (order 1-3), Frequency
# reversion, Streak/anti-streak, Alternation rhythm, Recency
# ============================================================

import math, random, json as _json
from collections import Counter, defaultdict

class ColorAI:
    CATS   = ["red", "green"]
    PRIORS = {"red": 0.50, "green": 0.50}

    def __init__(self, cats):
        self.cats = cats
        self.n    = len(cats)

    def markov_recent(self):
        """Markov chains restricted to the last 30 rounds — trend-focused."""
        s = defaultdict(float)
        recent = self.cats[-30:] if self.n > 30 else self.cats
        n = len(recent)
        if n >= 2:
            t = defaultdict(Counter)
            for i in range(n - 1):
                t[recent[i]][recent[i+1]] += 1
            last = recent[-1]
            if last in t:
                tot = sum(t[last].values())
                for c, v in t[last].items():
                    s[c] += (v / tot) * 50
        if n >= 3:
            t2 = defaultdict(Counter)
            for i in range(n - 2):
                t2[(recent[i], recent[i+1])][recent[i+2]] += 1
            k = (recent[-2], recent[-1])
            if k in t2:
                tot = sum(t2[k].values())
                for c, v in t2[k].items():
                    s[c] += (v / tot) * 35
        if n >= 4:
            t3 = defaultdict(Counter)
            for i in range(n - 3):
                t3[(recent[i], recent[i+1], recent[i+2])][recent[i+3]] += 1
            k = (recent[-3], recent[-2], recent[-1])
            if k in t3:
                tot = sum(t3[k].values())
                for c, v in t3[k].items():
                    s[c] += (v / tot) * 25
        return s

    def momentum(self):
        """Which color dominates the last 5 and 10 rounds (trend following)."""
        s = defaultdict(float)
        if self.n >= 5:
            w5   = self.cats[-5:]
            f5   = Counter(w5)
            dom5 = max(f5, key=f5.get)
            lead = f5[dom5] - (len(w5) - f5[dom5])
            if lead >= 2:
                s[dom5] += lead * 8
        if self.n >= 10:
            w10   = self.cats[-10:]
            f10   = Counter(w10)
            dom10 = max(f10, key=f10.get)
            lead  = f10[dom10] - (len(w10) - f10[dom10])
            if lead >= 3:
                s[dom10] += lead * 4
        return s

    def streak(self):
        s = defaultdict(float)
        if self.n < 2:
            return s
        last = self.cats[-1]
        streak_len = 0
        for c in reversed(self.cats):
            if c == last:
                streak_len += 1
            else:
                break
        if streak_len >= 4:
            for cat in self.CATS:
                if cat != last:
                    s[cat] += min(streak_len * 5, 25)
        elif streak_len >= 2:
            s[last] += streak_len * 6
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
                    s[cat] += 18
        elif alt_rate < 0.30:
            s[last] += 12
        return s

    def reversion(self):
        s = defaultdict(float)
        window = min(self.n, 30)
        freq = Counter(self.cats[-window:])
        for cat, prior in self.PRIORS.items():
            deficit = window * prior - freq.get(cat, 0)
            if deficit > 0:
                s[cat] += deficit * 2.0
        return s

    @staticmethod
    def softmax_sample(scores, cats, temperature=0.85):
        raw     = [scores.get(c, 0.0) for c in cats]
        mn      = min(raw)
        shifted = [r - mn for r in raw]
        exp_s   = [math.exp(v / temperature) for v in shifted]
        total   = sum(exp_s)
        probs   = [e / total for e in exp_s]
        chosen  = random.choices(cats, weights=probs, k=1)[0]
        return chosen, {c: round(probs[i], 4) for i, c in enumerate(cats)}

    def predict(self):
        if self.n < 5:
            cat = random.choices(self.CATS, weights=[0.50, 0.50])[0]
            return {"color_category": cat, "confidence": 50,
                    "probs": self.PRIORS.copy(), "signals": {}}
        m1 = self.markov_recent()
        m2 = self.momentum()
        m3 = self.streak()
        m4 = self.alternation()
        m5 = self.reversion()
        combined = defaultdict(float)
        for model_dict, weight in [(m1, 45), (m2, 25), (m3, 15), (m4, 10), (m5, 5)]:
            vals = [model_dict.get(c, 0.0) for c in self.CATS]
            mn, mx = min(vals), max(vals)
            span = mx - mn if mx != mn else 1
            for cat in self.CATS:
                combined[cat] += ((model_dict.get(cat, 0.0) - mn) / span) * weight
        for cat in self.CATS:
            combined[cat] = combined[cat] * 0.90 + self.PRIORS[cat] * 10
        chosen, probs = self.softmax_sample(combined, self.CATS, temperature=0.85)
        confidence = max(52, min(90, int(probs[chosen] * 100)))
        return {
            "color_category": chosen,
            "confidence": confidence,
            "probs": probs,
            "signals": {
                "markov_top":   max(m1, key=m1.get) if m1 else None,
                "momentum_top": max(m2, key=m2.get) if m2 else None,
                "streak_top":   max(m3, key=m3.get) if m3 else None,
                "alt_top":      max(m4, key=m4.get) if m4 else None,
            }
        }


def _ai_predict_from_history(rounds):
    """Run ColorAI on a list of history items from the public API."""
    numbers = []
    for item in rounds:
        try:
            numbers.append(int(item.get("number", 0)))
        except Exception:
            pass
    if not numbers:
        return None
    cats = [get_category(n) for n in numbers]
    return ColorAI(cats).predict()


# ---- Prediction DB helpers ----

def _pred_db_save(issue, color_cat, confidence, breakdown):
    try:
        con = get_db()
        con.execute(
            "INSERT OR REPLACE INTO predictions (issue,color_category,confidence,breakdown,created_at) VALUES (?,?,?,?,?)",
            (issue, color_cat, confidence, _json.dumps(breakdown), datetime.now().isoformat())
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
            return {"issue": row[0], "color_category": row[1], "confidence": row[2],
                    "breakdown": _json.loads(row[3]) if row[3] else {}}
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
    actual_cat = get_category(actual_num)
    win = 1 if pred["color_category"] == actual_cat else 0
    try:
        con = get_db()
        con.execute(
            "INSERT OR REPLACE INTO ai_results (issue,actual_number,actual_category,predicted_category,win,created_at) VALUES (?,?,?,?,?,?)",
            (issue, actual_num, actual_cat, pred["color_category"], win, datetime.now().isoformat())
        )
        con.commit()
        con.close()
    except Exception as e:
        logging.error(f"_pred_db_save_result: {e}")
    return win, actual_cat

def get_prediction_stats():
    """Return prediction accuracy stats from DB."""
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
    """
    Runs every 8 s — mirrors auto_loop() from the attached ColorAI bot.
    1. Check if the last round's result is known → record win/loss.
    2. Generate a fresh prediction for the current live round.
    """
    global _last_checked_issue
    logging.info("[AI] Color prediction loop started")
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
                        logging.info(f"[AI-RESULT] {done_issue}: actual={actual_cat} pred={pred['color_category']} → {outcome} | WR={stats['win_rate']}%")
                    _last_checked_issue = done_issue

                # --- generate prediction for current live round ---
                if live_issue and not _pred_db_get(live_issue):
                    result = _ai_predict_from_history(rounds)
                    if result:
                        _pred_db_save(
                            live_issue,
                            result["color_category"],
                            result["confidence"],
                            {"probs": result["probs"], "signals": result["signals"]}
                        )
                        with _prediction_lock:
                            _latest_prediction["period"]     = live_issue
                            _latest_prediction["color"]      = result["color_category"].upper()
                            _latest_prediction["confidence"] = result["confidence"]
                            _latest_prediction["prob_red"]   = int(result["probs"].get("red",   0.5) * 100)
                            _latest_prediction["prob_green"] = int(result["probs"].get("green", 0.5) * 100)
                            _latest_prediction["time"]       = datetime.now().isoformat()
                        logging.info(f"[AI-PRED] {live_issue}: {result['color_category']} ({result['confidence']}%)")
                elif live_issue:
                    # refresh in-memory from DB if we missed startup
                    saved = _pred_db_get(live_issue)
                    if saved:
                        probs = saved["breakdown"].get("probs", {})
                        with _prediction_lock:
                            if _latest_prediction["period"] != live_issue:
                                _latest_prediction["period"]     = live_issue
                                _latest_prediction["color"]      = saved["color_category"].upper()
                                _latest_prediction["confidence"] = saved["confidence"]
                                _latest_prediction["prob_red"]   = int(probs.get("red",   0.5) * 100)
                                _latest_prediction["prob_green"] = int(probs.get("green", 0.5) * 100)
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

def _autobet_loop():
    logging.info("Auto-bet loop started (browser mode)")
    session = bb.get_session()
    last_period     = None
    martingale_step = 1
    base_amount     = None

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

            # Use current round's issueNumber — that is what the browser bets on.
            # nxt.issueNumber is the *future* round, which won't be in history for 2+ minutes.
            period = (rnd_data.get('current') or {}).get('issueNumber') or \
                     (rnd_data.get('next')    or {}).get('issueNumber')

            # wait for a new period — retry up to 30 times (≈60 s) if stuck on last
            if not period or period == last_period:
                time.sleep(2)
                continue

            # check server time — don't bet in last 15 seconds of period
            srv_time = rnd_data.get('serverTime', '')
            try:
                # serverTime may be "HH:MM:SS", "YYYY-MM-DD HH:MM:SS", or epoch ms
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

            # predict — use latest ColorAI signal
            with _prediction_lock:
                color = _latest_prediction.get("color") or "GREEN"

            # martingale
            if settings.get('martingale_on') and martingale_step > 1:
                amount = base_amount * (2 ** (martingale_step - 1))
            else:
                amount = base_amount

            # ── PLACE BET VIA BROWSER ──────────────────────────────────────
            logging.info(f"Auto-bet: placing bet — period={period} color={color} amount={amount}")
            ok, msg = session.place_bet(color, amount)

            if ok:
                last_period = period
                logging.info(f"Bet placed OK: {msg}")

                # wait for round to finish
                time.sleep(62)

                # check result from public history API using number→category (reliable)
                hist = fetch_recent_history(10)
                won = False
                result_color = 'unknown'
                for h in hist:
                    if str(h.get('issueNumber')) == str(period):
                        try:
                            actual_cat = get_category(int(h.get('number', -1)))
                        except Exception:
                            actual_cat = 'unknown'
                        result_color = actual_cat
                        won = (actual_cat == color.lower())
                        break

                win_int = 1 if won else 0
                balance = session.get_balance() or 0.0
                _save_bet_db(period, color, amount, result_color, win_int, balance)
                logging.info(f"Result: period={period} bet={color.lower()} actual={result_color} won={won} balance={balance}")

                # Martingale: win → reset to base; lose → double (if enabled)
                if won:
                    martingale_step = 1
                else:
                    if settings.get('martingale_on'):
                        martingale_step += 1
                    else:
                        martingale_step = 1

                # 5-second pause after result, then re-navigate for next round
                logging.info("Auto-bet: waiting 5s after result before next bet...")
                time.sleep(5)
                try:
                    session.navigate_to_game()
                    time.sleep(2)
                except Exception as nav_err:
                    logging.warning(f"Re-navigate after result: {nav_err}")
            else:
                logging.warning(f"Bet failed: {msg}")
                # try re-navigating to game page and continue loop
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
