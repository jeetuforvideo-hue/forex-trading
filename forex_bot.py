import os
import io
import csv
import sys
import time
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# =====================================================================
# 0. AUTO-INSTALL REQUIRED PACKAGES
# =====================================================================
REQUIRED_PACKAGES = ["requests", "numpy", "pandas", "yfinance", "matplotlib"]
for pkg in REQUIRED_PACKAGES:
    try:
        __import__(pkg)
    except ImportError:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "--user", pkg])
        except Exception:
            try:
                subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])
            except Exception as e:
                print(f"Package install warning ({pkg}): {e}", flush=True)

import requests
import numpy as np
import pandas as pd
import yfinance as yf

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches

HTTP_SESSION = requests.Session()
HTTP_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0",
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache"
})

TELEGRAM_SESSION = requests.Session()
TELEGRAM_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0",
    "Connection": "keep-alive"
})

EXECUTOR = ThreadPoolExecutor(max_workers=10)

# =====================================================================
# 1. CONFIGURATION (SMC OR ICT OR SMC+ICT · $100 RISK · 1 TRADE/DAY)
# =====================================================================
BOT_TOKEN          = os.getenv("BOT_TOKEN") or "YOUR_TELEGRAM_BOT_TOKEN"
CHAT_ID            = os.getenv("CHAT_ID") or "5610520408"
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY") or ""  # Optional free key

STARTING_CAPITAL_USD = 5000.0
RISK_PER_TRADE_USD   = 100.0
DAILY_STOP_LOSS_USD  = 100.0
WEEKLY_STOP_LOSS_USD = 300.0
MAX_DAILY_TRADES     = 1       # 1 trade/day hard limit (chahein toh 2 ya 3 kar sakte hain)
MAX_DAILY_LOSSES     = 1
PRIMARY_RR_TARGET    = 2.0
BREAKEVEN_LOCK_R     = 1.0
JOURNAL_CSV_PATH     = "master_trading_journal.csv"

ASSETS = {
    "XAU/USD": {
        "mt5_name": "XAUUSD",
        "title": "Gold Spot / USD",
        "cmd_keys": ["/gold", "gold", "/xauusd", "xauusd"],
        "tv_tickers": ["ICMARKETS:XAUUSD", "PEPPERSTONE:XAUUSD", "OANDA:XAUUSD", "FOREXCOM:XAUUSD"],
        "tv_screener": "cfd",
        "yf_symbol": "GC=F",
        "smt_pair_name": "Silver (SI=F)",
        "decimals": 2,
        "spread_cost": 0.35,
        "min_sl_dist": 3.00,
        "max_sl_dist": 16.00,
        "min_lot": 0.01,
        "max_lot": 0.50,
        "is_crypto": False
    },
    "BTC/USD": {
        "mt5_name": "BTCUSD",
        "title": "Bitcoin / USD",
        "cmd_keys": ["/btc", "btc", "/btcusd", "btcusd"],
        "tv_tickers": ["ICMARKETS:BTCUSD", "PEPPERSTONE:BTCUSD", "COINBASE:BTCUSD", "BINANCE:BTCUSDT"],
        "tv_screener": "crypto",
        "coinbase_symbol": "BTC-USD",
        "binance_symbol": "BTCUSDT",
        "yf_symbol": "BTC-USD",
        "smt_pair_name": "Ethereum (ETH)",
        "decimals": 2,
        "spread_cost": 28.00,
        "min_sl_dist": 180.00,
        "max_sl_dist": 1600.00,
        "min_lot": 0.01,
        "max_lot": 0.50,
        "is_crypto": True
    }
}

# Caches & Runtime State (0-Start)
ohlc_cache           = {}
options_cache        = {}
smt_cache            = {}
macro_cache          = {"ts": 0.0, "data": None}
btc_micro_cache      = {"ts": 0.0, "data": None}
news_cache           = {"ts": 0.0, "events": []}
last_signal_candle   = {k: None for k in ASSETS}
pair_cooldown_until  = {k: datetime.min.replace(tzinfo=timezone.utc) for k in ASSETS}
last_update_id       = 0

trades_today         = 0
losses_today         = 0
daily_pnl            = 0.0
weekly_pnl           = 0.0
total_pnl            = 0.0
open_trades          = []
closed_trades        = []

_ist_init            = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
current_day_ist      = _ist_init.date()
current_week_ist     = _ist_init.isocalendar()[1]

# =====================================================================
# 2. TIMEZONE, ICT KILLZONES, SILVER BULLET, MACRO & NEWS FILTER
# =====================================================================
def utc_now():
    return datetime.now(timezone.utc)

def ist_now():
    return utc_now() + timedelta(hours=5, minutes=30)

def to_ny(dt_utc):
    try:
        return dt_utc.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return dt_utc - timedelta(hours=5)

def to_london(dt_utc):
    try:
        return dt_utc.astimezone(ZoneInfo("Europe/London"))
    except Exception:
        return dt_utc

def is_gold_market_open():
    now = ist_now()
    wd = now.weekday()
    hr = now.hour + now.minute / 60.0
    if wd == 5 and hr >= 3.5:
        return False
    if wd == 6:
        return False
    if wd == 0 and hr < 3.5:
        return False
    return True

def get_ict_killzone_and_macro(is_crypto=False):
    now_utc = utc_now()
    ny_dt   = to_ny(now_utc)
    lon_dt  = to_london(now_utc)
    ny_hr   = ny_dt.hour + ny_dt.minute / 60.0
    lon_hr  = lon_dt.hour + lon_dt.minute / 60.0
    ny_min  = ny_dt.minute

    if (not is_crypto) and (not is_gold_market_open()):
        return {
            "active": False,
            "killzone": "Weekend Closed",
            "silver_bullet": "Inactive",
            "macro": "Standby",
            "inst_window": "Weekend Closed"
        }

    if 20.0 <= ny_hr or ny_hr < 0.0:
        kz = "🌏 Asian Range (Accumulation)"
        kz_active = is_crypto
    elif 2.0 <= ny_hr < 5.5:
        kz = "🔥 London Open Killzone (02:00–05:30 NY)"
        kz_active = True
    elif 8.0 <= ny_hr < 11.5:
        kz = "🔥 NY AM Killzone (08:00–11:30 NY)"
        kz_active = True
    elif 13.5 <= ny_hr < 16.0:
        kz = "🟢 NY PM Killzone (13:30–16:00 NY)"
        kz_active = True
    elif 11.5 <= ny_hr < 13.5:
        kz = "⏸️ NY Lunch (Chop Window)"
        kz_active = False
    else:
        kz = "⚪ Off-Killzone"
        kz_active = is_crypto

    if 3.0 <= ny_hr < 4.0:
        sb = "🎯 London Silver Bullet (03:00–04:00 NY)"
    elif 10.0 <= ny_hr < 11.0:
        sb = "🎯 NY AM Silver Bullet (10:00–11:00 NY)"
    elif 14.0 <= ny_hr < 15.0:
        sb = "🎯 NY PM Silver Bullet (14:00–15:00 NY)"
    else:
        sb = "Inactive"

    in_macro = (ny_min >= 50 or ny_min <= 10) and (2.0 <= ny_hr <= 5.2 or 8.5 <= ny_hr <= 11.2 or 13.5 <= ny_hr <= 15.2)
    macro_txt = "⚡ ACTIVE ICT MACRO (xx:50–xx:10)" if in_macro else "Standby"

    if not is_crypto:
        if 10.25 <= lon_hr <= 11.25:
            inst_w = "LBMA AM Fix"
        elif 8.0 <= ny_hr <= 9.5:
            inst_w = "COMEX Open"
        elif 14.75 <= lon_hr <= 15.75:
            inst_w = "LBMA PM Fix / NY Overlap"
        else:
            inst_w = "London/NY Session"
    else:
        inst_w = "US Spot ETF / NY Open" if (9.25 <= ny_hr <= 11.5) else "24/7 Crypto Flow"

    return {
        "active": kz_active,
        "killzone": kz,
        "silver_bullet": sb,
        "macro": macro_txt,
        "inst_window": inst_w
    }

def is_usd_news_clear():
    now_ts = time.time()
    if (now_ts - news_cache["ts"]) > 1800 or not news_cache["events"]:
        try:
            r = HTTP_SESSION.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=3.5)
            if r.status_code == 200:
                evts = []
                for it in r.json():
                    if str(it.get("impact", "")).strip() == "High" and str(it.get("country", "")).upper() == "USD":
                        try:
                            dt = datetime.fromisoformat(str(it.get("date", ""))).astimezone(timezone.utc)
                            evts.append({"title": str(it.get("title", "USD News")), "time": dt})
                        except Exception:
                            pass
                news_cache["events"] = evts
                news_cache["ts"] = now_ts
        except Exception:
            pass

    now_u = utc_now()
    for ev in news_cache["events"]:
        diff_m = (ev["time"] - now_u).total_seconds() / 60.0
        if -15.0 <= diff_m <= 15.0:
            return False, ev["title"]
    return True, "Clear"

# =====================================================================
# 3. TELEGRAM HELPERS & JOURNAL
# =====================================================================
def send_chat_action(action="upload_photo", target_chat_id=CHAT_ID):
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        TELEGRAM_SESSION.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendChatAction",
            json={"chat_id": target_chat_id, "action": action},
            timeout=2.0
        )
    except Exception:
        pass

def send_tg_message(text, target_chat_id=CHAT_ID):
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        print(f"\n[TG MSG]\n{text}\n", flush=True)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        TELEGRAM_SESSION.post(
            url,
            json={"chat_id": target_chat_id, "text": text, "parse_mode": "HTML"},
            timeout=6
        )
    except Exception as e:
        print(f"TG Message Error: {e}", flush=True)

def send_tg_photo(caption_html, img_buf, target_chat_id=CHAT_ID):
    if img_buf is None or not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        send_tg_message(caption_html, target_chat_id)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    photo_bytes = img_buf.getvalue()
    try:
        if len(caption_html) <= 1020:
            r = TELEGRAM_SESSION.post(
                url,
                data={"chat_id": target_chat_id, "caption": caption_html, "parse_mode": "HTML"},
                files={"photo": ("master_signal.png", photo_bytes, "image/png")},
                timeout=10
            )
            if r.status_code == 200 and r.json().get("ok"):
                return
        TELEGRAM_SESSION.post(
            url,
            data={"chat_id": target_chat_id},
            files={"photo": ("master_signal.png", photo_bytes, "image/png")},
            timeout=10
        )
        send_tg_message(caption_html, target_chat_id)
    except Exception as e:
        print(f"TG Photo Error: {e}", flush=True)
        send_tg_message(caption_html, target_chat_id)

def fmt(val, dec=2):
    if val is None:
        return "N/A"
    return f"{float(val):,.{dec}f}"

def log_trade_csv(tr, result_label, pnl_usd, r_mult):
    row = {
        "Time_IST": ist_now().strftime("%Y-%m-%d %I:%M %p"),
        "Asset": tr["mt5_name"],
        "Engine": tr.get("setup_source", "SMC+ICT"),
        "Direction": tr["direction"],
        "Setup": tr["setup_title"],
        "Entry": tr["entry"],
        "SL": tr["sl"],
        "TP2": tr["tp2"],
        "Lot": tr["lot"],
        "Result": result_label,
        "R": f"{r_mult:+.1f}R",
        "PnL_USD": f"{pnl_usd:+.2f}"
    }
    def _write():
        exists = os.path.isfile(JOURNAL_CSV_PATH)
        try:
            with open(JOURNAL_CSV_PATH, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(row.keys()))
                if not exists:
                    w.writeheader()
                w.writerow(row)
        except Exception:
            pass
    threading.Thread(target=_write, daemon=True).start()

# =====================================================================
# 4. LIVE OHLC DATA ENGINE (BTC & GOLD — MT5 SPOT SYNCED)
# =====================================================================
def fetch_tv_spot(tv_tickers, screener="cfd"):
    url = f"https://scanner.tradingview.com/{screener}/scan?cb={time.time_ns()}"
    payload = {
        "symbols": {"tickers": tv_tickers, "query": {"types": []}},
        "columns": ["close", "open|5", "high|5", "low|5", "close|5"]
    }
    try:
        r = HTTP_SESSION.post(url, json=payload, timeout=3.0)
        if r.status_code == 200:
            items = {x.get("s"): x.get("d", []) for x in r.json().get("data", [])}
            for tk in tv_tickers:
                d = items.get(tk)
                if d and d[0] is not None:
                    spot = float(d[0])
                    o5 = float(d[1]) if d[1] is not None else spot
                    h5 = max(float(d[2]) if d[2] is not None else spot, o5, spot)
                    l5 = min(float(d[3]) if d[3] is not None else spot, o5, spot)
                    return {"spot": spot, "o5": o5, "h5": h5, "l5": l5, "c5": spot}
    except Exception:
        pass
    return None

def sanitize_df(df, min_bars=40):
    if df is None or df.empty:
        return None
    df = df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]
    if isinstance(df.index, pd.DatetimeIndex):
        df.index = df.index.tz_localize("UTC") if df.index.tz is None else df.index.tz_convert("UTC")
    df = df[~df.index.duplicated(keep="last")].sort_index()
    for col in ["Open", "High", "Low", "Close"]:
        if col not in df.columns:
            return None
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "Volume" not in df.columns:
        df["Volume"] = 0.0
    else:
        df["Volume"] = pd.to_numeric(df["Volume"], errors="coerce").fillna(0.0)
    df.dropna(subset=["Open", "High", "Low", "Close"], inplace=True)
    df = df[df["Close"] > 0]
    return df[["Open", "High", "Low", "Close", "Volume"]] if len(df) >= min_bars else None

def fetch_twelvedata_5m(symbol="XAU/USD", limit=450):
    if not TWELVEDATA_API_KEY:
        return None
    try:
        r = HTTP_SESSION.get(
            "https://api.twelvedata.com/time_series",
            params={
                "symbol": symbol,
                "interval": "5min",
                "outputsize": limit,
                "timezone": "UTC",
                "apikey": TWELVEDATA_API_KEY
            },
            timeout=4.5
        ).json()
        vals = r.get("values")
        if isinstance(vals, list) and len(vals) >= 40:
            df = pd.DataFrame(vals)
            df["Date"] = pd.to_datetime(df["datetime"], utc=True)
            df.set_index("Date", inplace=True)
            df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close"}, inplace=True)
            df["Volume"] = 0.0
            return sanitize_df(df)
    except Exception:
        pass
    return None

def fetch_crypto_5m_ohlc(cb_product="BTC-USD", binance_sym="BTCUSDT", limit=450):
    try:
        r = HTTP_SESSION.get(
            f"https://api.exchange.coinbase.com/products/{cb_product}/candles",
            params={"granularity": 300},
            timeout=3.5
        )
        if r.status_code == 200 and isinstance(r.json(), list):
            df = pd.DataFrame(r.json(), columns=["t", "Low", "High", "Open", "Close", "Volume"])
            df["Date"] = pd.to_datetime(df["t"], unit="s", utc=True)
            df.set_index("Date", inplace=True)
            return sanitize_df(df.iloc[-limit:])
    except Exception:
        pass

    for base in ["https://data-api.binance.vision/api/v3/klines", "https://api.binance.com/api/v3/klines"]:
        try:
            r = HTTP_SESSION.get(base, params={"symbol": binance_sym, "interval": "5m", "limit": limit}, timeout=3.5).json()
            if isinstance(r, list) and len(r) >= 40:
                df = pd.DataFrame(r, columns=["t", "Open", "High", "Low", "Close", "Volume", "ct", "qv", "tr", "tbb", "tbq", "ig"])
                df["Date"] = pd.to_datetime(df["t"], unit="ms", utc=True)
                df.set_index("Date", inplace=True)
                return sanitize_df(df)
        except Exception:
            continue
    return None

def get_synced_ohlc(pair_key):
    info = ASSETS[pair_key]
    now = utc_now()
    bucket_5m = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
    cached = ohlc_cache.get(pair_key)

    tv_future = EXECUTOR.submit(fetch_tv_spot, info["tv_tickers"], info["tv_screener"])

    df_5m = None
    if cached and cached["bucket_5m"] == bucket_5m and (time.time() - cached["ts"]) < 290:
        df_5m = cached["df_5m"].copy()
    else:
        if info["is_crypto"]:
            df_5m = fetch_crypto_5m_ohlc("BTC-USD", "BTCUSDT", 450)
        else:
            df_5m = fetch_twelvedata_5m("XAU/USD", 450)
            if df_5m is None:
                try:
                    raw = yf.Ticker(info["yf_symbol"]).history(period="5d", interval="5m", auto_adjust=False)
                    df_5m = sanitize_df(raw)
                except Exception:
                    df_5m = None

        if df_5m is not None:
            ohlc_cache[pair_key] = {"ts": time.time(), "bucket_5m": bucket_5m, "df_5m": df_5m.copy()}

    if df_5m is None:
        return None, None, None, None

    tv_data = tv_future.result()
    raw_close = float(df_5m["Close"].iloc[-1])

    if tv_data and tv_data["spot"] > 0:
        spot = tv_data["spot"]
        basis = spot - raw_close
        if abs(basis) < spot * 0.05 and abs(basis) > 0:
            for c in ["Open", "High", "Low", "Close"]:
                df_5m[c] = df_5m[c] + basis

        ts = pd.Timestamp(bucket_5m)
        if ts in df_5m.index:
            df_5m.loc[ts, "Open"]  = tv_data["o5"]
            df_5m.loc[ts, "High"]  = max(float(df_5m.loc[ts, "High"]), tv_data["h5"])
            df_5m.loc[ts, "Low"]   = min(float(df_5m.loc[ts, "Low"]), tv_data["l5"])
            df_5m.loc[ts, "Close"] = spot
        elif ts > df_5m.index[-1]:
            vol_fill = float(df_5m["Volume"].iloc[-1])
            row = pd.DataFrame(
                [{"Open": tv_data["o5"], "High": tv_data["h5"], "Low": tv_data["l5"], "Close": spot, "Volume": vol_fill}],
                index=pd.DatetimeIndex([ts])
            )
            df_5m = pd.concat([df_5m, row]).sort_index()
    else:
        spot = raw_close

    df_15m = df_5m.resample("15min").agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
    }).dropna()

    df_1h = df_5m.resample("1h").agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
    }).dropna()

    return df_5m, df_15m, df_1h, spot

def compute_atr(df, period=14):
    hl = df["High"] - df["Low"]
    hc = np.abs(df["High"] - df["Close"].shift())
    lc = np.abs(df["Low"] - df["Close"].shift())
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    return float(tr.rolling(period).mean().bfill().iloc[-1])

def detect_swings(df, left=2, right=2):
    highs = df["High"].values.astype(float)
    lows  = df["Low"].values.astype(float)
    sw_h, sw_l = [], []
    n = len(df)
    for i in range(left, n - right):
        if highs[i] >= np.max(highs[i - left:i]) and highs[i] > np.max(highs[i + 1:i + right + 1]):
            sw_h.append({"idx": i, "ts": df.index[i], "price": float(highs[i])})
        if lows[i] <= np.min(lows[i - left:i]) and lows[i] < np.min(lows[i + 1:i + right + 1]):
            sw_l.append({"idx": i, "ts": df.index[i], "price": float(lows[i])})
    return sw_h, sw_l

# =====================================================================
# 5. MASTER SMC ENGINE (BOS/CHoCH/MSS · OTE · OB/BREAKER · EQH/EQL · IDM)
# =====================================================================
def compute_master_smc(df_5m, df_15m, df_1h, spot, dec=2):
    atr_15m = max(compute_atr(df_15m, 14), 1e-6)
    atr_5m  = max(compute_atr(df_5m, 14), 1e-6)

    sub_1h = df_1h.iloc[:-1] if len(df_1h) > 15 else df_1h
    sw1h_h, sw1h_l = detect_swings(sub_1h, left=2, right=2)

    dr_window = sub_1h.tail(36)
    dr_high = round(float(dr_window["High"].max()), dec)
    dr_low  = round(float(dr_window["Low"].min()), dec)
    dr_rng  = max(dr_high - dr_low, 1e-6)
    eq_50   = round(dr_low + dr_rng * 0.50, dec)
    pos_pct = round(((spot - dr_low) / dr_rng) * 100.0, 1)

    if pos_pct > 55.0:
        pd_zone = f"🔴 PREMIUM ({pos_pct:.0f}%)"
    elif pos_pct < 45.0:
        pd_zone = f"🟢 DISCOUNT ({pos_pct:.0f}%)"
    else:
        pd_zone = f"⚪ EQUILIBRIUM ({pos_pct:.0f}%)"

    bull_ote_hi = round(dr_high - dr_rng * 0.618, dec)
    bull_ote_lo = round(dr_high - dr_rng * 0.786, dec)
    bear_ote_lo = round(dr_low + dr_rng * 0.618, dec)
    bear_ote_hi = round(dr_low + dr_rng * 0.786, dec)

    ema20_1h = float(sub_1h["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
    ema50_1h = float(sub_1h["Close"].ewm(span=50, adjust=False).mean().iloc[-1])
    c1h      = float(sub_1h["Close"].iloc[-1])

    if len(sw1h_h) >= 2 and len(sw1h_l) >= 2:
        hh = sw1h_h[-1]["price"] > sw1h_h[-2]["price"]
        hl = sw1h_l[-1]["price"] > sw1h_l[-2]["price"]
        lh = sw1h_h[-1]["price"] < sw1h_h[-2]["price"]
        ll = sw1h_l[-1]["price"] < sw1h_l[-2]["price"]
        if (hh and hl) or (c1h > ema20_1h and ema20_1h > ema50_1h):
            h1_bias = "BULLISH"
        elif (lh and ll) or (c1h < ema20_1h and ema20_1h < ema50_1h):
            h1_bias = "BEARISH"
        else:
            h1_bias = "RANGING"
    else:
        h1_bias = "BULLISH" if c1h >= ema20_1h else "BEARISH"

    in_bull_ote = bull_ote_lo <= spot <= bull_ote_hi
    in_bear_ote = bear_ote_lo <= spot <= bear_ote_hi
    ote_status  = "🎯 Inside Bullish OTE (61.8–78.6%)" if in_bull_ote else ("🎯 Inside Bearish OTE (61.8–78.6%)" if in_bear_ote else "Outside OTE")

    # 5M BOS / CHoCH / MSS Detection
    sub_5m = df_5m.iloc[-65:-1]
    sw5_h, sw5_l = detect_swings(sub_5m, left=2, right=2)
    c0_close = float(sub_5m["Close"].iloc[-1])

    ltf_event      = "⚪ Internal Consolidation"
    ltf_bias       = "NEUTRAL"
    ltf_broke_up   = False
    ltf_broke_down = False

    if sw5_h and sw5_l:
        prev_sw_h = [x["price"] for x in sw5_h if x["idx"] <= len(sub_5m) - 3]
        prev_sw_l = [x["price"] for x in sw5_l if x["idx"] <= len(sub_5m) - 3]
        last_sh = prev_sw_h[-1] if prev_sw_h else sw5_h[-1]["price"]
        last_sl = prev_sw_l[-1] if prev_sw_l else sw5_l[-1]["price"]

        recent_3 = sub_5m["Close"].iloc[-3:]
        ltf_broke_up   = bool((c0_close > last_sh) and (float(sub_5m["Close"].iloc[-4]) <= last_sh or any(recent_3 > last_sh)))
        ltf_broke_down = bool((c0_close < last_sl) and (float(sub_5m["Close"].iloc[-4]) >= last_sl or any(recent_3 < last_sl)))

        if ltf_broke_up:
            ltf_bias  = "BULLISH"
            ltf_event = f"🟢 5M Bullish BOS/MSS (> {fmt(last_sh, dec)})" if h1_bias == "BULLISH" else f"⚡ 5M Bullish CHoCH (> {fmt(last_sh, dec)})"
        elif ltf_broke_down:
            ltf_bias  = "BEARISH"
            ltf_event = f"🔴 5M Bearish BOS/MSS (< {fmt(last_sl, dec)})" if h1_bias == "BEARISH" else f"⚡ 5M Bearish CHoCH (< {fmt(last_sl, dec)})"
        else:
            ltf_bias = "BULLISH" if c0_close > (last_sh + last_sl) / 2.0 else "BEARISH"

    # 15M Unmitigated Order Blocks & Breaker Blocks
    sub_15 = df_15m.iloc[-60:-1]
    bull_obs, bear_obs = [], []
    bull_breakers, bear_breakers = [], []

    for i in range(2, len(sub_15) - 2):
        o = float(sub_15["Open"].iloc[i])
        h = float(sub_15["High"].iloc[i])
        l = float(sub_15["Low"].iloc[i])
        c = float(sub_15["Close"].iloc[i])
        nxt_body = float(sub_15["Close"].iloc[i + 1] - sub_15["Open"].iloc[i + 1])
        future_bars = sub_15.iloc[i + 2:]

        if c < o and nxt_body > (atr_15m * 0.90):
            broken_below = any(future_bars["Close"] < l)
            if not broken_below and spot >= l:
                bull_obs.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i]})
            elif broken_below and spot < l:
                bear_breakers.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i]})

        if c > o and (-nxt_body) > (atr_15m * 0.90):
            broken_above = any(future_bars["Close"] > h)
            if not broken_above and spot <= h:
                bear_obs.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i]})
            elif broken_above and spot > h:
                bull_breakers.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i]})

    nearest_bull_ob = min(bull_obs, key=lambda z: abs(spot - z["top"])) if bull_obs else None
    nearest_bear_ob = min(bear_obs, key=lambda z: abs(z["bot"] - spot)) if bear_obs else None
    nearest_bull_bb = min(bull_breakers, key=lambda z: abs(spot - z["top"])) if bull_breakers else None
    nearest_bear_bb = min(bear_breakers, key=lambda z: abs(z["bot"] - spot)) if bear_breakers else None

    rec6_lo = float(df_5m.iloc[-7:-1]["Low"].min())
    rec6_hi = float(df_5m.iloc[-7:-1]["High"].max())

    def _tapped_bull(z):
        return bool(z and rec6_lo <= (z["top"] + atr_5m * 0.45) and c0_close >= z["bot"])

    def _tapped_bear(z):
        return bool(z and rec6_hi >= (z["bot"] - atr_5m * 0.45) and c0_close <= z["top"])

    tapped_bull_poi = _tapped_bull(nearest_bull_ob) or _tapped_bull(nearest_bull_bb)
    tapped_bear_poi = _tapped_bear(nearest_bear_ob) or _tapped_bear(nearest_bear_bb)

    # EQH / EQL & Inducement (IDM)
    sw15_h, sw15_l = detect_swings(sub_15, left=2, right=2)
    eq_tol = atr_15m * 0.25
    eqh_lvl, eql_lvl = None, None
    for i in range(len(sw15_h) - 1, 0, -1):
        for j in range(i - 1, -1, -1):
            if abs(sw15_h[i]["price"] - sw15_h[j]["price"]) <= eq_tol and sw15_h[i]["price"] > spot:
                eqh_lvl = round((sw15_h[i]["price"] + sw15_h[j]["price"]) / 2.0, dec)
                break
        if eqh_lvl:
            break
    for i in range(len(sw15_l) - 1, 0, -1):
        for j in range(i - 1, -1, -1):
            if abs(sw15_l[i]["price"] - sw15_l[j]["price"]) <= eq_tol and sw15_l[i]["price"] < spot:
                eql_lvl = round((sw15_l[i]["price"] + sw15_l[j]["price"]) / 2.0, dec)
                break
        if eql_lvl:
            break

    idm_above = min([x["price"] for x in sw5_h if x["price"] > spot], default=None)
    idm_below = max([x["price"] for x in sw5_l if x["price"] < spot], default=None)

    smc_score = (1 if h1_bias == "BULLISH" else (-1 if h1_bias == "BEARISH" else 0)) + \
                (1 if ltf_bias == "BULLISH" else (-1 if ltf_bias == "BEARISH" else 0))

    return {
        "h1_bias": h1_bias,
        "ltf_bias": ltf_bias,
        "ltf_event": ltf_event,
        "ltf_broke_up": ltf_broke_up,
        "ltf_broke_down": ltf_broke_down,
        "dr_high": dr_high,
        "dr_low": dr_low,
        "eq_50": eq_50,
        "pos_pct": pos_pct,
        "pd_zone": pd_zone,
        "in_bull_ote": in_bull_ote,
        "in_bear_ote": in_bear_ote,
        "ote_status": ote_status,
        "bull_ob": nearest_bull_ob,
        "bear_ob": nearest_bear_ob,
        "bull_bb": nearest_bull_bb,
        "bear_bb": nearest_bear_bb,
        "tapped_bull_poi": tapped_bull_poi,
        "tapped_bear_poi": tapped_bear_poi,
        "eqh": eqh_lvl,
        "eql": eql_lvl,
        "idm_above": round(idm_above, dec) if idm_above else None,
        "idm_below": round(idm_below, dec) if idm_below else None,
        "score": smc_score
    }

# =====================================================================
# 6. MASTER ICT ENGINE (SMT · PO3/MIDNIGHT OPEN · FVG/IFVG · DOL/SWEEP)
# =====================================================================
def fetch_live_smt_divergence(pair_key, df_5m):
    cached = smt_cache.get(pair_key)
    if cached and (time.time() - cached["ts"]) < 90:
        return cached["data"]

    info = ASSETS[pair_key]
    corr_df = None
    inverse_corr = False
    corr_label = info["smt_pair_name"]

    if info["is_crypto"]:
        corr_df = fetch_crypto_5m_ohlc("ETH-USD", "ETHUSDT", 120)
    else:
        try:
            raw_si = yf.Ticker("SI=F").history(period="2d", interval="5m", auto_adjust=False)
            corr_df = sanitize_df(raw_si, min_bars=25)
        except Exception:
            corr_df = None
        if corr_df is None:
            try:
                raw_dxy = yf.Ticker("DX-Y.NYB").history(period="2d", interval="5m", auto_adjust=False)
                corr_df = sanitize_df(raw_dxy, min_bars=25)
                inverse_corr = True
                corr_label = "DXY (Inverse)"
            except Exception:
                corr_df = None

    res = {"status": f"⚪ No SMT vs {corr_label}", "bias": 0, "pair": corr_label}
    if corr_df is not None:
        a_sub = df_5m[["High", "Low"]].tail(40).copy()
        b_sub = corr_df[["High", "Low"]].tail(60).copy()
        joined = a_sub.join(b_sub, how="inner", lsuffix="_a", rsuffix="_b")

        if len(joined) >= 16:
            mid = len(joined) // 2
            p1, p2 = joined.iloc[:mid], joined.iloc[mid:]

            a_hi1, a_hi2 = float(p1["High_a"].max()), float(p2["High_a"].max())
            a_lo1, a_lo2 = float(p1["Low_a"].min()),  float(p2["Low_a"].min())
            b_hi1, b_hi2 = float(p1["High_b"].max()), float(p2["High_b"].max())
            b_lo1, b_lo2 = float(p1["Low_b"].min()),  float(p2["Low_b"].min())

            if not inverse_corr:
                if a_lo2 < a_lo1 and b_lo2 > b_lo1:
                    res = {"status": f"🟢 BULLISH SMT vs {corr_label}", "bias": +1, "pair": corr_label}
                elif a_hi2 > a_hi1 and b_hi2 < b_hi1:
                    res = {"status": f"🔴 BEARISH SMT vs {corr_label}", "bias": -1, "pair": corr_label}
                elif a_lo2 > a_lo1 and b_lo2 < b_lo1:
                    res = {"status": f"🟢 BULLISH SMT ({corr_label} Swept Low)", "bias": +1, "pair": corr_label}
                elif a_hi2 < a_hi1 and b_hi2 > b_hi1:
                    res = {"status": f"🔴 BEARISH SMT ({corr_label} Swept High)", "bias": -1, "pair": corr_label}
            else:
                if a_lo2 < a_lo1 and b_hi2 < b_hi1:
                    res = {"status": "🟢 BULLISH SMT vs DXY", "bias": +1, "pair": corr_label}
                elif a_hi2 > a_hi1 and b_lo2 > b_lo1:
                    res = {"status": "🔴 BEARISH SMT vs DXY", "bias": -1, "pair": corr_label}

    smt_cache[pair_key] = {"ts": time.time(), "data": res}
    return res

def compute_master_ict(df_5m, df_15m, spot, dec=2, is_crypto=False, smt_data=None, smc_data=None):
    atr_5m  = max(compute_atr(df_5m, 14), 1e-6)
    kz_info = get_ict_killzone_and_macro(is_crypto)

    df_ny = df_5m.copy()
    try:
        ny_idx = df_ny.index.tz_convert(ZoneInfo("America/New_York"))
    except Exception:
        ny_idx = df_ny.index - timedelta(hours=5)

    df_ny["ny_date"] = ny_idx.date
    df_ny["ny_hr"]   = ny_idx.hour + ny_idx.minute / 60.0

    today_ny = df_ny["ny_date"].iloc[-1]
    u_dates  = sorted(pd.unique(df_ny["ny_date"]))
    prev_ny  = [d for d in u_dates if d < today_ny][-1] if len(u_dates) >= 2 else today_ny

    today_bars = df_ny[df_ny["ny_date"] == today_ny]
    prev_bars  = df_ny[df_ny["ny_date"] == prev_ny]

    midnight_open = round(float(today_bars["Open"].iloc[0]), dec) if not today_bars.empty else round(spot, dec)
    pdh = round(float(prev_bars["High"].max()), dec) if not prev_bars.empty else round(float(df_ny["High"].max()), dec)
    pdl = round(float(prev_bars["Low"].min()), dec)  if not prev_bars.empty else round(float(df_ny["Low"].min()), dec)

    asian_bars = prev_bars[prev_bars["ny_hr"] >= 20.0]
    if asian_bars.empty:
        asian_bars = today_bars[today_bars["ny_hr"] < 2.0]
    asia_h = round(float(asian_bars["High"].max()), dec) if not asian_bars.empty else pdh
    asia_l = round(float(asian_bars["Low"].min()), dec)  if not asian_bars.empty else pdl

    lon_bars = today_bars[(today_bars["ny_hr"] >= 2.0) & (today_bars["ny_hr"] < 5.0)]
    if lon_bars.empty:
        lon_bars = prev_bars[(prev_bars["ny_hr"] >= 2.0) & (prev_bars["ny_hr"] < 5.0)]
    lon_h = round(float(lon_bars["High"].max()), dec) if not lon_bars.empty else pdh
    lon_l = round(float(lon_bars["Low"].min()), dec)  if not lon_bars.empty else pdl

    today_hi = float(today_bars["High"].max()) if not today_bars.empty else spot
    today_lo = float(today_bars["Low"].min())  if not today_bars.empty else spot

    if asia_l <= spot <= asia_h and today_hi <= asia_h * 1.001 and today_lo >= asia_l * 0.999:
        po3_phase = "📦 ACCUMULATION (Asian Range)"
    elif (today_lo < asia_l and spot > midnight_open) or (today_hi > asia_h and spot < midnight_open):
        po3_phase = "🎭 JUDAS SWING -> DISTRIBUTION"
    elif (spot < midnight_open and today_lo < asia_l) or (spot > midnight_open and today_hi > asia_h):
        po3_phase = "🚀 EXPANSION / DISTRIBUTION"
    else:
        po3_phase = "🎭 MANIPULATION ZONE"

    mo_pos = "🟢 Above Midnight Open" if spot >= midnight_open else "🔴 Below Midnight Open"

    sub_5   = df_5m.iloc[-55:-1]
    min_gap = atr_5m * 0.18
    bull_fvgs, bear_fvgs   = [], []
    bull_ifvgs, bear_ifvgs = [], []

    for i in range(2, len(sub_5)):
        h_prev2 = float(sub_5["High"].iloc[i - 2])
        l_prev2 = float(sub_5["Low"].iloc[i - 2])
        h_curr  = float(sub_5["High"].iloc[i])
        l_curr  = float(sub_5["Low"].iloc[i])
        after   = sub_5.iloc[i + 1:]
        bars_ago = (len(sub_5) - 1) - i

        if (l_curr - h_prev2) >= min_gap:
            g_bot, g_top = round(h_prev2, dec), round(l_curr, dec)
            g_ce = round((g_bot + g_top) / 2.0, dec)
            disrespected = any(after["Close"] < g_bot) if not after.empty else False
            if not disrespected and spot >= g_bot:
                bull_fvgs.append({"bot": g_bot, "top": g_top, "ce": g_ce, "bars_ago": bars_ago})
            elif disrespected and spot <= g_top:
                bear_ifvgs.append({"bot": g_bot, "top": g_top, "ce": g_ce, "bars_ago": bars_ago})

        if (l_prev2 - h_curr) >= min_gap:
            g_bot, g_top = round(h_curr, dec), round(l_prev2, dec)
            g_ce = round((g_bot + g_top) / 2.0, dec)
            disrespected = any(after["Close"] > g_top) if not after.empty else False
            if not disrespected and spot <= g_top:
                bear_fvgs.append({"bot": g_bot, "top": g_top, "ce": g_ce, "bars_ago": bars_ago})
            elif disrespected and spot >= g_bot:
                bull_ifvgs.append({"bot": g_bot, "top": g_top, "ce": g_ce, "bars_ago": bars_ago})

    near_bull_fvg  = min(bull_fvgs, key=lambda g: abs(spot - g["ce"])) if bull_fvgs else None
    near_bear_fvg  = min(bear_fvgs, key=lambda g: abs(g["ce"] - spot)) if bear_fvgs else None
    near_bull_ifvg = min(bull_ifvgs, key=lambda g: abs(spot - g["ce"])) if bull_ifvgs else None
    near_bear_ifvg = min(bear_ifvgs, key=lambda g: abs(g["ce"] - spot)) if bear_ifvgs else None

    bull_fvg_fresh  = bool(any(g["bars_ago"] <= 4 for g in bull_fvgs))
    bear_fvg_fresh  = bool(any(g["bars_ago"] <= 4 for g in bear_fvgs))
    bull_ifvg_fresh = bool(near_bull_ifvg and (spot - near_bull_ifvg["top"]) <= atr_5m * 2.5)
    bear_ifvg_fresh = bool(near_bear_ifvg and (near_bear_ifvg["bot"] - spot) <= atr_5m * 2.5)

    bsl_pools = [("PDH", pdh), ("Asia H", asia_h), ("London H", lon_h)]
    ssl_pools = [("PDL", pdl), ("Asia L", asia_l), ("London L", lon_l)]
    if smc_data:
        if smc_data.get("eqh"):
            bsl_pools.append(("EQH", smc_data["eqh"]))
        if smc_data.get("eql"):
            ssl_pools.append(("EQL", smc_data["eql"]))

    above_bsl   = [p for p in bsl_pools if p[1] > spot]
    below_ssl   = [p for p in ssl_pools if p[1] < spot]
    nearest_bsl = min(above_bsl, key=lambda p: p[1] - spot) if above_bsl else ("PDH", pdh)
    nearest_ssl = min(below_ssl, key=lambda p: spot - p[1]) if below_ssl else ("PDL", pdl)

    recent_8 = df_5m.iloc[-9:-1]
    rec_hi = float(recent_8["High"].max())
    rec_lo = float(recent_8["Low"].min())
    rec_cl = float(recent_8["Close"].iloc[-1])

    sweep_event = "None"
    sweep_bias  = 0
    for name, lvl in ssl_pools:
        if rec_lo < lvl and rec_cl > lvl:
            sweep_event = f"🟢 SSL Turtle Soup ({name} @ {fmt(lvl, dec)})"
            sweep_bias  = +1
            break
    if sweep_bias == 0:
        for name, lvl in bsl_pools:
            if rec_hi > lvl and rec_cl < lvl:
                sweep_event = f"🔴 BSL Turtle Soup ({name} @ {fmt(lvl, dec)})"
                sweep_bias  = -1
                break

    ict_score = sweep_bias + (smt_data["bias"] if smt_data else 0) + (1 if bull_ifvg_fresh else 0) - (1 if bear_ifvg_fresh else 0)

    return {
        "kz": kz_info,
        "midnight_open": midnight_open,
        "mo_pos": mo_pos,
        "asia_h": asia_h,
        "asia_l": asia_l,
        "lon_h": lon_h,
        "lon_l": lon_l,
        "pdh": pdh,
        "pdl": pdl,
        "po3_phase": po3_phase,
        "bull_fvg": near_bull_fvg,
        "bear_fvg": near_bear_fvg,
        "bull_ifvg": near_bull_ifvg,
        "bear_ifvg": near_bear_ifvg,
        "bull_fvg_fresh": bull_fvg_fresh,
        "bear_fvg_fresh": bear_fvg_fresh,
        "bull_ifvg_fresh": bull_ifvg_fresh,
        "bear_ifvg_fresh": bear_ifvg_fresh,
        "nearest_bsl": nearest_bsl,
        "nearest_ssl": nearest_ssl,
        "sweep_event": sweep_event,
        "sweep_bias": sweep_bias,
        "smt": smt_data or {"status": "⚪ N/A", "bias": 0},
        "score": ict_score
    }

# =====================================================================
# 7. QUANT ENGINES (HURST REGIME · AMT VALUE AREA · OPTIONS · MACRO/OI)
# =====================================================================
def compute_regime_metrics(df_5m):
    closes = df_5m["Close"].tail(96).values.astype(float)
    if len(closes) < 40:
        return {"hurst": 0.50, "vr": 1.00, "regime": "NEUTRAL / CHOP", "mode": "CHOP"}

    log_p = np.log(closes)
    lags = [2, 4, 8, 12, 16]
    stds = [max(float(np.std(log_p[l:] - log_p[:-l])), 1e-9) for l in lags]
    slope = float(np.polyfit(np.log(lags), np.log(stds), 1)[0])
    hurst = round(float(np.clip(slope, 0.15, 0.85)), 3)

    r1 = np.diff(log_p)
    r4 = log_p[4:] - log_p[:-4]
    vr = round(float(np.var(r4) / max(4.0 * np.var(r1), 1e-12)), 2)

    if hurst >= 0.54 and vr >= 1.08:
        regime, mode = "🔥 TRENDING (Momentum)", "TRENDING"
    elif hurst <= 0.46 and vr <= 0.92:
        regime, mode = "🧲 MEAN-REVERTING (Fade/Range)", "MEAN_REVERTING"
    else:
        regime, mode = "⚪ NEUTRAL / CHOP", "CHOP"

    return {"hurst": hurst, "vr": vr, "regime": regime, "mode": mode}

def compute_amt_value_area(df_5m, decimals=2):
    session_df = df_5m.tail(144).copy()
    tp = (session_df["High"] + session_df["Low"] + session_df["Close"]) / 3.0

    if session_df["Volume"].sum() > 0:
        weights = session_df["Volume"].replace(0, session_df["Volume"].mean() * 0.1).values.astype(float)
    else:
        weights = np.maximum((session_df["High"] - session_df["Low"]).values.astype(float), 1e-6)

    vwap = round(float(np.sum(tp.values * weights) / max(np.sum(weights), 1e-9)), decimals)
    lo_p, hi_p = float(session_df["Low"].min()), float(session_df["High"].max())
    if hi_p <= lo_p:
        return {"vwap": vwap, "vah": vwap, "poc": vwap, "val": vwap, "state": "INSIDE_VA", "state_label": "Inside Value"}

    n_bins = 32
    edges = np.linspace(lo_p, hi_p, n_bins + 1)
    centers = (edges[:-1] + edges[1:]) / 2.0
    hist, _ = np.histogram(tp.values, bins=edges, weights=weights)

    poc_idx = int(np.argmax(hist))
    poc = round(float(centers[poc_idx]), decimals)

    target_w = float(np.sum(hist)) * 0.70
    acc_w = float(hist[poc_idx])
    left_i, right_i = poc_idx, poc_idx
    while acc_w < target_w and (left_i > 0 or right_i < n_bins - 1):
        lv = hist[left_i - 1] if left_i > 0 else -1.0
        rv = hist[right_i + 1] if right_i < n_bins - 1 else -1.0
        if rv >= lv and right_i < n_bins - 1:
            right_i += 1
            acc_w += float(hist[right_i])
        elif left_i > 0:
            left_i -= 1
            acc_w += float(hist[left_i])
        else:
            break

    vah = round(float(centers[right_i]), decimals)
    val = round(float(centers[left_i]), decimals)

    last3 = df_5m.iloc[-4:-1]
    c_prev = df_5m.iloc[-2]
    c_close, c_high, c_low = float(c_prev["Close"]), float(c_prev["High"]), float(c_prev["Low"])

    if all(last3["Close"] > vah):
        state, state_label = "ACCEPT_ABOVE", "🟢 Acceptance Above VAH"
    elif all(last3["Close"] < val):
        state, state_label = "ACCEPT_BELOW", "🔴 Acceptance Below VAL"
    elif c_high > vah and c_close < vah:
        state, state_label = "REJECT_VAH", "🔴 Failed Auction at VAH"
    elif c_low < val and c_close > val:
        state, state_label = "REJECT_VAL", "🟢 Failed Auction at VAL"
    else:
        state, state_label = "INSIDE_VA", "⚪ Rotating Inside VA"

    return {"vwap": vwap, "vah": vah, "poc": poc, "val": val, "state": state, "state_label": state_label}

def fetch_btc_microstructure(df_5m_btc):
    now_ts = time.time()
    if btc_micro_cache["data"] and (now_ts - btc_micro_cache["ts"]) < 45:
        return btc_micro_cache["data"]

    cb_spot, perp_px, funding_pct, oi_change_pct = None, None, 0.0, 0.0
    try:
        r = HTTP_SESSION.get("https://api.exchange.coinbase.com/products/BTC-USD/ticker", timeout=3.0).json()
        cb_spot = float(r.get("price", 0))
    except Exception:
        pass

    try:
        tk = HTTP_SESSION.get("https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP", timeout=3.0).json()
        if tk.get("data"):
            perp_px = float(tk["data"][0]["last"])
        fr = HTTP_SESSION.get("https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP", timeout=3.0).json()
        if fr.get("data"):
            funding_pct = round(float(fr["data"][0]["fundingRate"]) * 100.0, 4)
        oi_hist = HTTP_SESSION.get("https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume?ccy=BTC&period=5m", timeout=3.5).json()
        if oi_hist.get("data") and len(oi_hist["data"]) >= 6:
            oi_now, oi_prev = float(oi_hist["data"][0][1]), float(oi_hist["data"][5][1])
            if oi_prev > 0:
                oi_change_pct = round(((oi_now - oi_prev) / oi_prev) * 100.0, 2)
    except Exception:
        pass

    if perp_px is None:
        try:
            pr = HTTP_SESSION.get("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT", timeout=3.0).json()
            perp_px = float(pr.get("markPrice", 0))
            funding_pct = round(float(pr.get("lastFundingRate", 0)) * 100.0, 4)
        except Exception:
            pass

    cb_premium_usd = round(cb_spot - perp_px, 2) if (cb_spot and perp_px) else 0.0
    price_chg_25m  = float(df_5m_btc["Close"].iloc[-1] - df_5m_btc["Close"].iloc[-6]) if len(df_5m_btc) >= 6 else 0.0

    if price_chg_25m > 0 and oi_change_pct >= 0.15:
        oi_matrix, oi_bias = "🟢 Fresh Longs", +1
    elif price_chg_25m > 0 and oi_change_pct <= -0.15:
        oi_matrix, oi_bias = "🟡 Short Covering", 0
    elif price_chg_25m < 0 and oi_change_pct >= 0.15:
        oi_matrix, oi_bias = "🔴 Fresh Shorts", -1
    elif price_chg_25m < 0 and oi_change_pct <= -0.15:
        oi_matrix, oi_bias = "🟡 Long Flush", 0
    else:
        oi_matrix, oi_bias = "⚪ Neutral OI", 0

    cb_bias = +1 if cb_premium_usd >= 15.0 else (-1 if cb_premium_usd <= -15.0 else 0)
    data = {
        "cb_premium_usd": cb_premium_usd,
        "funding_pct": funding_pct,
        "oi_change_pct": oi_change_pct,
        "oi_matrix": oi_matrix,
        "score": oi_bias + cb_bias
    }
    btc_micro_cache["ts"] = now_ts
    btc_micro_cache["data"] = data
    return data

def fetch_btc_deribit_options(live_spot):
    cached = options_cache.get("BTC/USD")
    if cached and (time.time() - cached["ts"]) < 300:
        return cached["data"]
    try:
        r = HTTP_SESSION.get(
            "https://www.deribit.com/api/v2/public/get_book_summary_by_currency",
            params={"currency": "BTC", "kind": "option"},
            timeout=5.0
        ).json()
        call_oi, put_oi = {}, {}
        tot_call, tot_put = 0.0, 0.0

        for it in r.get("result", []):
            parts = it.get("instrument_name", "").split("-")
            oi = float(it.get("open_interest", 0.0))
            if len(parts) != 4 or oi <= 0:
                continue
            try:
                strike = float(parts[2])
            except Exception:
                continue
            if parts[3] == "C":
                tot_call += oi
                if live_spot < strike <= live_spot * 1.15:
                    call_oi[strike] = call_oi.get(strike, 0.0) + oi
            elif parts[3] == "P":
                tot_put += oi
                if live_spot * 0.85 <= strike < live_spot:
                    put_oi[strike] = put_oi.get(strike, 0.0) + oi

        call_wall = max(call_oi, key=call_oi.get) if call_oi else round(live_spot * 1.03, 0)
        put_wall  = max(put_oi, key=put_oi.get) if put_oi else round(live_spot * 0.97, 0)
        pcr = round(tot_put / max(tot_call, 1.0), 2)
        gamma = "🟢 +Gamma Lean" if pcr < 0.70 else "🔴 -Gamma Risk"

        res = {"source": "Deribit", "call_wall": round(call_wall, 2), "put_wall": round(put_wall, 2), "pcr": pcr, "gamma_regime": gamma, "ok": True}
        options_cache["BTC/USD"] = {"ts": time.time(), "data": res}
        return res
    except Exception:
        return {"source": "Deribit N/A", "call_wall": None, "put_wall": None, "pcr": 0.0, "gamma_regime": "N/A", "ok": False}

def fetch_gold_gld_options(live_gold_spot):
    cached = options_cache.get("XAU/USD")
    if cached and (time.time() - cached["ts"]) < 600:
        return cached["data"]
    try:
        gld = yf.Ticker("GLD")
        hist = gld.history(period="2d", interval="1h")
        if hist.empty or not gld.options:
            raise ValueError("No GLD options")
        gld_spot = float(hist["Close"].iloc[-1])
        scale = live_gold_spot / max(gld_spot, 1e-6)
        exp = gld.options[0]
        chain = gld.option_chain(exp)
        calls = chain.calls.dropna(subset=["strike", "openInterest"])
        puts  = chain.puts.dropna(subset=["strike", "openInterest"])
        pcr = round(float(puts["openInterest"].sum()) / max(float(calls["openInterest"].sum()), 1.0), 2)

        abv = calls[(calls["strike"] >= gld_spot) & (calls["strike"] <= gld_spot * 1.08)]
        blw = puts[(puts["strike"] <= gld_spot) & (puts["strike"] >= gld_spot * 0.92)]
        call_wall = round(float(abv.loc[abv["openInterest"].idxmax(), "strike"]) * scale, 2) if not abv.empty else round(live_gold_spot * 1.02, 2)
        put_wall  = round(float(blw.loc[blw["openInterest"].idxmax(), "strike"]) * scale, 2) if not blw.empty else round(live_gold_spot * 0.98, 2)
        gamma = "🟢 +Gamma Lean" if pcr < 0.75 else "🔴 -Gamma Risk"

        res = {"source": f"GLD ({exp})", "call_wall": call_wall, "put_wall": put_wall, "pcr": pcr, "gamma_regime": gamma, "ok": True}
        options_cache["XAU/USD"] = {"ts": time.time(), "data": res}
        return res
    except Exception:
        return {"source": "GLD N/A", "call_wall": None, "put_wall": None, "pcr": 0.0, "gamma_regime": "N/A", "ok": False}

def fetch_gold_macro_lead_lag(live_gold_spot):
    now_ts = time.time()
    if macro_cache["data"] and (now_ts - macro_cache["ts"]) < 120:
        return macro_cache["data"]

    def _pct_move(sym):
        try:
            df = yf.Ticker(sym).history(period="2d", interval="15m")
            if df is not None and len(df) >= 5:
                c_now, c_1h = float(df["Close"].iloc[-1]), float(df["Close"].iloc[-5])
                return c_now, round(((c_now - c_1h) / max(abs(c_1h), 1e-9)) * 100.0, 3)
        except Exception:
            pass
        return None, 0.0

    f_tnx = EXECUTOR.submit(_pct_move, "^TNX")
    f_dxy = EXECUTOR.submit(_pct_move, "DX-Y.NYB")
    f_jpy = EXECUTOR.submit(_pct_move, "USDJPY=X")
    f_gcf = EXECUTOR.submit(_pct_move, "GC=F")

    _, tnx_chg = f_tnx.result()
    _, dxy_chg = f_dxy.result()
    _, jpy_chg = f_jpy.result()
    gcf_px, _  = f_gcf.result()

    score = 0
    score += 1 if tnx_chg <= -0.15 else (-1 if tnx_chg >= 0.15 else 0)
    score += 1 if dxy_chg <= -0.05 else (-1 if dxy_chg >= 0.05 else 0)
    score += 1 if jpy_chg <= -0.06 else (-1 if jpy_chg >= 0.06 else 0)

    efp_basis = round(gcf_px - live_gold_spot, 2) if (gcf_px and live_gold_spot) else 0.0
    label = f"🟢 Bullish Tailwind ({score:+d}/3)" if score >= 2 else (f"🔴 Bearish Headwind ({score:+d}/3)" if score <= -2 else f"⚪ Mixed ({score:+d}/3)")

    data = {"tnx_chg": tnx_chg, "dxy_chg": dxy_chg, "jpy_chg": jpy_chg, "efp_basis": efp_basis, "score": score, "label": label}
    macro_cache["ts"] = now_ts
    macro_cache["data"] = data
    return data

# =====================================================================
# 8. 3-MODE SIGNAL ENGINE: SMC ONLY | ICT ONLY | SMC + ICT CONFLUENCE
# =====================================================================
def calc_lot_size(pair_key, sl_dist):
    info = ASSETS[pair_key]
    if sl_dist < info["min_sl_dist"] or sl_dist > info["max_sl_dist"]:
        return None, 0.0
    eff_sl = sl_dist + info["spread_cost"]
    loss_per_lot = eff_sl * (100.0 if not info["is_crypto"] else 1.0)
    raw_lot = RISK_PER_TRADE_USD / max(loss_per_lot, 1e-9)
    lot = max(info["min_lot"], min(round(raw_lot, 2), info["max_lot"]))
    actual_risk = round(lot * loss_per_lot, 2)
    if actual_risk > (RISK_PER_TRADE_USD + 2.0):
        lot = round(lot - 0.01, 2)
        if lot < info["min_lot"]:
            return None, actual_risk
        actual_risk = round(lot * loss_per_lot, 2)
    return lot, actual_risk

def build_full_master_snapshot(pair_key):
    info = ASSETS[pair_key]
    df_5m, df_15m, df_1h, spot = get_synced_ohlc(pair_key)
    if df_5m is None or spot is None:
        return None

    dec = info["decimals"]
    f_smt = EXECUTOR.submit(fetch_live_smt_divergence, pair_key, df_5m)
    if info["is_crypto"]:
        f_opt   = EXECUTOR.submit(fetch_btc_deribit_options, spot)
        f_extra = EXECUTOR.submit(fetch_btc_microstructure, df_5m)
    else:
        f_opt   = EXECUTOR.submit(fetch_gold_gld_options, spot)
        f_extra = EXECUTOR.submit(fetch_gold_macro_lead_lag, spot)

    regime = compute_regime_metrics(df_5m)
    amt    = compute_amt_value_area(df_5m, dec)
    smc    = compute_master_smc(df_5m, df_15m, df_1h, spot, dec)
    smt    = f_smt.result()
    ict    = compute_master_ict(df_5m, df_15m, spot, dec, info["is_crypto"], smt, smc)
    atr_5m = max(compute_atr(df_5m, 14), info["min_sl_dist"] * 0.35)

    return {
        "pair_key": pair_key,
        "info": info,
        "df_5m": df_5m,
        "df_15m": df_15m,
        "df_1h": df_1h,
        "spot": spot,
        "atr_5m": atr_5m,
        "regime": regime,
        "amt": amt,
        "smc": smc,
        "ict": ict,
        "options": f_opt.result(),
        "extra": f_extra.result()
    }

def evaluate_master_smc_ict_signal(snap):
    """
    3-Mode Master Signal Engine:
    - Mode 1 (SMC ONLY):  SMC Trigger (15M OB/Breaker/OTE/Discount-Premium) + SMC Confirm (5M BOS/MSS)
    - Mode 2 (ICT ONLY):  ICT Trigger (Turtle Soup Sweep / SMT / PO3 Midnight Open) + ICT Confirm (5M FVG/IFVG)
    - Mode 3 (SMC + ICT): Dono ek saath align hon (ya cross-confluence ho) -> A++ Priority Signal
    """
    info  = snap["info"]
    dec   = info["decimals"]
    df_5m = snap["df_5m"]
    spot  = snap["spot"]
    atr   = snap["atr_5m"]
    smc   = snap["smc"]
    ict   = snap["ict"]
    reg   = snap["regime"]
    amt   = snap["amt"]
    opt   = snap["options"]
    extra = snap["extra"]

    # 1. Killzone / Active Session & High-Impact News Guard
    if not ict["kz"]["active"]:
        return None
    news_ok, _ = is_usd_news_clear()
    if not news_ok:
        return None

    # 2. Strict 1H Trend Alignment (Zero Counter-Trend)
    h1_bias = smc["h1_bias"]
    if h1_bias not in ("BULLISH", "BEARISH"):
        return None

    # 3. Displacement Candle Check (Blocks weak absorption candles)
    c0 = df_5m.iloc[-2]
    o0, h0, l0, cl0 = float(c0["Open"]), float(c0["High"]), float(c0["Low"]), float(c0["Close"])
    rng0      = max(h0 - l0, 1e-9)
    body_r    = abs(cl0 - o0) / rng0
    close_pos = (cl0 - l0) / rng0
    if body_r < 0.45 or rng0 > (atr * 2.3):
        return None

    smc_triggers, smc_confirms = [], []
    ict_triggers, ict_confirms = [], []
    direction, sl_price = None, None

    # ==================== BUY SIDE (1H BULLISH) ====================
    if h1_bias == "BULLISH" and cl0 > o0 and close_pos >= 0.60:
        if smc["pos_pct"] > 78.0 and amt["state"] != "ACCEPT_ABOVE":
            return None  # Extreme Premium skip
        if extra["score"] < 0:
            return None  # Macro / OI flow opposite skip

        # --- SMC Engine ---
        if smc["tapped_bull_poi"]:
            smc_triggers.append("SMC: 15M Bullish OB / Breaker Tap")
        if smc["in_bull_ote"]:
            smc_triggers.append("SMC: Inside Bullish OTE (61.8–78.6%)")
        if smc["pos_pct"] <= 48.0 and amt["state"] in ("REJECT_VAL", "ACCEPT_ABOVE"):
            smc_triggers.append(f"SMC: Discount Zone + {amt['state_label']}")

        if smc["ltf_broke_up"]:
            smc_confirms.append(f"SMC: {smc['ltf_event']}")

        # --- ICT Engine ---
        if ict["sweep_bias"] == +1:
            ict_triggers.append(f"ICT: {ict['sweep_event']}")
        if ict["smt"]["bias"] == +1:
            ict_triggers.append(f"ICT: {ict['smt']['status']}")
        if spot > ict["midnight_open"] and "DISTRIBUTION" in ict["po3_phase"]:
            ict_triggers.append("ICT: PO3 Distribution Above Midnight Open")

        if ict["bull_fvg_fresh"]:
            ict_confirms.append("ICT: Fresh 5M Bullish FVG (BISI)")
        if ict["bull_ifvg_fresh"]:
            ict_confirms.append("ICT: 5M Bullish Inverse FVG (IFVG)")

        direction = "BUY"
        sl_price  = round(float(df_5m.iloc[-8:-1]["Low"].min()) - (atr * 0.25), dec)

    # ==================== SELL SIDE (1H BEARISH) ====================
    elif h1_bias == "BEARISH" and cl0 < o0 and close_pos <= 0.40:
        if smc["pos_pct"] < 22.0 and amt["state"] != "ACCEPT_BELOW":
            return None  # Extreme Discount skip
        if extra["score"] > 0:
            return None  # Macro / OI flow opposite skip

        # --- SMC Engine ---
        if smc["tapped_bear_poi"]:
            smc_triggers.append("SMC: 15M Bearish OB / Breaker Tap")
        if smc["in_bear_ote"]:
            smc_triggers.append("SMC: Inside Bearish OTE (61.8–78.6%)")
        if smc["pos_pct"] >= 52.0 and amt["state"] in ("REJECT_VAH", "ACCEPT_BELOW"):
            smc_triggers.append(f"SMC: Premium Zone + {amt['state_label']}")

        if smc["ltf_broke_down"]:
            smc_confirms.append(f"SMC: {smc['ltf_event']}")

        # --- ICT Engine ---
        if ict["sweep_bias"] == -1:
            ict_triggers.append(f"ICT: {ict['sweep_event']}")
        if ict["smt"]["bias"] == -1:
            ict_triggers.append(f"ICT: {ict['smt']['status']}")
        if spot < ict["midnight_open"] and "DISTRIBUTION" in ict["po3_phase"]:
            ict_triggers.append("ICT: PO3 Distribution Below Midnight Open")

        if ict["bear_fvg_fresh"]:
            ict_confirms.append("ICT: Fresh 5M Bearish FVG (SIBI)")
        if ict["bear_ifvg_fresh"]:
            ict_confirms.append("ICT: 5M Bearish Inverse FVG (IFVG)")

        direction = "SELL"
        sl_price  = round(float(df_5m.iloc[-8:-1]["High"].max()) + (atr * 0.25), dec)

    if not direction:
        return None

    # ==================== 3-MODE CLASSIFICATION ====================
    smc_full    = bool(smc_triggers and smc_confirms)
    ict_full    = bool(ict_triggers and ict_confirms)
    cross_combo = bool((smc_triggers and ict_confirms) or (ict_triggers and smc_confirms))

    if smc_full and ict_full:
        setup_source = "SMC + ICT"
        setup_badge  = "🔥 SMC + ICT A++ CONFLUENCE"
        reasons      = smc_triggers[:1] + ict_triggers[:1] + smc_confirms[:1] + ict_confirms[:1]
    elif smc_full:
        setup_source = "SMC"
        setup_badge  = "🏛️ SMC MASTER SETUP"
        reasons      = smc_triggers[:2] + smc_confirms[:1]
    elif ict_full:
        setup_source = "ICT"
        setup_badge  = "🕰️ ICT MASTER SETUP"
        reasons      = ict_triggers[:2] + ict_confirms[:1]
    elif cross_combo:
        setup_source = "SMC + ICT"
        setup_badge  = "⚡ SMC + ICT HYBRID"
        reasons      = (smc_triggers[:1] + ict_triggers[:1]) + (smc_confirms[:1] + ict_confirms[:1])
    else:
        return None

    # Hurst Chop Guard: Choppy market mein sirf combined SMC+ICT allow karo, single setup skip karo
    if reg["mode"] == "CHOP" and setup_source != "SMC + ICT":
        return None

    entry   = round(spot, dec)
    sl_dist = round(abs(entry - sl_price), dec)
    if sl_dist < info["min_sl_dist"]:
        sl_dist  = info["min_sl_dist"]
        sl_price = round(entry - sl_dist, dec) if direction == "BUY" else round(entry + sl_dist, dec)

    # Options Wall Safety Guard
    if opt["ok"]:
        if direction == "BUY" and opt["call_wall"] and 0 < (opt["call_wall"] - entry) < (sl_dist * 0.85):
            return None
        if direction == "SELL" and opt["put_wall"] and 0 < (entry - opt["put_wall"]) < (sl_dist * 0.85):
            return None

    lot, risk_usd = calc_lot_size(snap["pair_key"], sl_dist)
    if lot is None:
        return None

    tp1 = round(entry + sl_dist * BREAKEVEN_LOCK_R, dec) if direction == "BUY" else round(entry - sl_dist * BREAKEVEN_LOCK_R, dec)
    tp2 = round(entry + sl_dist * PRIMARY_RR_TARGET, dec) if direction == "BUY" else round(entry - sl_dist * PRIMARY_RR_TARGET, dec)

    sb_tag = " · SILVER BULLET" if ict["kz"]["silver_bullet"] != "Inactive" else ""
    return {
        "direction": direction,
        "action": "BUY (LONG) 🟢" if direction == "BUY" else "SELL (SHORT) 🔴",
        "setup_source": setup_source,
        "setup_badge": setup_badge,
        "setup_title": f"{setup_badge}{sb_tag}",
        "entry": entry,
        "sl": sl_price,
        "sl_dist": sl_dist,
        "tp1": tp1,
        "tp2": tp2,
        "lot": lot,
        "risk_usd": risk_usd,
        "reward_usd": round(risk_usd * PRIMARY_RR_TARGET, 2),
        "reasons": reasons[:4]
    }

# =====================================================================
# 9. MASTER CHART (SMC OB/BB + ICT FVG/IFVG + AMT + TRADE OVERLAY)
# =====================================================================
def generate_master_chart(snap, signal=None):
    try:
        df   = snap["df_5m"].tail(78).copy()
        info = snap["info"]
        dec  = info["decimals"]
        amt  = snap["amt"]
        smc  = snap["smc"]
        ict  = snap["ict"]
        reg  = snap["regime"]
        spot = snap["spot"]

        fig = plt.figure(figsize=(11.0, 6.2), dpi=110, facecolor="#ffffff")
        ax  = fig.add_axes([0.02, 0.08, 0.85, 0.80], facecolor="#ffffff")

        n      = len(df)
        x      = np.arange(n)
        opens  = df["Open"].values.astype(float)
        highs  = df["High"].values.astype(float)
        lows   = df["Low"].values.astype(float)
        closes = df["Close"].values.astype(float)
        y_lo   = float(np.min(lows))
        y_hi   = float(np.max(highs))
        if signal:
            y_lo = min(y_lo, signal["sl"], signal["tp2"])
            y_hi = max(y_hi, signal["sl"], signal["tp2"])
        span = max(y_hi - y_lo, 1e-6)
        right_x = n + 14

        ax.axhspan(amt["val"], amt["vah"], color="#3b82f6", alpha=0.05, zorder=1)
        ax.axhline(amt["vwap"], color="#7c3aed", linestyle="-.", linewidth=1.0, alpha=0.85, zorder=2)
        ax.text(n * 0.30, amt["vwap"], f" VWAP ({fmt(amt['vwap'], dec)})", fontsize=6.9, fontweight="bold", color="#7c3aed", va="bottom")

        mo = ict["midnight_open"]
        if y_lo - span * 0.15 <= mo <= y_hi + span * 0.15:
            ax.axhline(mo, color="#0f172a", linestyle="--", linewidth=0.9, alpha=0.7, zorder=2)
            ax.text(1, mo, f" NY MIDNIGHT OPEN ({fmt(mo, dec)})", fontsize=6.9, fontweight="bold", color="#0f172a", va="bottom")

        def _draw_zone(z, label, col, x_start_ratio=0.55, alpha=0.16):
            if not z:
                return
            if not (y_lo - span * 0.2 <= z["top"] <= y_hi + span * 0.2 or y_lo - span * 0.2 <= z["bot"] <= y_hi + span * 0.2):
                return
            xs = int(n * x_start_ratio)
            ax.add_patch(mpatches.Rectangle((xs, z["bot"]), n - xs + 2, max(z["top"] - z["bot"], span * 0.004),
                                            facecolor=col, edgecolor=col, alpha=alpha, linewidth=0.7, zorder=2))
            ax.text(n + 1.5, (z["top"] + z["bot"]) / 2.0, label, fontsize=6.4, fontweight="bold", color=col, ha="right", va="center", zorder=6)

        _draw_zone(ict["bull_fvg"],  "BULL FVG",     "#10b981", 0.60, 0.16)
        _draw_zone(ict["bear_fvg"],  "BEAR FVG",     "#ef4444", 0.60, 0.16)
        _draw_zone(ict["bull_ifvg"], "BULL IFVG",    "#06b6d4", 0.68, 0.20)
        _draw_zone(ict["bear_ifvg"], "BEAR IFVG",    "#f97316", 0.68, 0.20)
        _draw_zone(smc["bull_ob"],   "15M BULL OB",  "#047857", 0.30, 0.13)
        _draw_zone(smc["bear_ob"],   "15M BEAR OB",  "#b91c1c", 0.30, 0.13)
        _draw_zone(smc["bull_bb"],   "BULL BREAKER", "#2563eb", 0.45, 0.14)
        _draw_zone(smc["bear_bb"],   "BEAR BREAKER", "#9333ea", 0.45, 0.14)

        bsl_n, bsl_p = ict["nearest_bsl"]
        ssl_n, ssl_p = ict["nearest_ssl"]
        if y_lo <= bsl_p <= y_hi + span * 0.25:
            ax.axhline(bsl_p, color="#dc2626", linestyle=":", linewidth=1.0, zorder=3)
            ax.text(1, bsl_p, f" BSL • {bsl_n} ({fmt(bsl_p, dec)})", fontsize=6.9, fontweight="bold", color="#dc2626", va="bottom")
        if y_lo - span * 0.25 <= ssl_p <= y_hi:
            ax.axhline(ssl_p, color="#059669", linestyle=":", linewidth=1.0, zorder=3)
            ax.text(1, ssl_p, f" SSL • {ssl_n} ({fmt(ssl_p, dec)})", fontsize=6.9, fontweight="bold", color="#059669", va="top")

        bull  = closes >= opens
        bear  = ~bull
        min_h = span * 0.004
        ax.vlines(x[bull], lows[bull], highs[bull], color="#089981", linewidth=1.1, zorder=4)
        ax.vlines(x[bear], lows[bear], highs[bear], color="#f23645", linewidth=1.1, zorder=4)
        ax.bar(x[bull], np.maximum(np.abs(closes[bull] - opens[bull]), min_h), bottom=np.minimum(opens[bull], closes[bull]), width=0.65, color="#089981", zorder=4)
        ax.bar(x[bear], np.maximum(np.abs(closes[bear] - opens[bear]), min_h), bottom=np.minimum(opens[bear], closes[bear]), width=0.65, color="#f23645", zorder=4)

        if signal:
            x0, w = n - 1, 13
            ent, sl, tp1, tp2 = signal["entry"], signal["sl"], signal["tp1"], signal["tp2"]
            ax.add_patch(mpatches.Rectangle((x0, min(ent, sl)),  w, abs(ent - sl),  facecolor="#f23645", alpha=0.18, edgecolor="#f23645", linewidth=0.9, zorder=5))
            ax.add_patch(mpatches.Rectangle((x0, min(ent, tp2)), w, abs(tp2 - ent), facecolor="#089981", alpha=0.18, edgecolor="#089981", linewidth=0.9, zorder=5))
            ax.plot([x0 - 2, right_x], [ent, ent], color="#2563eb", linestyle="--", linewidth=1.3, zorder=7)
            ax.plot([x0, x0 + w], [tp1, tp1], color="#089981", linestyle="--", linewidth=0.9, zorder=6)
            ax.plot([x0, x0 + w], [tp2, tp2], color="#089981", linewidth=1.4, zorder=6)
            ax.plot([x0, x0 + w], [sl, sl],   color="#f23645", linewidth=1.4, zorder=6)

            for y_lvl, lbl, bg in [
                (tp2, f" 1:2 TP {fmt(tp2, dec)} ", "#089981"),
                (ent, f" ENTRY {fmt(ent, dec)} ",  "#2563eb"),
                (sl,  f" SL {fmt(sl, dec)} ",      "#f23645")
            ]:
                ax.text(right_x + 0.3, y_lvl, lbl, fontsize=7.4, fontweight="bold", color="#ffffff", va="center", ha="left",
                        bbox=dict(boxstyle="square,pad=0.18", facecolor=bg, edgecolor="none"), clip_on=False, zorder=10)
        else:
            ax.axhline(spot, color="#0f172a", linestyle=":", linewidth=0.8, alpha=0.6)
            ax.text(right_x + 0.3, spot, f" {fmt(spot, dec)} ", color="#ffffff", fontsize=7.8, fontweight="bold", va="center",
                    bbox=dict(boxstyle="square,pad=0.2", facecolor="#089981" if closes[-1] >= opens[-1] else "#f23645", edgecolor="none"), clip_on=False)

        ax.set_ylim(y_lo - span * 0.12, y_hi + span * 0.12)
        ax.set_xlim(-1, right_x)
        ax.yaxis.tick_right()
        ax.grid(True, linestyle="-", linewidth=0.45, color="#f0f3fa")
        for sp in ["top", "left"]:
            ax.spines[sp].set_visible(False)

        tick_pos = [2, int(n * 0.35), int(n * 0.68), n - 1]
        tick_lbl = [(df.index[i] + timedelta(hours=5, minutes=30)).strftime("%d %b %I:%M %p") for i in tick_pos]
        ax.set_xticks(tick_pos)
        ax.set_xticklabels(tick_lbl, fontsize=8)

        mode_hdr = f"{signal['setup_source']} SIGNAL ({signal['direction']} · 1:2 RR)" if signal else "LIVE MASTER ANALYSIS"
        fig.text(0.02, 0.945, f"{info['mt5_name']} • {mode_hdr} (SMC | ICT | SMC+ICT)", fontsize=10.0, fontweight="bold", color="#0f172a")
        fig.text(0.02, 0.908, f"1H: {smc['h1_bias']} ({smc['pd_zone']}) | Hurst: {reg['hurst']} ({reg['mode']}) | {ict['kz']['killzone']}", fontsize=8.2, fontweight="bold", color="#334155")
        fig.text(0.02, 0.018, f"PO3: {ict['po3_phase']} | SMT: {ict['smt']['status']} | $100 Max Risk · 1 Trade/Day", fontsize=8.0, color="#475569")

        buf = io.BytesIO()
        plt.savefig(buf, format="png", dpi=110, facecolor="#ffffff")
        plt.close(fig)
        buf.seek(0)
        return buf
    except Exception as e:
        print(f"Chart Error: {e}", flush=True)
        return None

# =====================================================================
# 10. TELEGRAM MESSAGES, REPORTS & COMMANDS
# =====================================================================
def _zone_txt(z, dec):
    return f"<code>{fmt(z['bot'], dec)}–{fmt(z['top'], dec)}</code>" if z else "None"

def format_signal_caption(snap, sig):
    info  = snap["info"]
    dec   = info["decimals"]
    smc   = snap["smc"]
    ict   = snap["ict"]
    reg   = snap["regime"]
    extra = snap["extra"]

    checklist = "\n".join([f"✅ {r}" for r in sig["reasons"]])
    drv_line = (
        f"OI: {extra['oi_matrix']} ({extra['oi_change_pct']:+.2f}%) | CB Prem: ${extra['cb_premium_usd']:+.1f}"
        if info["is_crypto"] else
        f"Macro: {extra['label']} | EFP: ${extra['efp_basis']:+.2f}"
    )

    return (
        f"🚨 <b>ENTER NOW — {info['mt5_name']}</b> 🚨\n"
        f"🏷️ <b>Engine Trigger:</b> <b>{sig['setup_title']}</b>\n\n"
        f"📢 <b>Action:</b> <b>{sig['action']}</b> | 🕒 {ict['kz']['killzone']}\n"
        f"🎯 <b>ENTRY:</b> <b><code>{fmt(sig['entry'], dec)}</code></b> | 💼 <b>Lot ($100 Max Risk):</b> <b><code>{sig['lot']:.2f}</code></b>\n"
        f"🛑 <b>Invalidation SL:</b> <code>{fmt(sig['sl'], dec)}</code>\n"
        f"🛡️ <b>1:1 Breakeven Lock (TP1):</b> <code>{fmt(sig['tp1'], dec)}</code>\n"
        f"🎯 <b>1:2 Full Target (TP2):</b> <code>{fmt(sig['tp2'], dec)}</code> (<code>+${sig['reward_usd']:.2f}</code>)\n\n"
        f"🔍 <b>Exact Confirmations:</b>\n"
        f"{checklist}\n\n"
        f"📐 <b>Quant & HTF Context:</b>\n"
        f"• <b>1H Bias:</b> <b>{smc['h1_bias']}</b> ({smc['pd_zone']}) | <b>Regime:</b> {reg['regime']} (H:<code>{reg['hurst']}</code>)\n"
        f"• <b>Draw on Liquidity:</b> BSL <b>{ict['nearest_bsl'][0]}</b> (<code>{fmt(ict['nearest_bsl'][1], dec)}</code>) | SSL <b>{ict['nearest_ssl'][0]}</b> (<code>{fmt(ict['nearest_ssl'][1], dec)}</code>)\n"
        f"• <b>Institutional Flow:</b> {drv_line}\n\n"
        f"⚖️ <b>Trade #{trades_today}/{MAX_DAILY_TRADES} Today</b> · Risk: <code>${sig['risk_usd']:.2f}</code>"
    )

def format_analysis_caption(snap, section="ALL"):
    info  = snap["info"]
    dec   = info["decimals"]
    reg   = snap["regime"]
    amt   = snap["amt"]
    smc   = snap["smc"]
    ict   = snap["ict"]
    opt   = snap["options"]
    extra = snap["extra"]

    head = (
        f"🧠 <b>{info['mt5_name']} • MASTER SMC + ICT + QUANT</b>\n"
        f"📍 <b>Spot:</b> <code>{fmt(snap['spot'], dec)}</code> | 🕒 {ict['kz']['killzone']}\n\n"
    )

    smc_block = (
        f"🏛️ <b>1. MASTER SMC:</b>\n"
        f"• <b>1H Structure:</b> <b>{smc['h1_bias']}</b> | <b>Zone:</b> {smc['pd_zone']} (EQ: <code>{fmt(smc['eq_50'], dec)}</code>)\n"
        f"• <b>5M Event:</b> {smc['ltf_event']} | <b>OTE:</b> {smc['ote_status']}\n"
        f"• <b>15M OB:</b> Bull {_zone_txt(smc['bull_ob'], dec)} | Bear {_zone_txt(smc['bear_ob'], dec)}\n"
        f"• <b>Breaker:</b> Bull {_zone_txt(smc['bull_bb'], dec)} | Bear {_zone_txt(smc['bear_bb'], dec)}\n"
        f"• <b>EQH / EQL:</b> <code>{fmt(smc['eqh'], dec)}</code> / <code>{fmt(smc['eql'], dec)}</code>\n\n"
    )

    ict_block = (
        f"🕰️ <b>2. MASTER ICT:</b>\n"
        f"• <b>Silver Bullet:</b> {ict['kz']['silver_bullet']} | <b>Macro:</b> {ict['kz']['macro']}\n"
        f"• <b>PO3 (AMD):</b> {ict['po3_phase']} | <b>Midnight Open:</b> <code>{fmt(ict['midnight_open'], dec)}</code>\n"
        f"• <b>5M FVG:</b> Bull {_zone_txt(ict['bull_fvg'], dec)} | Bear {_zone_txt(ict['bear_fvg'], dec)}\n"
        f"• <b>5M IFVG:</b> Bull {_zone_txt(ict['bull_ifvg'], dec)} | Bear {_zone_txt(ict['bear_ifvg'], dec)}\n"
        f"• <b>DOL:</b> BSL {ict['nearest_bsl'][0]} (<code>{fmt(ict['nearest_bsl'][1], dec)}</code>) | SSL {ict['nearest_ssl'][0]} (<code>{fmt(ict['nearest_ssl'][1], dec)}</code>)\n"
        f"• <b>Sweep:</b> {ict['sweep_event']} | <b>SMT:</b> {ict['smt']['status']}\n\n"
    )

    drv = (
        f"OI: {extra['oi_matrix']} ({extra['oi_change_pct']:+.2f}%) | Fund: {extra['funding_pct']:+.4f}% | CB: ${extra['cb_premium_usd']:+.1f}"
        if info["is_crypto"] else
        f"{extra['label']} (10Y {extra['tnx_chg']:+.2f}% · DXY {extra['dxy_chg']:+.2f}%) | EFP: ${extra['efp_basis']:+.2f}"
    )
    opt_s = f"Call <code>{fmt(opt['call_wall'], dec)}</code> / Put <code>{fmt(opt['put_wall'], dec)}</code> ({opt['gamma_regime']})" if opt["ok"] else "Standby"

    quant_block = (
        f"📐 <b>3. QUANT ENGINE:</b>\n"
        f"• <b>Regime:</b> {reg['regime']} (H:<code>{reg['hurst']}</code> | VR:<code>{reg['vr']}</code>)\n"
        f"• <b>AMT:</b> {amt['state_label']} | VWAP: <code>{fmt(amt['vwap'], dec)}</code>\n"
        f"• <b>Drivers:</b> {drv}\n"
        f"• <b>Options ({opt['source']}):</b> {opt_s}\n\n"
        f"🤖 <b>Auto-Signal Modes:</b> SMC Only | ICT Only | SMC + ICT ({trades_today}/{MAX_DAILY_TRADES} Today)"
    )

    if section == "SMC":
        return head + smc_block
    if section == "ICT":
        return head + ict_block
    return head + smc_block + ict_block + quant_block

def send_analysis_report(pair_key, section="ALL"):
    send_chat_action("upload_photo")
    snap = build_full_master_snapshot(pair_key)
    if snap is None:
        send_tg_message(f"⚠️ {pair_key} data load nahi hua, 10 sec baad try karein.")
        return
    buf = generate_master_chart(snap)
    send_tg_photo(format_analysis_caption(snap, section=section), buf)

def send_backtest_summary():
    tot  = len(closed_trades)
    wins = sum(1 for t in closed_trades if t["result"] == "WIN")
    bes  = sum(1 for t in closed_trades if t["result"] == "BE")
    loss = sum(1 for t in closed_trades if t["result"] == "LOSS")
    wr   = (wins / (wins + loss) * 100.0) if (wins + loss) > 0 else 0.0
    bal  = STARTING_CAPITAL_USD + total_pnl

    def _eng_stat(src_name):
        sub = [t for t in closed_trades if t.get("setup_source") == src_name]
        w   = sum(1 for t in sub if t["result"] == "WIN")
        l   = sum(1 for t in sub if t["result"] == "LOSS")
        net = sum(t["pnl"] for t in sub)
        return f"{len(sub)} trades (W:{w} L:{l} | <code>${net:+.0f}</code>)"

    msg = (
        f"📊 <b>0-START LIVE FORWARD-TEST REPORT</b>\n\n"
        f"💰 <b>Balance:</b> <code>$5,000.00</code> ➔ <b><code>${bal:,.2f}</code></b> (Net: <code>${total_pnl:+.2f}</code>)\n"
        f"🏆 <b>Total Trades:</b> <b>{tot}</b> (Win: <b>{wins}</b> | BE: <b>{bes}</b> | Loss: <b>{loss}</b>) | <b>WR:</b> <b>{wr:.1f}%</b>\n\n"
        f"🏷️ <b>Engine-Wise Breakdown:</b>\n"
        f"• 🏛️ <b>SMC Only:</b> {_eng_stat('SMC')}\n"
        f"• 🕰️ <b>ICT Only:</b> {_eng_stat('ICT')}\n"
        f"• 🔥 <b>SMC + ICT:</b> {_eng_stat('SMC + ICT')}\n\n"
        f"📅 <b>Today:</b> <code>${daily_pnl:+.2f}</code> | <b>Week:</b> <code>${weekly_pnl:+.2f}</code> | <b>Open:</b> {len(open_trades)}"
    )
    send_tg_message(msg)

def send_status():
    bal = STARTING_CAPITAL_USD + total_pnl
    guard = "🟢 READY" if (trades_today < MAX_DAILY_TRADES and losses_today < MAX_DAILY_LOSSES and daily_pnl > -DAILY_STOP_LOSS_USD and weekly_pnl > -WEEKLY_STOP_LOSS_USD) else "🔴 LOCKED"
    msg = (
        f"⚡ <b>3-MODE MASTER BOT STATUS (SMC | ICT | SMC+ICT)</b>\n\n"
        f"🚦 <b>Risk Guard:</b> <b>{guard}</b>\n"
        f"💰 <b>Balance:</b> <code>${bal:,.2f}</code> (Today: <code>${daily_pnl:+.2f}</code> | Week: <code>${weekly_pnl:+.2f}</code>)\n"
        f"🔢 <b>Trades Today:</b> {trades_today}/{MAX_DAILY_TRADES} | <b>Open:</b> {len(open_trades)} | <b>Closed:</b> {len(closed_trades)}\n\n"
        f"⚡ Commands: <code>/gold</code>, <code>/btc</code>, <code>/smc</code>, <code>/ict</code>, <code>/backtest</code>, <code>/reset</code>"
    )
    send_tg_message(msg)

def flush_old_updates():
    global last_update_id
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        r = TELEGRAM_SESSION.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates", params={"timeout": 0}, timeout=2.5).json()
        if r.get("ok") and r.get("result"):
            last_update_id = r["result"][-1]["update_id"]
    except Exception:
        pass

def check_commands():
    global last_update_id, trades_today, losses_today, daily_pnl, weekly_pnl, total_pnl, open_trades, closed_trades
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        r = TELEGRAM_SESSION.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
            params={"offset": last_update_id + 1, "timeout": 0},
            timeout=2.5
        ).json()
        if not r.get("ok"):
            return
        for upd in r.get("result", []):
            last_update_id = upd["update_id"]
            msg = upd.get("message", {})
            if str(msg.get("chat", {}).get("id", "")) != str(CHAT_ID):
                continue
            txt = msg.get("text", "").strip().lower()
            if txt in ["/status", "status", "/start", "start"]:
                send_status()
            elif txt in ["/backtest", "backtest", "/report", "report"]:
                send_backtest_summary()
            elif txt in ["/reset", "reset"]:
                trades_today, losses_today = 0, 0
                daily_pnl, weekly_pnl, total_pnl = 0.0, 0.0, 0.0
                open_trades, closed_trades = [], []
                if os.path.isfile(JOURNAL_CSV_PATH):
                    try:
                        os.remove(JOURNAL_CSV_PATH)
                    except Exception:
                        pass
                send_tg_message("✅ <b>Account & /backtest Reset to 0 ($5,000.00).</b>")
            elif txt in ["/all", "all"]:
                send_analysis_report("XAU/USD", "ALL")
                send_analysis_report("BTC/USD", "ALL")
            elif txt in ["/smc", "smc"]:
                send_analysis_report("XAU/USD", "SMC")
                send_analysis_report("BTC/USD", "SMC")
            elif txt in ["/ict", "ict"]:
                send_analysis_report("XAU/USD", "ICT")
                send_analysis_report("BTC/USD", "ICT")
            else:
                for p_key, p_info in ASSETS.items():
                    if txt in p_info["cmd_keys"]:
                        send_analysis_report(p_key, "ALL")
                        break
    except Exception:
        pass

# =====================================================================
# 11. LIVE TRADE TRACKING & MASTER SCANNER LOOP
# =====================================================================
def manage_open_trades(pair_key, df_5m, spot, dec):
    global daily_pnl, weekly_pnl, total_pnl, losses_today
    bar_hi = max(spot, float(df_5m["High"].iloc[-1]))
    bar_lo = min(spot, float(df_5m["Low"].iloc[-1]))

    for tr in list(open_trades):
        if tr["pair_key"] != pair_key:
            continue

        if not tr["be_locked"]:
            hit_1r = (tr["direction"] == "BUY" and bar_hi >= tr["tp1"]) or (tr["direction"] == "SELL" and bar_lo <= tr["tp1"])
            if hit_1r:
                tr["be_locked"] = True
                tr["sl"] = tr["entry"]
                send_tg_message(
                    f"🛡️ <b>1:1 (+1R) REACHED — {tr['mt5_name']} ({tr['setup_source']})</b>\n"
                    f"SL ko Entry (<code>{fmt(tr['entry'], dec)}</code>) par shift karein (100% Risk-Free)."
                )

        hit_tp = (tr["direction"] == "BUY" and bar_hi >= tr["tp2"]) or (tr["direction"] == "SELL" and bar_lo <= tr["tp2"])
        hit_sl = (tr["direction"] == "BUY" and bar_lo <= tr["sl"])  or (tr["direction"] == "SELL" and bar_hi >= tr["sl"])

        if hit_tp:
            open_trades.remove(tr)
            pnl = tr["reward_usd"]
            daily_pnl  += pnl
            weekly_pnl += pnl
            total_pnl  += pnl
            closed_trades.append({**tr, "pnl": pnl, "result": "WIN"})
            pair_cooldown_until[pair_key] = utc_now() + timedelta(minutes=30)
            log_trade_csv(tr, "WIN", pnl, +2.0)
            send_tg_message(f"🎯 <b>1:2 FULL TARGET HIT (+${pnl:.2f} / +2R) — {tr['mt5_name']} ({tr['setup_source']})</b>")

        elif hit_sl:
            open_trades.remove(tr)
            if tr["be_locked"]:
                pnl, res_lbl, r_val = 0.0, "BE", 0.0
                msg = f"🛡️ <b>BREAKEVEN EXIT ($0 / 0R) — {tr['mt5_name']} ({tr['setup_source']})</b>\nCapital safe."
            else:
                pnl, res_lbl, r_val = -tr["risk_usd"], "LOSS", -1.0
                losses_today += 1
                msg = f"🛑 <b>INVALIDATION SL HIT (-${abs(pnl):.2f} / -1R) — {tr['mt5_name']} ({tr['setup_source']})</b>\nDone for today."
            daily_pnl  += pnl
            weekly_pnl += pnl
            total_pnl  += pnl
            closed_trades.append({**tr, "pnl": pnl, "result": res_lbl})
            pair_cooldown_until[pair_key] = utc_now() + timedelta(minutes=45)
            log_trade_csv(tr, res_lbl, pnl, r_val)
            send_tg_message(msg)

def scan_markets():
    global current_day_ist, current_week_ist, trades_today, losses_today, daily_pnl, weekly_pnl

    now_i = ist_now()
    if now_i.date() != current_day_ist:
        current_day_ist = now_i.date()
        trades_today, losses_today, daily_pnl = 0, 0, 0.0
    if now_i.isocalendar()[1] != current_week_ist:
        current_week_ist = now_i.isocalendar()[1]
        weekly_pnl = 0.0

    for pair_key, info in ASSETS.items():
        check_commands()
        if (not info["is_crypto"]) and (not is_gold_market_open()):
            continue

        snap = build_full_master_snapshot(pair_key)
        if snap is None:
            continue

        manage_open_trades(pair_key, snap["df_5m"], snap["spot"], info["decimals"])

        if trades_today >= MAX_DAILY_TRADES or losses_today >= MAX_DAILY_LOSSES:
            continue
        if daily_pnl <= -DAILY_STOP_LOSS_USD or weekly_pnl <= -WEEKLY_STOP_LOSS_USD:
            continue
        if open_trades or utc_now() < pair_cooldown_until[pair_key]:
            continue

        closed_ts = snap["df_5m"].index[-2]
        if last_signal_candle[pair_key] == closed_ts:
            continue

        sig = evaluate_master_smc_ict_signal(snap)
        if sig:
            last_signal_candle[pair_key] = closed_ts
            trades_today += 1
            open_trades.append({
                **sig,
                "pair_key": pair_key,
                "mt5_name": info["mt5_name"],
                "be_locked": False
            })
            buf = generate_master_chart(snap, signal=sig)
            send_tg_photo(format_signal_caption(snap, sig), buf)

if __name__ == "__main__":
    print("Starting 3-Mode Master Bot (SMC | ICT | SMC+ICT)...", flush=True)
    flush_old_updates()

    send_tg_message(
        "⚡ <b>3-MODE MASTER BOT ACTIVE (SMC | ICT | SMC + ICT)</b>\n"
        "• <b>Markets:</b> XAUUSD & BTCUSD\n"
        "• <b>Triggers:</b>\n"
        "  1️⃣ 🏛️ <b>SMC Only:</b> 15M OB/Breaker/OTE + 5M BOS/MSS\n"
        "  2️⃣ 🕰️ <b>ICT Only:</b> Sweep/SMT/PO3 + Fresh 5M FVG/IFVG\n"
        "  3️⃣ 🔥 <b>SMC + ICT:</b> Dono Aligned (A++ Confluence)\n"
        "• <b>Risk Rules:</b> $100 Max/Trade · Max 1 Trade/Day · 1:1 BE · 1:2 TP\n"
        "• <b>Commands:</b> <code>/gold</code>, <code>/btc</code>, <code>/smc</code>, <code>/ict</code>, <code>/backtest</code>, <code>/status</code>, <code>/reset</code>"
    )

    start_ts  = time.time()
    last_scan = 0.0
    is_ci     = os.getenv("GITHUB_ACTIONS", "").lower() == "true"
    max_run   = 20400 if is_ci else 999999999

    while time.time() - start_ts < max_run:
        try:
            check_commands()
            if time.time() - last_scan >= 15:
                scan_markets()
                last_scan = time.time()
            time.sleep(0.4)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"Loop Error: {e}", flush=True)
            time.sleep(3)
