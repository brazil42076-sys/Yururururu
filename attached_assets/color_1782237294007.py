#!/usr/bin/env python3
"""
WINGO COLOR PREDICTOR BOT — Standalone Single-File Version
Hosts on any platform: VPS, Railway, Render, Heroku, etc.

Install deps:  pip install requests pyTelegramBotAPI
Run:           python wingo_bot.py
"""

import requests
import time
import random
import threading
import math
import sqlite3
import os
import json
from collections import Counter, defaultdict
from datetime import datetime
import telebot

# ============================================================
# CONFIG — set these or use environment variables
# ============================================================

BOT_TOKEN  = os.environ.get("BOT_TOKEN",  "tg_token")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "ch_id")

HISTORY_URL = "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json"
CURRENT_URL = "https://draw.ar-lottery01.com/WinGo/WinGo_1M.json"
DB_FILE     = "wingo_bot.db"

bot = telebot.TeleBot(BOT_TOKEN, threaded=False)

# ============================================================
# COLOR MAPPINGS
# Red Purple (0) → Red | Green Purple (5) → Green
# Only two prediction categories: Red / Green
# ============================================================

COLOR_MAP = {
    0: "Red Purple", 1: "Green", 2: "Red",   3: "Green", 4: "Red",
    5: "Green Purple", 6: "Red", 7: "Green", 8: "Red",   9: "Green"
}
CATEGORY_MAP = {
    0: "red",   1: "green", 2: "red",   3: "green", 4: "red",
    5: "green", 6: "red",   7: "green", 8: "red",   9: "green"
}
EMOJI = {"red": "🔴", "green": "🟢"}

def get_color_name(n):
    return COLOR_MAP.get(int(n), "Unknown")

def get_category(n):
    return CATEGORY_MAP.get(int(n), "unknown")

# ============================================================
# DATABASE
# ============================================================

def init_db():
    con = sqlite3.connect(DB_FILE)
    cur = con.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS predictions (
            issue TEXT PRIMARY KEY,
            color_category TEXT,
            confidence INTEGER,
            breakdown TEXT,
            created_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS results (
            issue TEXT PRIMARY KEY,
            actual_number INTEGER,
            actual_category TEXT,
            predicted_category TEXT,
            win INTEGER,
            created_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS stats (
            id INTEGER PRIMARY KEY CHECK (id=1),
            wins INTEGER DEFAULT 0,
            losses INTEGER DEFAULT 0,
            total INTEGER DEFAULT 0
        )
    """)
    cur.execute("INSERT OR IGNORE INTO stats VALUES (1,0,0,0)")
    con.commit()
    con.close()

def db_save_prediction(issue, color_cat, confidence, breakdown):
    con = sqlite3.connect(DB_FILE)
    con.execute("""
        INSERT OR REPLACE INTO predictions (issue,color_category,confidence,breakdown,created_at)
        VALUES (?,?,?,?,?)
    """, (issue, color_cat, confidence, json.dumps(breakdown), datetime.utcnow().isoformat()))
    con.commit()
    con.close()

def db_get_prediction(issue):
    con = sqlite3.connect(DB_FILE)
    row = con.execute("SELECT * FROM predictions WHERE issue=?", (issue,)).fetchone()
    con.close()
    if row:
        return {"issue": row[0], "color_category": row[1], "confidence": row[2],
                "breakdown": json.loads(row[3]) if row[3] else {}}
    return None

def db_delete_prediction(issue):
    con = sqlite3.connect(DB_FILE)
    con.execute("DELETE FROM predictions WHERE issue=?", (issue,))
    con.commit()
    con.close()

def db_save_result(issue, actual_num, pred):
    actual_cat = get_category(actual_num)
    win = 1 if pred["color_category"] == actual_cat else 0
    con = sqlite3.connect(DB_FILE)
    con.execute("""
        INSERT OR REPLACE INTO results (issue,actual_number,actual_category,predicted_category,win,created_at)
        VALUES (?,?,?,?,?,?)
    """, (issue, actual_num, actual_cat, pred["color_category"], win, datetime.utcnow().isoformat()))
    if win:
        con.execute("UPDATE stats SET wins=wins+1, total=total+1 WHERE id=1")
    else:
        con.execute("UPDATE stats SET losses=losses+1, total=total+1 WHERE id=1")
    con.commit()
    con.close()
    return win, actual_cat

def db_get_stats():
    con = sqlite3.connect(DB_FILE)
    row = con.execute("SELECT wins,losses,total FROM stats WHERE id=1").fetchone()
    con.close()
    if row:
        return {"wins": row[0], "losses": row[1], "total": row[2]}
    return {"wins": 0, "losses": 0, "total": 0}

def db_get_recent_results(limit=10):
    con = sqlite3.connect(DB_FILE)
    rows = con.execute("""
        SELECT issue,actual_number,actual_category,predicted_category,win
        FROM results ORDER BY issue DESC LIMIT ?
    """, (limit,)).fetchall()
    con.close()
    return [{"issue": r[0], "actual_number": r[1], "actual_category": r[2],
             "predicted_category": r[3], "win": r[4]} for r in rows]

def db_get_latest_prediction():
    con = sqlite3.connect(DB_FILE)
    row = con.execute(
        "SELECT issue,color_category,confidence,breakdown FROM predictions ORDER BY issue DESC LIMIT 1"
    ).fetchone()
    con.close()
    if row:
        return {"issue": row[0], "color_category": row[1], "confidence": row[2],
                "breakdown": json.loads(row[3]) if row[3] else {}}
    return None

# ============================================================
# COLOR AI ENGINE
# ============================================================

class ColorAI:
    """
    Multi-model ensemble — predicts Red or Green only.
    Models: Markov chains (order 1-3), Frequency reversion,
            Streak/anti-streak, Alternation rhythm, Recency weighting
    """

    CATS   = ["red", "green"]
    PRIORS = {"red": 0.50, "green": 0.50}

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
        chosen  = random.choices(cats, weights=probs, k=1)[0]
        return chosen, {c: round(probs[i], 4) for i, c in enumerate(cats)}

    def predict(self):
        if self.n < 5:
            cat = random.choices(self.CATS, weights=[0.50, 0.50])[0]
            return {"color_category": cat, "confidence": 50,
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
            "color_category": chosen,
            "confidence": confidence,
            "probs": probs,
            "signals": {
                "markov_top":  max(m1, key=m1.get) if m1 else None,
                "streak_top":  max(m3, key=m3.get) if m3 else None,
                "revert_top":  max(m2, key=m2.get) if m2 else None,
                "alt_top":     max(m4, key=m4.get) if m4 else None,
            }
        }


def predict_color(history_numbers):
    cats = [get_category(n) for n in history_numbers]
    return ColorAI(cats).predict()

# ============================================================
# DATA FETCHING
# ============================================================

def fetch_history():
    try:
        r = requests.get(f"{HISTORY_URL}?ts={int(time.time()*1000)}", timeout=10)
        if r.status_code == 200:
            d = r.json()
            if "data" in d and "list" in d["data"]:
                return d["data"]["list"]
    except Exception as e:
        print(f"[HISTORY ERROR] {e}")
    return []

def fetch_current_round():
    try:
        r = requests.get(f"{CURRENT_URL}?ts={int(time.time()*1000)}", timeout=10)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print(f"[CURRENT ERROR] {e}")
    return None

# ============================================================
# TELEGRAM HELPERS
# ============================================================

def tg_send(text):
    try:
        bot.send_message(CHANNEL_ID, text, parse_mode="Markdown")
    except Exception as e:
        print(f"[TG SEND ERROR] {e}")

def tg_reply(message, text):
    try:
        bot.reply_to(message, text, parse_mode="Markdown")
    except Exception as e:
        print(f"[TG REPLY ERROR] {e}")

# ============================================================
# AUTO PREDICTION LOOP
# ============================================================

_last_checked_issue = None

def auto_loop():
    global _last_checked_issue
    print("[AI] Auto prediction loop started")
    while True:
        try:
            current = fetch_current_round()
            rounds  = fetch_history()

            if current and rounds:
                live_issue = current.get("current", {}).get("issueNumber", "N/A")

                # --- Record result of the just-finished round ---
                latest_done = rounds[0]
                done_issue  = latest_done.get("issueNumber", "")
                if done_issue and done_issue != _last_checked_issue:
                    pred = db_get_prediction(done_issue)
                    if pred:
                        actual_num = int(latest_done.get("number", 0))
                        win, actual_cat = db_save_result(done_issue, actual_num, pred)
                        db_delete_prediction(done_issue)
                        stats = db_get_stats()
                        wr    = stats["wins"] / stats["total"] * 100 if stats["total"] else 0
                        pred_cat = pred["color_category"]
                        a_em = EMOJI.get(actual_cat, "❓")
                        p_em = EMOJI.get(pred_cat,   "❓")
                        outcome = "✅ *WIN!*" if win else "❌ *LOSS*"
                        print(f"[RESULT] {done_issue}: actual={actual_cat} pred={pred_cat} → {'WIN' if win else 'LOSS'} | WR={wr:.1f}%")
                        tg_send(
                            f"📢 *RESULT*\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"🎯 Period: `{done_issue[-6:]}`\n"
                            f"🎨 Actual:    {a_em} *{actual_cat.upper()}*\n"
                            f"🤖 Predicted: {p_em} *{pred_cat.upper()}*\n"
                            f"{outcome}\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"✅ Wins: `{stats['wins']}` | ❌ Losses: `{stats['losses']}` | 📊 WR: `{wr:.1f}%`"
                        )
                    _last_checked_issue = done_issue

                # --- Generate prediction for current live round ---
                if not db_get_prediction(live_issue):
                    numbers = []
                    for item in rounds:
                        try:
                            numbers.append(int(item.get("number", 0)))
                        except:
                            pass
                    if numbers:
                        result = predict_color(numbers)
                        db_save_prediction(
                            live_issue,
                            result["color_category"],
                            result["confidence"],
                            {"probs": result["probs"], "signals": result["signals"]}
                        )
                        cat       = result["color_category"]
                        em        = EMOJI.get(cat, "❓")
                        red_pct   = int(result["probs"].get("red",   0) * 100)
                        green_pct = int(result["probs"].get("green", 0) * 100)
                        print(f"[PREDICT] {live_issue}: {cat} ({result['confidence']}%)")
                        tg_send(
                            f"🔮 *PREDICTION*\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"🎯 Period: `{live_issue[-6:]}`\n"
                            f"🎨 Color: {em} *{cat.upper()}*\n"
                            f"📊 Confidence: `{result['confidence']}%`\n"
                            f"🔴 Red: `{red_pct}%` | 🟢 Green: `{green_pct}%`\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"⏳ Waiting for result..."
                        )

            time.sleep(8)
        except Exception as e:
            print(f"[LOOP ERROR] {e}")
            time.sleep(20)

# ============================================================
# BOT COMMANDS
# ============================================================

@bot.message_handler(commands=["start", "help"])
def cmd_help(message):
    tg_reply(message,
        "🎨 *WINGO COLOR PREDICTOR*\n\n"
        "*Commands:*\n"
        "/predict — Get the latest AI color prediction\n"
        "/stats   — Win/loss statistics\n"
        "/history — Last 10 results\n"
        "/help    — This message\n\n"
        "📡 *Auto-posting predictions & results to the channel every round.*\n\n"
        "🔴 Red Purple → counted as *Red*\n"
        "🟢 Green Purple → counted as *Green*\n\n"
        "_⚠️ For entertainment only. Not financial advice._"
    )

@bot.message_handler(commands=["predict"])
def cmd_predict(message):
    rounds = fetch_history()
    if not rounds:
        tg_reply(message, "❌ Could not fetch live data. Try again.")
        return
    numbers = []
    for item in rounds:
        try:
            numbers.append(int(item.get("number", 0)))
        except:
            pass
    if not numbers:
        tg_reply(message, "❌ No number data available.")
        return

    current = fetch_current_round()
    live_issue = current.get("current", {}).get("issueNumber", "N/A") if current else "N/A"

    # Check if we already have a saved prediction
    saved = db_get_latest_prediction()
    if saved and saved["issue"] == live_issue:
        result = saved
        probs  = result["breakdown"].get("probs", {})
    else:
        result = predict_color(numbers)
        probs  = result["probs"]

    cat       = result["color_category"]
    em        = EMOJI.get(cat, "❓")
    red_pct   = int(probs.get("red",   0) * 100)
    green_pct = int(probs.get("green", 0) * 100)
    conf      = result["confidence"]

    tg_reply(message,
        f"🔮 *LIVE PREDICTION*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 Period: `{live_issue[-6:]}`\n"
        f"🎨 Color: {em} *{cat.upper()}*\n"
        f"📊 Confidence: `{conf}%`\n"
        f"🔴 Red: `{red_pct}%` | 🟢 Green: `{green_pct}%`\n"
        f"━━━━━━━━━━━━━━━━━━━━"
    )

@bot.message_handler(commands=["stats"])
def cmd_stats(message):
    s  = db_get_stats()
    wr = s["wins"] / s["total"] * 100 if s["total"] else 0
    tg_reply(message,
        f"📊 *STATISTICS*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Wins:     `{s['wins']}`\n"
        f"❌ Losses:   `{s['losses']}`\n"
        f"📈 Win Rate: `{wr:.1f}%`\n"
        f"🔢 Total:    `{s['total']}`\n"
        f"━━━━━━━━━━━━━━━━━━━━"
    )

@bot.message_handler(commands=["history"])
def cmd_history(message):
    results = db_get_recent_results(10)
    if not results:
        tg_reply(message, "📋 No history yet. Wait for a few rounds.")
        return
    lines = []
    for r in results:
        a_em = EMOJI.get(r["actual_category"],    "❓")
        p_em = EMOJI.get(r["predicted_category"], "❓")
        icon = "✅" if r["win"] else "❌"
        lines.append(
            f"{icon} `{r['issue'][-6:]}` | "
            f"Actual: {a_em} | Pred: {p_em}"
        )
    tg_reply(message, "📋 *LAST 10 RESULTS*\n━━━━━━━━━━━━━━━━━━━━\n" + "\n".join(lines))

# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    init_db()
    print("=" * 50)
    print("🎨 WinGo Color Predictor Bot")
    print(f"📡 Channel: {CHANNEL_ID}")
    print("🔴 Red Purple → Red  |  🟢 Green Purple → Green")
    print("=" * 50)

    # Start auto-prediction loop in background
    loop_thread = threading.Thread(target=auto_loop, daemon=True)
    loop_thread.start()

    # Start Telegram polling (blocking)
    print("[BOT] Starting Telegram polling...")
    bot.infinity_polling(timeout=20, long_polling_timeout=10)
