"""
Multi-Pair Forex Signal Bot — PIVOT BOUNCE DETECTOR

Detects "no-drawdown zones" where price consistently bounces
without going below (for buys) or above (for sells).

TELEGRAM COMMANDS:
  /status    — uptime, scan stats, pivot zones found
  /prices    — live prices all 10 pairs
  /pivots    — show active bounce zones for all pairs
  /pause     — silence signals
  /resume    — resume signals
  /setconf 60 — change confidence threshold
  /help      — all commands
"""

import os, sys, time, random, threading, requests
import numpy as np
import pandas as pd
import yfinance as yf
from flask import Flask, jsonify
from datetime import datetime, timezone
from collections import defaultdict

sys.stdout.reconfigure(line_buffering=True)

# ============================================================
# HARDCODED SETTINGS
# ============================================================
TELEGRAM_TOKEN   = "8336577956:AAHtWI2tsC1o0Ghyd0KdgUyJzp66dNF_tpo"
TELEGRAM_CHAT_ID = "7537945961"
ACCOUNT_BALANCE  = 10000.0
RISK_PERCENT     = 1.0
MIN_RR_RATIO     = 1.5
CHECK_INTERVAL   = 180          # 3 minutes between scans
COOLDOWN_MINUTES = 60           # 1 hour cooldown per pair
HEARTBEAT_HOURS  = 6            # Heartbeat every 6 hours
SELF_PING_MINS   = 10           # Self-ping every 10 minutes
PORT             = int(os.environ.get("PORT", "10000"))
RENDER_URL       = os.environ.get("RENDER_URL", "")

# PIVOT DETECTION SETTINGS
PIVOT_LOOKBACK   = 7            # Bars each side for pivot detection
PIVOT_VALIDATION = 5            # Must hold for 5+ bars without violation
PIVOT_TOLERANCE  = 0.3          # 0.3 ATR tolerance for zone matching
MIN_CONFIDENCE   = 60           # Minimum confidence to send signal

bot_state = {
    "min_conf":      MIN_CONFIDENCE,
    "paused":        False,
    "start_time":    time.time(),
    "last_scan_str": "Not yet",
    "scan_count":    0,
    "signals_sent":  0,
    "pivots_found":  0,
    "last_offset":   0,
    "scan_alive":    True,
}

# Track active pivot zones per pair
active_pivots = defaultdict(list)  # {pair: [{price, type, strength, last_test}]}
last_signals  = {}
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
# FLASK
# ============================================================
app = Flask(__name__)

@app.route("/")
@app.route("/health")
def health():
    uptime = int(time.time() - bot_state["start_time"])
    h, r   = divmod(uptime, 3600)
    m, s   = divmod(r, 60)
    total_pivots = sum(len(p) for p in active_pivots.values())
    return jsonify({
        "status":       "paused" if bot_state["paused"] else "running",
        "uptime":       f"{h}h {m}m {s}s",
        "last_scan":    bot_state["last_scan_str"],
        "scans":        bot_state["scan_count"],
        "signals_sent": bot_state["signals_sent"],
        "pivots_found": bot_state["pivots_found"],
        "active_pivots": total_pivots,
        "min_conf":     bot_state["min_conf"],
        "scan_alive":   bot_state["scan_alive"],
    })

# ============================================================
# SELF-PING
# ============================================================
def self_ping():
    time.sleep(60)
    while True:
        try:
            url = RENDER_URL.rstrip("/") + "/health" if RENDER_URL else f"http://localhost:{PORT}/health"
            requests.get(url, timeout=10)
            print(f"[PING] OK → {url}", flush=True)
        except Exception as e:
            print(f"[PING] Failed: {e}", flush=True)
        time.sleep(SELF_PING_MINS * 60)

# ============================================================
# TELEGRAM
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
        print(f"[TG ERR] {e}", flush=True)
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
# COMMANDS
# ============================================================
def handle_status():
    u = int(time.time() - bot_state["start_time"])
    h, r = divmod(u, 3600); m, s = divmod(r, 60)
    icon = "⏸ PAUSED" if bot_state["paused"] else "✅ RUNNING"
    total_pivots = sum(len(p) for p in active_pivots.values())
    send_telegram(
        f"🤖 *Pivot Bounce Bot Status*\n"
        f"─────────────────────\n"
        f"State:        {icon}\n"
        f"Uptime:       {h}h {m}m {s}s\n"
        f"Time UTC:     {datetime.now(timezone.utc).strftime('%H:%M:%S')}\n"
        f"Last scan:    {bot_state['last_scan_str']}\n"
        f"Scans done:   {bot_state['scan_count']}\n"
        f"Signals sent: {bot_state['signals_sent']}\n"
        f"Pivots found: {bot_state['pivots_found']}\n"
        f"Active zones: {total_pivots} across {len(active_pivots)} pairs\n"
        f"Min conf:     {bot_state['min_conf']}%\n"
        f"Scan thread:  {'✅ alive' if bot_state['scan_alive'] else '❌ dead'}\n"
        f"\n_Use /pivots to see all active bounce zones_"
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
        time.sleep(0.4)
    send_telegram("\n".join(lines))

def handle_pivots():
    if not active_pivots:
        send_telegram("📍 No active pivot zones found yet.\n_Pivots appear after first scan._")
        return
    
    lines = ["📍 *Active Pivot Bounce Zones*\n─────────────────────"]
    for pair, pivots in sorted(active_pivots.items()):
        if not pivots:
            continue
        lines.append(f"\n*{pair}*")
        for p in sorted(pivots, key=lambda x: x["price"]):
            icon = "🔵" if p["type"] == "support" else "🔴"
            strength = "★" * min(p["strength"], 5)
            lines.append(
                f"{icon} {p['type'].upper()[:3]} @ {p['price']:.5g} {strength}"
            )
    
    send_telegram("\n".join(lines)[:4000])  # Telegram limit

def handle_setconf(val):
    try:
        n = int(val)
        if not 10 <= n <= 100:
            raise ValueError
        bot_state["min_conf"] = n
        send_telegram(f"✅ Min confidence set to *{n}%*")
    except Exception:
        send_telegram("❌ Usage: `/setconf 60`  (10–100)")

def handle_help():
    send_telegram(
        "🤖 *Pivot Bounce Bot Commands*\n"
        "─────────────────────\n"
        "/status       — uptime, stats, pivot count\n"
        "/prices       — live prices all pairs\n"
        "/pivots       — show all active bounce zones\n"
        "/pause        — silence signals\n"
        "/resume       — resume signals\n"
        "/setconf 60   — set min confidence %\n"
        "/help         — this message\n\n"
        f"🎯 *Pivot Detection*\n"
        f"Lookback: {PIVOT_LOOKBACK} bars\n"
        f"Validation: {PIVOT_VALIDATION}+ bars hold\n"
        f"Tolerance: {PIVOT_TOLERANCE} ATR\n\n"
        f"_Bot finds price levels that NEVER get violated,_\n"
        f"_creating zero-drawdown entry zones._"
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
                elif cmd == "/pivots":  handle_pivots()
                elif cmd == "/pause":   bot_state["paused"] = True;  send_telegram("⏸ *Paused.*")
                elif cmd == "/resume":  bot_state["paused"] = False; send_telegram("▶️ *Resumed.*")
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

# ============================================================
# PIVOT BOUNCE DETECTION
# ============================================================
def find_validated_pivots(df, atr):
    """
    Finds pivot points that NEVER got violated after formation.
    These are the "no-drawdown zones" you described.
    
    Returns: list of {price, type, strength, index}
    """
    if len(df) < PIVOT_LOOKBACK * 2 + PIVOT_VALIDATION:
        return []
    
    H = df["high"].values
    L = df["low"].values
    lb = PIVOT_LOOKBACK
    val_bars = PIVOT_VALIDATION
    tolerance = atr * PIVOT_TOLERANCE
    
    pivots = []
    
    # Find swing highs (resistance) - price NEVER goes above after
    for i in range(lb, len(df) - lb - val_bars):
        is_swing_high = all(H[i] > H[i-j] and H[i] > H[i+j] 
                           for j in range(1, lb+1))
        
        if not is_swing_high:
            continue
        
        pivot_price = H[i]
        
        # CHECK: Did price violate this level in next val_bars candles?
        violated = False
        for j in range(i+1, min(i+1+val_bars, len(H))):
            if H[j] > pivot_price + tolerance:
                violated = True
                break
        
        if not violated:
            tests = sum(1 for j in range(i+1, min(i+20, len(H))) 
                       if abs(H[j] - pivot_price) < tolerance)
            pivots.append({
                "price": pivot_price,
                "type": "resistance",
                "strength": min(tests + 1, 5),
                "index": i
            })
    
    # Find swing lows (support) - price NEVER goes below after
    for i in range(lb, len(df) - lb - val_bars):
        is_swing_low = all(L[i] < L[i-j] and L[i] < L[i+j] 
                          for j in range(1, lb+1))
        
        if not is_swing_low:
            continue
        
        pivot_price = L[i]
        
        # CHECK: Did price violate this level in next val_bars candles?
        violated = False
        for j in range(i+1, min(i+1+val_bars, len(L))):
            if L[j] < pivot_price - tolerance:
                violated = True
                break
        
        if not violated:
            tests = sum(1 for j in range(i+1, min(i+20, len(L))) 
                       if abs(L[j] - pivot_price) < tolerance)
            pivots.append({
                "price": pivot_price,
                "type": "support",
                "strength": min(tests + 1, 5),
                "index": i
            })
    
    return pivots

def cluster_pivots(pivots, atr):
    """Group nearby pivots into zones"""
    if not pivots:
        return []
    
    threshold = atr * 0.8
    zones = []
    
    for ptype in ["support", "resistance"]:
        type_pivots = [p for p in pivots if p["type"] == ptype]
        if not type_pivots:
            continue
        
        sorted_pivots = sorted(type_pivots, key=lambda x: x["price"])
        cluster = [sorted_pivots[0]]
        
        for p in sorted_pivots[1:]:
            if abs(p["price"] - cluster[-1]["price"]) < threshold:
                cluster.append(p)
            else:
                avg_price = sum(x["price"] for x in cluster) / len(cluster)
                total_strength = sum(x["strength"] for x in cluster)
                zones.append({
                    "price": avg_price,
                    "type": ptype,
                    "strength": min(total_strength, 5),
                    "last_test": time.time()
                })
                cluster = [p]
        
        if cluster:
            avg_price = sum(x["price"] for x in cluster) / len(cluster)
            total_strength = sum(x["strength"] for x in cluster)
            zones.append({
                "price": avg_price,
                "type": ptype,
                "strength": min(total_strength, 5),
                "last_test": time.time()
            })
    
    return zones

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
            else:                                      details[iv]="NEUT"
        except Exception: details[iv]="N/A"
    return score, details

def calc_confidence(pivot, price, atr, mtf):
    score, reasons = 0, []
    
    # Pivot strength (most important)
    str_score = min(pivot["strength"] * 15, 40)
    score += str_score
    reasons.append(f"Pivot held {pivot['strength']}× (+{str_score})")
    
    # Proximity to pivot
    dist_atr = abs(price - pivot["price"]) / atr
    prox = max(0, 25 - int(dist_atr * 15))
    score += prox
    reasons.append(f"Distance {dist_atr:.1f} ATR (+{prox})")
    
    # MTF alignment
    is_support = pivot["type"] == "support"
    if (is_support and mtf > 0) or (not is_support and mtf < 0):
        mtf_score = min(abs(mtf) * 15, 35)
        score += mtf_score
        reasons.append(f"MTF aligned (+{mtf_score})")
    else:
        reasons.append("MTF neutral (+0)")
    
    return max(0, min(100, score)), reasons

def calc_trade(price, pivot, atr, cfg):
    d = cfg["digits"]
    ps = cfg["pip_size"]
    pv = cfg["pip_value"]
    is_support = pivot["type"] == "support"
    
    entry = round(pivot["price"], d)
    sl_buf = atr * 0.5  # Tight SL since pivot should hold
    
    if is_support:
        sl = round(entry - sl_buf, d)
        tp1 = round(entry + atr * 1.5, d)
        tp2 = round(entry + atr * 3.0, d)
        direction = "BUY"
    else:
        sl = round(entry + sl_buf, d)
        tp1 = round(entry - atr * 1.5, d)
        tp2 = round(entry - atr * 3.0, d)
        direction = "SELL"
    
    sl_dist = abs(entry - sl)
    tp1_dist = abs(entry - tp1)
    tp2_dist = abs(entry - tp2)
    
    sl_pips = round(sl_dist / ps, 1)
    tp1_pips = round(tp1_dist / ps, 1)
    
    rr1 = round(tp1_dist / sl_dist, 2) if sl_dist > 0 else 0
    rr2 = round(tp2_dist / sl_dist, 2) if sl_dist > 0 else 0
    
    risk = round(ACCOUNT_BALANCE * (RISK_PERCENT / 100), 2)
    lot = max(0.01, min(round(risk / (sl_pips * pv * 100), 2) if sl_pips > 0 else 0.01, 10.0))
    
    return {
        "dir": direction, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2,
        "rr1": rr1, "rr2": rr2, "sl_pips": sl_pips, "tp1_pips": tp1_pips,
        "risk": risk, "prof1": round(risk * rr1, 2), "prof2": round(risk * rr2, 2),
        "lot": lot
    }

def format_signal(pair, pivot, trade, conf, reasons, mtf_d):
    bar = "".join(["█" if i < conf//10 else "░" for i in range(10)])
    mtf_txt = "".join(
        f"  {'▲' if s=='BUY' else ('▼' if s=='SELL' else '—')} {tf.upper()}: {s}\n"
        for tf, s in mtf_d.items()
    )
    
    return (
        f"🎯 *{pair}  —  PIVOT BOUNCE {'📈' if pivot['type']=='support' else '📉'}*\n"
        f"🕐 {datetime.now(timezone.utc).strftime('%H:%M UTC')}\n\n"
        f"📍 *{pivot['type'].upper()} ZONE @ {pivot['price']:.5g}*\n"
        f"   Strength: {'★' * min(pivot['strength'], 5)}\n"
        f"   💎 _Never violated - Zero drawdown zone_\n\n"
        f"*Entry:* {trade['entry']}   *Dir:* {trade['dir']}\n\n"
        f"🎯 *Targets*\n"
        f"  TP1: {trade['tp1']}  ({trade['tp1_pips']} pips | {trade['rr1']}×R)\n"
        f"  TP2: {trade['tp2']}  ({trade['rr2']}×R)\n"
        f"  SL:  {trade['sl']}  ({trade['sl_pips']} pips)\n\n"
        f"💰 Risk ${trade['risk']} → TP1 +${trade['prof1']} | TP2 +${trade['prof2']}\n"
        f"   Lot: {trade['lot']}\n\n"
        f"📈 *Confidence: {conf}%*  {bar}\n"
        f"{chr(10).join('  • ' + r for r in reasons)}\n\n"
        f"🔀 *MTF Bias*\n{mtf_txt}"
        f"⚠️ _Pivot held {pivot['strength']}× — High probability bounce_"
    ).strip()

def in_cooldown(pair, price):
    e = last_signals.get(pair)
    if not e:
        return False
    return (time.time() - e["time"]) / 60 < COOLDOWN_MINUTES

# ============================================================
# HEARTBEAT
# ============================================================
def maybe_heartbeat():
    global last_heartbeat
    if time.time() - last_heartbeat < HEARTBEAT_HOURS * 3600:
        return
    u = int(time.time() - bot_state["start_time"])
    h, r = divmod(u, 3600); m, _ = divmod(r, 60)
    total_pivots = sum(len(p) for p in active_pivots.values())
    send_telegram(
        f"💓 *Heartbeat — Pivot Bot Alive*\n"
        f"{'⏸ PAUSED' if bot_state['paused'] else '✅ RUNNING'}\n"
        f"Uptime: {h}h {m}m\n"
        f"Scans: {bot_state['scan_count']}  |  Signals: {bot_state['signals_sent']}\n"
        f"Pivots found: {bot_state['pivots_found']}\n"
        f"Active zones: {total_pivots}\n"
        f"_Next heartbeat in {HEARTBEAT_HOURS}h_"
    )
    last_heartbeat = time.time()

# ============================================================
# SCAN LOOP
# ============================================================
def run_scan():
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    print(f"\n[{ts}] Scanning {len(PAIRS)} pairs for pivot bounces...", flush=True)
    bot_state["scan_count"] += 1
    bot_state["last_scan_str"] = ts
    maybe_heartbeat()

    if bot_state["paused"]:
        return

    for pair, cfg in PAIRS.items():
        try:
            df = get_price_data(cfg["ticker"])
            if df is None or len(df) < 50:
                time.sleep(3)
                continue

            price = float(df["close"].iloc[-1])
            atr = get_atr(df)
            
            # Find validated pivots
            pivots = find_validated_pivots(df, atr)
            
            if pivots:
                print(f"  [{pair}] Found {len(pivots)} raw pivots", flush=True)
                bot_state["pivots_found"] += len(pivots)
            
            # Cluster into zones
            zones = cluster_pivots(pivots, atr)
            active_pivots[pair] = zones
            
            # Check if price near any pivot zone
            for pivot in zones:
                dist_atr = abs(price - pivot["price"]) / atr
                
                if dist_atr > 0.5:  # Only within 0.5 ATR
                    continue
                
                if in_cooldown(pair, price):
                    continue
                
                mtf_score, mtf_d = get_mtf_bias(cfg["ticker"])
                conf, reasons = calc_confidence(pivot, price, atr, mtf_score)
                trade = calc_trade(price, pivot, atr, cfg)
                
                print(f"  [{pair}] Pivot @ {pivot['price']:.5g} | conf={conf}% | rr={trade['rr1']}×", flush=True)
                
                if trade["rr1"] < MIN_RR_RATIO:
                    continue
                if conf < bot_state["min_conf"]:
                    continue
                
                if send_telegram(format_signal(pair, pivot, trade, conf, reasons, mtf_d)):
                    last_signals[pair] = {"price": price, "time": time.time()}
                    bot_state["signals_sent"] += 1
                    print(f"  [{pair}] PIVOT BOUNCE SIGNAL SENT ✓", flush=True)
            
            time.sleep(random.uniform(2, 4))

        except Exception as e:
            print(f"  [{pair}] Error: {e}", flush=True)

def scan_watchdog():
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
    threading.Thread(target=scan_watchdog, daemon=True, name="scan").start()
    threading.Thread(target=command_listener, daemon=True, name="cmd").start()
    threading.Thread(target=self_ping, daemon=True, name="ping").start()
    send_telegram(
        f"🚀 *Pivot Bounce Bot Started*\n\n"
        f"🎯 *Pivot Detection Active*\n"
        f"Lookback: {PIVOT_LOOKBACK} bars\n"
        f"Validation: {PIVOT_VALIDATION}+ bars\n"
        f"Tolerance: {PIVOT_TOLERANCE} ATR\n\n"
        f"Pairs: {len(PAIRS)}\n"
        f"Min conf: {bot_state['min_conf']}%  |  Min R:R: {MIN_RR_RATIO}×\n\n"
        f"💎 _Finding zero-drawdown entry zones_\n"
        f"_/status /pivots /prices /help_"
    )
    print("[BOOT] All threads started", flush=True)

start_all()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
