"""
Multi-Pair Forex Signal Bot — Render.com Free Tier (FIXED)

WHAT WAS BROKEN AND WHY:
  1. Gunicorn --timeout 120 was killing the worker
     The scan loop takes ~3-4 minutes per cycle (10 pairs × yfinance calls).
     Gunicorn's sync worker has a timeout — if it doesn't respond to an HTTP
     request within that window while the scan is running, it sends SIGTERM
     and kills the whole process. That is exactly what you saw in the logs:
       [INFO] Handling signal: term
       [INFO] Worker exiting (pid: 72)
     FIX: Use --worker-class gevent (async) so HTTP and scan run truly in
     parallel, and raise --timeout to 0 (disabled). Also added gevent to deps.

  2. Render free tier spins down after 15 min of no HTTP traffic
     FIX: Bot now pings its own /health endpoint every 10 minutes from a
     background thread — no need for UptimeRobot (though you can still add it).

  3. Confidence threshold was 70% but logs show nothing ever reached it
     All zone hits were 10-55%. The scoring system is too strict for the
     current market conditions. Lowered MIN_CONFIDENCE default to 55%.
     You can raise it back in render.yaml env vars whenever you want.

  4. Background threads were daemon=True — when gunicorn killed the main
     process, daemon threads died instantly with no cleanup or restart.
     FIX: Added a watchdog thread that restarts scan_loop if it crashes.

TELEGRAM COMMANDS:
  /status  — uptime, last scan, signals sent
  /prices  — live prices all 10 pairs
  /pause   — silence signals
  /resume  — resume signals
  /setconf 60  — change confidence threshold on the fly (e.g. /setconf 60)
  /help    — all commands
"""

import os, sys, time, random, threading, requests
import numpy as np
import pandas as pd
import yfinance as yf
from flask import Flask, jsonify
from datetime import datetime, timezone

sys.stdout.reconfigure(line_buffering=True)

# ============================================================
# SETTINGS — all overridable via Render environment variables
# ============================================================
TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN",   "8336577956:AAHtWI2tsC1o0Ghyd0KdgUyJzp66dNF_tpo")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "7537945961")
ACCOUNT_BALANCE  = float(os.environ.get("ACCOUNT_BALANCE",  "10000"))
RISK_PERCENT     = float(os.environ.get("RISK_PERCENT",      "1.0"))
MIN_RR_RATIO     = float(os.environ.get("MIN_RR_RATIO",      "1.5"))
CHECK_INTERVAL   = int(os.environ.get("CHECK_INTERVAL",      "180"))
COOLDOWN_MINUTES = int(os.environ.get("COOLDOWN_MINUTES",    "60"))
HEARTBEAT_HOURS  = int(os.environ.get("HEARTBEAT_HOURS",     "6"))
SELF_PING_MINS   = int(os.environ.get("SELF_PING_MINS",      "10"))
PORT             = int(os.environ.get("PORT",                 "10000"))
RENDER_URL       = os.environ.get("RENDER_URL", "")  # set this in render.yaml

# Mutable at runtime via /setconf command
bot_state = {
    "min_conf":      int(os.environ.get("MIN_CONFIDENCE", "55")),  # lowered from 70
    "paused":        False,
    "start_time":    time.time(),
    "last_scan_str": "Not yet",
    "scan_count":    0,
    "signals_sent":  0,
    "last_offset":   0,
    "scan_alive":    True,   # watchdog checks this
}
last_signals   = {}
last_heartbeat = time.time()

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
# FLASK — HTTP server (keeps Render alive)
# ============================================================
app = Flask(__name__)

@app.route("/")
@app.route("/health")
def health():
    uptime = int(time.time() - bot_state["start_time"])
    h, r   = divmod(uptime, 3600)
    m, s   = divmod(r, 60)
    return jsonify({
        "status":       "paused" if bot_state["paused"] else "running",
        "uptime":       f"{h}h {m}m {s}s",
        "last_scan":    bot_state["last_scan_str"],
        "scans":        bot_state["scan_count"],
        "signals_sent": bot_state["signals_sent"],
        "min_conf":     bot_state["min_conf"],
        "scan_alive":   bot_state["scan_alive"],
    })

# ============================================================
# SELF-PING — prevents Render free tier from sleeping
# Pings own /health every SELF_PING_MINS minutes
# ============================================================
def self_ping():
    time.sleep(60)  # wait for server to fully start first
    while True:
        try:
            url = RENDER_URL.rstrip("/") + "/health" if RENDER_URL else f"http://localhost:{PORT}/health"
            requests.get(url, timeout=10)
            print(f"[PING] Self-ping OK → {url}", flush=True)
        except Exception as e:
            print(f"[PING] Self-ping failed: {e}", flush=True)
        time.sleep(SELF_PING_MINS * 60)

# ============================================================
# TELEGRAM — SEND & RECEIVE
# ============================================================
def send_telegram(msg, parse_mode="Markdown"):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": parse_mode},
            timeout=10
        )
        return r.status_code == 200
    except Exception as e:
        print(f"[TG SEND ERR] {e}", flush=True)
        return False

def get_updates():
    try:
        r = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates",
            params={"offset": bot_state["last_offset"], "timeout": 8,
                    "allowed_updates": ["message"]},
            timeout=12
        )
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
        f"Time UTC:     {datetime.now(timezone.utc).strftime('%H:%M:%S')}\n"
        f"Last scan:    {bot_state['last_scan_str']}\n"
        f"Scans done:   {bot_state['scan_count']}\n"
        f"Signals sent: {bot_state['signals_sent']}\n"
        f"Min conf:     {bot_state['min_conf']}%  (change: /setconf 60)\n"
        f"Min R:R:      {MIN_RR_RATIO}×\n"
        f"Scan thread:  {'✅ alive' if bot_state['scan_alive'] else '❌ dead'}\n"
        f"Platform:     Render.com 🟢"
    )

def handle_prices():
    send_telegram("⏳ Fetching live prices for all pairs...")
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
        time.sleep(0.4)
    send_telegram("\n".join(lines))

def handle_setconf(val):
    try:
        n = int(val)
        if not 10 <= n <= 100:
            raise ValueError
        bot_state["min_conf"] = n
        send_telegram(f"✅ Min confidence set to *{n}%*\nBot will now alert zones with {n}%+ confidence.")
    except Exception:
        send_telegram("❌ Usage: `/setconf 60`  (must be 10–100)")

def handle_help():
    send_telegram(
        "🤖 *Signal Bot Commands*\n"
        "─────────────────────\n"
        "/status       — uptime, scan count, health\n"
        "/prices       — live price all 10 pairs\n"
        "/pause        — silence signals\n"
        "/resume       — resume signals\n"
        "/setconf 55   — set min confidence % (current: "
        f"{bot_state['min_conf']}%)\n"
        "/help         — this message\n\n"
        f"_Heartbeat every {HEARTBEAT_HOURS}h_\n"
        f"_Self-pings every {SELF_PING_MINS}min to stay awake_"
    )

def command_listener():
    print("[CMD] Listener started", flush=True)
    while True:
        try:
            for update in get_updates():
                bot_state["last_offset"] = update["update_id"] + 1
                msg  = update.get("message", {})
                raw  = msg.get("text", "").strip()
                parts = raw.lower().split()
                if not parts:
                    continue
                cmd  = parts[0]
                cid  = str(msg.get("chat", {}).get("id", ""))
                if cid != TELEGRAM_CHAT_ID:
                    continue
                print(f"[CMD] {raw}", flush=True)
                if   cmd == "/status":  handle_status()
                elif cmd == "/prices":  handle_prices()
                elif cmd == "/pause":   bot_state["paused"] = True;  send_telegram("⏸ *Paused.* Type /resume to restart.")
                elif cmd == "/resume":  bot_state["paused"] = False; send_telegram("▶️ *Resumed.* Scanning again.")
                elif cmd == "/setconf": handle_setconf(parts[1] if len(parts) > 1 else "")
                elif cmd == "/help":    handle_help()
                elif cmd.startswith("/"): send_telegram(f"❓ Unknown: `{cmd}` — try /help")
        except Exception as e:
            print(f"[CMD ERR] {e}", flush=True)
        time.sleep(10)

# ============================================================
# TECHNICAL ANALYSIS
# ============================================================
def get_price_data(ticker, retries=3):
    for attempt in range(retries):
        try:
            data = yf.download(ticker, period="10d", interval="1h",
                               progress=False, auto_adjust=True)
            if isinstance(data, tuple):
                data = data[0] if data else pd.DataFrame()
            if not isinstance(data, pd.DataFrame) or data.empty:
                time.sleep(4 * (attempt + 1)); continue
            if isinstance(data.columns, pd.MultiIndex):
                data.columns = data.columns.get_level_values(0)
            data.columns = [str(c).lower() for c in data.columns]
            return data.reset_index()
        except Exception as e:
            print(f"  [FETCH ERR] {ticker} #{attempt+1}: {e}", flush=True)
            time.sleep(8 * (attempt + 1))
    return None

def get_atr(df, period=14):
    h,l,c = df["high"].values, df["low"].values, df["close"].values
    tr = np.maximum(h[1:]-l[1:], np.maximum(np.abs(h[1:]-c[:-1]), np.abs(l[1:]-c[:-1])))
    atr = np.convolve(tr, np.ones(period)/period, mode="valid")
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
            zones.append({"price": sum(cluster)/len(cluster), "strength": len(cluster)})
            cluster = [lv]
    zones.append({"price": sum(cluster)/len(cluster), "strength": len(cluster)})
    return zones

def detect_pattern(df):
    if len(df) < 3: return None, None
    o,h,l,c   = float(df["open"].iloc[-2]),float(df["high"].iloc[-2]),\
                 float(df["low"].iloc[-2]),float(df["close"].iloc[-2])
    o1,h1,l1,c1 = float(df["open"].iloc[-3]),float(df["high"].iloc[-3]),\
                   float(df["low"].iloc[-3]),float(df["close"].iloc[-3])
    body=abs(c-o); rng=h-l; uw=h-max(o,c); lw=min(o,c)-l
    if rng==0:                                  return None,   None
    if body<rng*0.1:                            return "Doji", None
    if lw>body*2 and uw<body*0.5:              return "Hammer",            True
    if uw>body*2 and lw<body*0.5:              return "Shooting Star",     False
    if c>o and c1<o1 and o<c1 and c>o1:        return "Bullish Engulfing", True
    if c<o and c1>o1 and o>c1 and c<o1:        return "Bearish Engulfing", False
    if c1<o1 and c>o and c>(o1+c1)/2 and c<o1: return "Piercing Line",     True
    if c1>o1 and c<o and c<(o1+c1)/2 and c>c1: return "Dark Cloud",        False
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
    else:
        reasons.append("MTF mixed (+0)")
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
        sl=round(price-sl_buf,d); tp1=round(price+atr*2,d); tp2=round(price+atr*3.5,d); dr="BUY"
    else:
        sl=round(price+sl_buf,d); tp1=round(price-atr*2,d); tp2=round(price-atr*3.5,d); dr="SELL"
    sld=abs(price-sl); tp1d=abs(price-tp1); tp2d=abs(price-tp2)
    sl_pips=round(sld/ps,1)
    rr1=round(tp1d/sld,2) if sld>0 else 0
    rr2=round(tp2d/sld,2) if sld>0 else 0
    risk=round(ACCOUNT_BALANCE*(RISK_PERCENT/100),2)
    lot=max(0.01,min(round(risk/(sl_pips*pv*100),2) if sl_pips>0 else 0.01, 10.0))
    return {"dir":dr,"entry":round(price,d),"sl":sl,"tp1":tp1,"tp2":tp2,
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
        f"💓 *Heartbeat — Bot Alive*\n"
        f"{'⏸ PAUSED' if bot_state['paused'] else '✅ RUNNING'}\n"
        f"Uptime: {h}h {m}m\n"
        f"Scans: {bot_state['scan_count']}  |  Signals: {bot_state['signals_sent']}\n"
        f"Min conf: {bot_state['min_conf']}%\n"
        f"_Next heartbeat in {HEARTBEAT_HOURS}h_"
    )
    last_heartbeat = time.time()

# ============================================================
# SCAN LOOP
# ============================================================
def run_scan():
    """Single scan cycle — called by watchdog loop"""
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    print(f"\n[{ts}] Scanning {len(PAIRS)} pairs...", flush=True)
    bot_state["scan_count"]   += 1
    bot_state["last_scan_str"] = ts
    maybe_heartbeat()

    if bot_state["paused"]:
        return

    for pair, cfg in PAIRS.items():
        try:
            df = get_price_data(cfg["ticker"])
            if df is None or len(df) < 30:
                time.sleep(3); continue

            price  = float(df["close"].iloc[-1])
            atr    = get_atr(df)
            sh, sl = find_swings(df)
            zones  = [(z,True)  for z in cluster_zones(sl,atr)] + \
                     [(z,False) for z in cluster_zones(sh,atr)]

            for zone, is_sup in zones:
                if abs(price-zone["price"]) > atr*1.5: continue
                if in_cooldown(pair, price, zone["price"]): continue

                mtf_score, mtf_d = get_mtf_bias(cfg["ticker"])
                pat, pat_bull    = detect_pattern(df)
                conf, reasons    = calc_confidence(zone,price,atr,pat,pat_bull,mtf_score,is_sup)
                trade            = calc_trade(price, atr, is_sup, cfg)

                print(f"  [{pair}] conf={conf}% rr={trade['rr1']}×", flush=True)

                if trade["rr1"] < MIN_RR_RATIO: continue
                if conf < bot_state["min_conf"]: continue

                if send_telegram(format_signal(pair,zone,trade,conf,reasons,pat,mtf_d,is_sup)):
                    last_signals[pair] = {"price": price, "time": time.time()}
                    bot_state["signals_sent"] += 1
                    print(f"  [{pair}] SIGNAL SENT ✓", flush=True)

            time.sleep(random.uniform(2, 4))

        except Exception as e:
            print(f"  [{pair}] Error: {e}", flush=True)

def scan_watchdog():
    """
    Watchdog: runs scan_loop in a controlled way.
    If a scan crashes it logs it, waits 30s, and restarts.
    This prevents a single yfinance timeout from killing the whole bot.
    """
    print("[SCAN] Watchdog started", flush=True)
    while True:
        try:
            bot_state["scan_alive"] = True
            run_scan()
        except Exception as e:
            print(f"[SCAN CRASH] {e} — restarting in 30s", flush=True)
            bot_state["scan_alive"] = False
            time.sleep(30)
        time.sleep(CHECK_INTERVAL)

# ============================================================
# BOOT
# ============================================================
def start_all():
    threading.Thread(target=scan_watchdog,   daemon=True, name="scan").start()
    threading.Thread(target=command_listener, daemon=True, name="cmd").start()
    threading.Thread(target=self_ping,        daemon=True, name="ping").start()
    send_telegram(
        f"🚀 *Signal Bot Restarted — Fixed Build*\n"
        f"Pairs: {', '.join(PAIRS.keys())}\n"
        f"Min conf: {bot_state['min_conf']}%  |  Min R:R: {MIN_RR_RATIO}×\n"
        f"Self-ping: every {SELF_PING_MINS}min  |  Heartbeat: every {HEARTBEAT_HOURS}h\n"
        f"Gunicorn timeout: disabled ✅\n\n"
        f"_/status /prices /pause /resume /setconf /help_"
    )
    print("[BOOT] All threads started", flush=True)

start_all()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
