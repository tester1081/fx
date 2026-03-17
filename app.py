"""
Multi-Pair Forex Signal Bot — Render.com Free Deployment
=========================================================
HOW THIS WORKS ON RENDER (FREE TIER):
  Render's free Web Service expects an HTTP server on port 10000.
  This file runs Flask on that port so Render thinks it's a normal
  web app and keeps it alive. The actual signal bot runs in a
  background thread alongside Flask.

  ⚠️  FREE TIER LIMITATION: Render spins down free services after
  15 minutes of no HTTP traffic. To prevent this, use a free
  uptime monitor like UptimeRobot (https://uptimerobot.com) to
  ping your Render URL every 5 minutes — completely free.

FULL DEPLOY STEPS (one time):
  1. Create a free GitHub account if you don't have one
  2. Create a new repo called "signal-bot" and upload these 3 files:
       main.py  |  requirements.txt  |  render.yaml
  3. Go to https://render.com → New → Web Service
  4. Connect your GitHub repo
  5. Render auto-detects render.yaml and sets everything up
  6. Click Deploy — bot starts, messages you on Telegram
  7. Copy your Render URL (e.g. https://signal-bot-xxxx.onrender.com)
  8. Add it to UptimeRobot to ping every 5 min so it never sleeps

TELEGRAM COMMANDS (type these in your Telegram chat with the bot):
  /status  — uptime, last scan, signals sent, running/paused
  /prices  — live price for all 10 pairs right now
  /pause   — silence signals (bot keeps running)
  /resume  — turn signals back on
  /help    — list all commands
"""

import os
import sys
import time
import random
import threading
import requests
import numpy as np
import pandas as pd
import yfinance as yf
from flask import Flask, jsonify
from datetime import datetime, timezone

sys.stdout.reconfigure(line_buffering=True)

# ============================================================
# SETTINGS — edit these before deploying
# ============================================================
TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN",   "8336577956:AAHtWI2tsC1o0Ghyd0KdgUyJzp66dNF_tpo")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "7537945961")
ACCOUNT_BALANCE  = float(os.environ.get("ACCOUNT_BALANCE", "10000"))
RISK_PERCENT     = float(os.environ.get("RISK_PERCENT",     "1.0"))
MIN_CONFIDENCE   = int(os.environ.get("MIN_CONFIDENCE",     "70"))
CHECK_INTERVAL   = int(os.environ.get("CHECK_INTERVAL",     "180"))   # seconds
MIN_RR_RATIO     = float(os.environ.get("MIN_RR_RATIO",     "1.5"))
COOLDOWN_MINUTES = int(os.environ.get("COOLDOWN_MINUTES",   "60"))
HEARTBEAT_HOURS  = int(os.environ.get("HEARTBEAT_HOURS",    "6"))
PORT             = int(os.environ.get("PORT",               "10000"))  # Render sets this
# ============================================================

# ============================================================
# PAIRS
# ============================================================
PAIRS = {
    "USD/JPY":  {"ticker": "USDJPY=X",  "pip_size": 0.01,   "pip_value": 0.09,  "digits": 3},
    "EUR/USD":  {"ticker": "EURUSD=X",  "pip_size": 0.0001, "pip_value": 0.10,  "digits": 5},
    "GBP/USD":  {"ticker": "GBPUSD=X",  "pip_size": 0.0001, "pip_value": 0.10,  "digits": 5},
    "AUD/USD":  {"ticker": "AUDUSD=X",  "pip_size": 0.0001, "pip_value": 0.10,  "digits": 5},
    "USD/CAD":  {"ticker": "USDCAD=X",  "pip_size": 0.0001, "pip_value": 0.075, "digits": 5},
    "USD/CHF":  {"ticker": "USDCHF=X",  "pip_size": 0.0001, "pip_value": 0.10,  "digits": 5},
    "EUR/JPY":  {"ticker": "EURJPY=X",  "pip_size": 0.01,   "pip_value": 0.09,  "digits": 3},
    "GBP/JPY":  {"ticker": "GBPJPY=X",  "pip_size": 0.01,   "pip_value": 0.09,  "digits": 3},
    "XAU/USD":  {"ticker": "GC=F",      "pip_size": 0.10,   "pip_value": 0.10,  "digits": 2},
    "NAS/USD":  {"ticker": "NQ=F",      "pip_size": 1.0,    "pip_value": 0.10,  "digits": 1},
}

# ============================================================
# SHARED STATE
# ============================================================
bot_state = {
    "paused":        False,
    "start_time":    time.time(),
    "last_scan_str": "Not yet",
    "scan_count":    0,
    "signals_sent":  0,
    "last_offset":   0,
}
last_signals   = {}
last_heartbeat = time.time()

# ============================================================
# FLASK APP — keeps Render alive + shows a status page
# ============================================================
app = Flask(__name__)

@app.route("/")
def home():
    """Status page — UptimeRobot pings this to keep the service awake"""
    uptime = int(time.time() - bot_state["start_time"])
    h, r   = divmod(uptime, 3600)
    m, s   = divmod(r, 60)
    return jsonify({
        "status":       "paused" if bot_state["paused"] else "running",
        "uptime":       f"{h}h {m}m {s}s",
        "last_scan":    bot_state["last_scan_str"],
        "scans":        bot_state["scan_count"],
        "signals_sent": bot_state["signals_sent"],
        "pairs":        list(PAIRS.keys()),
        "min_conf":     MIN_CONFIDENCE,
        "interval_sec": CHECK_INTERVAL,
    })

@app.route("/health")
def health():
    """Simple health check endpoint"""
    return "OK", 200

# ============================================================
# TELEGRAM — SEND
# ============================================================
def send_telegram(message, parse_mode="Markdown"):
    url  = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    data = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": parse_mode}
    try:
        r = requests.post(url, data=data, timeout=10)
        return r.status_code == 200
    except Exception as e:
        print(f"[SEND ERROR] {e}", flush=True)
        return False

# ============================================================
# TELEGRAM — RECEIVE (long-poll for commands)
# ============================================================
def get_updates():
    url    = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
    params = {"offset": bot_state["last_offset"], "timeout": 10,
              "allowed_updates": ["message"]}
    try:
        r = requests.get(url, params=params, timeout=15)
        if r.status_code == 200:
            return r.json().get("result", [])
    except Exception:
        pass
    return []

# ============================================================
# COMMAND HANDLERS
# ============================================================
def handle_status():
    u = int(time.time() - bot_state["start_time"])
    h, r = divmod(u, 3600); m, s = divmod(r, 60)
    icon = "⏸ PAUSED" if bot_state["paused"] else "✅ RUNNING"
    send_telegram(
        f"🤖 *Signal Bot Status*\n"
        f"─────────────────────\n"
        f"State:        {icon}\n"
        f"Uptime:       {h}h {m}m {s}s\n"
        f"Time (UTC):   {datetime.now(timezone.utc).strftime('%H:%M:%S')}\n"
        f"Last scan:    {bot_state['last_scan_str']}\n"
        f"Scans done:   {bot_state['scan_count']}\n"
        f"Signals sent: {bot_state['signals_sent']}\n"
        f"Pairs:        {len(PAIRS)}\n"
        f"Interval:     {CHECK_INTERVAL}s\n"
        f"Min conf:     {MIN_CONFIDENCE}%\n"
        f"Min R:R:      {MIN_RR_RATIO}×\n"
        f"Hosted on:    Render.com 🟢"
    )

def handle_prices():
    send_telegram("⏳ Fetching live prices...")
    lines = ["💹 *Live Prices*\n─────────────────────"]
    for name, cfg in PAIRS.items():
        try:
            df = yf.download(cfg["ticker"], period="1d", interval="1m",
                             progress=False, auto_adjust=True)
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df.columns = [str(c).lower() for c in df.columns]
            price = float(df["close"].iloc[-1]) if not df.empty else None
            lines.append(f"`{name:<10}` {price:.{cfg['digits']}f}" if price else f"{name}: N/A")
        except Exception:
            lines.append(f"{name}: error")
        time.sleep(0.5)
    send_telegram("\n".join(lines))

def handle_pause():
    bot_state["paused"] = True
    send_telegram("⏸ *Paused.* No signals will be sent.\nType /resume to restart.")

def handle_resume():
    bot_state["paused"] = False
    send_telegram("▶️ *Resumed.* Scanning for signals again.")

def handle_help():
    send_telegram(
        "🤖 *Commands*\n"
        "─────────────────────\n"
        "/status  — uptime, scan count, signals sent\n"
        "/prices  — live price for all 10 pairs\n"
        "/pause   — silence signals (bot keeps running)\n"
        "/resume  — turn signals back on\n"
        "/help    — this message\n\n"
        f"_Heartbeat every {HEARTBEAT_HOURS}h ✓_\n"
        f"_Hosted free on Render.com_"
    )

# ============================================================
# COMMAND LISTENER THREAD
# ============================================================
def command_listener():
    print("[CMD] Listener started", flush=True)
    while True:
        try:
            for update in get_updates():
                bot_state["last_offset"] = update["update_id"] + 1
                msg  = update.get("message", {})
                text = msg.get("text", "").strip().lower().split()[0]
                cid  = str(msg.get("chat", {}).get("id", ""))
                if cid != TELEGRAM_CHAT_ID:
                    continue
                print(f"[CMD] {text}", flush=True)
                if   text == "/status":  handle_status()
                elif text == "/prices":  handle_prices()
                elif text == "/pause":   handle_pause()
                elif text == "/resume":  handle_resume()
                elif text == "/help":    handle_help()
                elif text.startswith("/"): send_telegram(
                    f"❓ Unknown: `{text}`  — try /help")
        except Exception as e:
            print(f"[CMD ERR] {e}", flush=True)
        time.sleep(12)

# ============================================================
# TECHNICAL ANALYSIS
# ============================================================
def get_price_data(ticker, period="10d", interval="1h", retries=3):
    for attempt in range(retries):
        try:
            data = yf.download(ticker, period=period, interval=interval,
                               progress=False, auto_adjust=True)
            if isinstance(data, tuple):
                data = data[0] if data else pd.DataFrame()
            if not isinstance(data, pd.DataFrame) or data.empty:
                time.sleep(5*(attempt+1)); continue
            if isinstance(data.columns, pd.MultiIndex):
                data.columns = data.columns.get_level_values(0)
            data.columns = [str(c).lower() for c in data.columns]
            return data.reset_index()
        except Exception as e:
            print(f"  [FETCH ERR] {ticker} attempt {attempt+1}: {e}", flush=True)
            time.sleep(10*(attempt+1))
    return None

def get_atr(df, period=14):
    h,l,c = df["high"].values, df["low"].values, df["close"].values
    tr    = np.maximum(h[1:]-l[1:], np.maximum(np.abs(h[1:]-c[:-1]), np.abs(l[1:]-c[:-1])))
    atr   = np.convolve(tr, np.ones(period)/period, mode="valid")
    return float(atr[-1]) if len(atr) > 0 else 0.001

def find_swings(df, lb=5):
    hl, ll = [], []
    H, L   = df["high"].values, df["low"].values
    for i in range(lb, len(df)-lb):
        if all(H[i]>H[i-j] and H[i]>H[i+j] for j in range(1,lb+1)): hl.append(H[i])
        if all(L[i]<L[i-j] and L[i]<L[i+j] for j in range(1,lb+1)): ll.append(L[i])
    return hl, ll

def cluster_zones(levels, atr, mult=0.8):
    if not levels: return []
    thr, zones, cluster = atr*mult, [], [sorted(levels)[0]]
    for lv in sorted(levels)[1:]:
        if lv - max(cluster) < thr: cluster.append(lv)
        else:
            zones.append({"price": sum(cluster)/len(cluster),
                          "strength": len(cluster)})
            cluster = [lv]
    zones.append({"price": sum(cluster)/len(cluster), "strength": len(cluster)})
    return zones

def detect_pattern(df):
    if len(df) < 3: return None, None
    o,h,l,c   = float(df["open"].iloc[-2]),float(df["high"].iloc[-2]),\
                 float(df["low"].iloc[-2]),float(df["close"].iloc[-2])
    o1,_,_,c1 = float(df["open"].iloc[-3]),float(df["high"].iloc[-3]),\
                  float(df["low"].iloc[-3]),float(df["close"].iloc[-3])
    body=abs(c-o); rng=h-l; uw=h-max(o,c); lw=min(o,c)-l
    if rng==0:                                   return None,   None
    if body<rng*0.1:                             return "Doji", None
    if lw>body*2 and uw<body*0.5:               return "Hammer",            True
    if uw>body*2 and lw<body*0.5:               return "Shooting Star",     False
    if c>o and c1<o1 and o<c1 and c>o1:         return "Bullish Engulfing", True
    if c<o and c1>o1 and o>c1 and c<o1:         return "Bearish Engulfing", False
    return None, None

def get_mtf_bias(ticker):
    score, details = 0, {}
    for iv, per in [("1h","5d"),("4h","60d"),("1d","60d")]:
        try:
            df = yf.download(ticker, period=per, interval=iv, progress=False, auto_adjust=True)
            if len(df) < 22: continue
            close = df["Close"].values
            e9  = pd.Series(close).ewm(span=9,  adjust=False).mean().values
            e21 = pd.Series(close).ewm(span=21, adjust=False).mean().values
            if   e9[-1]>e21[-1] and close[-1]>e9[-1]:  score+=1; details[iv]="BUY"
            elif e9[-1]<e21[-1] and close[-1]<e9[-1]:  score-=1; details[iv]="SELL"
            else:                                                  details[iv]="NEUT"
        except Exception: details[iv]="N/A"
    return score, details

def calc_confidence(zone, price, atr, pat, pat_bull, mtf, is_sup):
    score, reasons = 0, []
    sp = min(zone["strength"]*10, 30); score+=sp
    reasons.append(f"Zone strength {zone['strength']}× (+{sp})")
    if is_sup and mtf>0:
        m=min(mtf*10,30); score+=m; reasons.append(f"MTF bullish (+{m})")
    elif not is_sup and mtf<0:
        m=min(abs(mtf)*10,30); score+=m; reasons.append(f"MTF bearish (+{m})")
    else: reasons.append("MTF mixed (+0)")
    if pat:
        if pat_bull is None:      score+=10; reasons.append(f"Pattern: {pat} (+10)")
        elif pat_bull==is_sup:    score+=25; reasons.append(f"Confirms: {pat} (+25)")
        else:                     score-=10; reasons.append(f"Contradicts: {pat} (-10)")
    prox = max(0, 15-int((abs(price-zone["price"])/atr)*15))
    score+=prox; reasons.append(f"Proximity (+{prox})")
    return max(0, min(100, score)), reasons

def calc_trade(price, atr, is_sup, cfg):
    d=cfg["digits"]; ps=cfg["pip_size"]; pv=cfg["pip_value"]
    sl_buf=atr*1.5
    if is_sup:
        sl=round(price-sl_buf,d); tp1=round(price+atr*2,d); tp2=round(price+atr*3.5,d); dir="BUY"
    else:
        sl=round(price+sl_buf,d); tp1=round(price-atr*2,d); tp2=round(price-atr*3.5,d); dir="SELL"
    sld=abs(price-sl); tp1d=abs(price-tp1); tp2d=abs(price-tp2)
    sl_pips=round(sld/ps,1)
    rr1=round(tp1d/sld,2) if sld>0 else 0
    rr2=round(tp2d/sld,2) if sld>0 else 0
    risk=round(ACCOUNT_BALANCE*(RISK_PERCENT/100),2)
    lot=max(0.01,min(round(risk/(sl_pips*pv*100),2) if sl_pips>0 else 0.01, 10.0))
    return {"dir":dir,"entry":round(price,d),"sl":sl,"tp1":tp1,"tp2":tp2,
            "rr1":rr1,"rr2":rr2,"sl_pips":sl_pips,"tp1_pips":round(abs(price-tp1)/ps,1),
            "risk":risk,"prof1":round(risk*rr1,2),"prof2":round(risk*rr2,2),"lot":lot}

def format_signal(pair, zone, trade, conf, reasons, pat, mtf_d, is_sup):
    bar = "".join(["█" if i<conf//10 else "░" for i in range(10)])
    mtf_txt = "".join(
        f"  {'▲' if s=='BUY' else ('▼' if s=='SELL' else '—')} {tf.upper()}: {s}\n"
        for tf,s in mtf_d.items()
    )
    return (
        f"📊 *{pair}  —  {'LONG 📈' if is_sup else 'SHORT 📉'}*\n"
        f"🕐 {datetime.now(timezone.utc).strftime('%H:%M UTC')}\n\n"
        f"*Zone:* {'SUPPORT' if is_sup else 'RESISTANCE'} @ {zone['price']:.5g} "
        f"{'★'*min(zone['strength'],5)}\n"
        f"*Entry:* {trade['entry']}   *Dir:* {trade['dir']}\n\n"
        f"🎯 *Targets*\n"
        f"  TP1: {trade['tp1']}  ({trade['tp1_pips']} pips | {trade['rr1']}×R)\n"
        f"  TP2: {trade['tp2']}  ({trade['rr2']}×R)\n"
        f"  SL:  {trade['sl']}  ({trade['sl_pips']} pips)\n\n"
        f"💰 Risk ${trade['risk']} → TP1 +${trade['prof1']} | TP2 +${trade['prof2']}\n"
        f"   Lot: {trade['lot']}\n\n"
        f"📈 *Confidence: {conf}%*  {bar}\n"
        f"{chr(10).join('  • '+r for r in reasons)}\n\n"
        f"🕯 *Pattern:* {pat or 'None'}\n"
        f"🔀 *MTF*\n{mtf_txt}"
        f"⚠️ _Not financial advice._"
    ).strip()

def in_cooldown(pair, price, zone_price):
    e = last_signals.get(pair)
    if not e: return False
    return ((time.time()-e["time"])/60 < COOLDOWN_MINUTES and
            abs(price-e["price"]) < abs(zone_price*0.003))

# ============================================================
# HEARTBEAT
# ============================================================
def maybe_heartbeat():
    global last_heartbeat
    if time.time()-last_heartbeat < HEARTBEAT_HOURS*3600: return
    u=int(time.time()-bot_state["start_time"]); h,r=divmod(u,3600); m,_=divmod(r,60)
    send_telegram(
        f"💓 *Heartbeat — Still Alive*\n"
        f"{'⏸ PAUSED' if bot_state['paused'] else '✅ RUNNING'}\n"
        f"Uptime: {h}h {m}m  |  Scans: {bot_state['scan_count']}\n"
        f"Signals: {bot_state['signals_sent']}\n"
        f"_Next in {HEARTBEAT_HOURS}h_"
    )
    last_heartbeat = time.time()

# ============================================================
# SCAN LOOP THREAD
# ============================================================
def scan_loop():
    print("[SCAN] Started", flush=True)
    while True:
        try:
            ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
            print(f"\n[{ts}] Scanning {len(PAIRS)} pairs...", flush=True)
            bot_state["scan_count"]    += 1
            bot_state["last_scan_str"]  = ts
            maybe_heartbeat()

            if bot_state["paused"]:
                time.sleep(CHECK_INTERVAL); continue

            for pair, cfg in PAIRS.items():
                df = get_price_data(cfg["ticker"])
                if df is None or len(df) < 30:
                    time.sleep(3); continue

                price  = float(df["close"].iloc[-1])
                atr    = get_atr(df)
                sh, sl = find_swings(df)
                zones  = [(z,True) for z in cluster_zones(sl,atr)] + \
                         [(z,False) for z in cluster_zones(sh,atr)]

                for zone, is_sup in zones:
                    if abs(price-zone["price"]) > atr*1.5: continue
                    if in_cooldown(pair, price, zone["price"]): continue

                    mtf_score, mtf_d = get_mtf_bias(cfg["ticker"])
                    pat, pat_bull    = detect_pattern(df)
                    conf, reasons    = calc_confidence(zone,price,atr,pat,pat_bull,mtf_score,is_sup)
                    trade            = calc_trade(price, atr, is_sup, cfg)

                    print(f"  [{pair}] zone hit conf={conf}% rr={trade['rr1']}×", flush=True)
                    if trade["rr1"] < MIN_RR_RATIO: continue
                    if conf < MIN_CONFIDENCE: continue

                    if send_telegram(format_signal(pair,zone,trade,conf,reasons,pat,mtf_d,is_sup)):
                        last_signals[pair] = {"price": price, "time": time.time()}
                        bot_state["signals_sent"] += 1

                time.sleep(random.uniform(2, 5))

        except Exception as e:
            print(f"[SCAN CRASH] {e}", flush=True)

        time.sleep(CHECK_INTERVAL)

# ============================================================
# START EVERYTHING
# ============================================================
def start_background_threads():
    threading.Thread(target=scan_loop,       daemon=True).start()
    threading.Thread(target=command_listener, daemon=True).start()
    send_telegram(
        f"🚀 *Signal Bot Live on Render*\n"
        f"Pairs: {', '.join(PAIRS.keys())}\n"
        f"Min conf: {MIN_CONFIDENCE}%  |  R:R: {MIN_RR_RATIO}×\n"
        f"Heartbeat every {HEARTBEAT_HOURS}h\n"
        f"_/status /prices /pause /resume /help_"
    )
    print("[BOOT] Background threads started", flush=True)

# Start threads when module loads (Render uses gunicorn which imports this)
start_background_threads()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
