import os
import io
import sys
import time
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

EXECUTOR = ThreadPoolExecutor(max_workers=8)

# =====================================================================
# 1. CONFIGURATION (ANALYSIS-ONLY · BTC & GOLD)
# =====================================================================
BOT_TOKEN          = os.getenv("BOT_TOKEN") or "YOUR_TELEGRAM_BOT_TOKEN"
CHAT_ID            = os.getenv("CHAT_ID") or "5610520408"
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY") or ""  # Optional free key

# True rakhenge toh jab market CHOP se TRENDING/MEAN-REVERTING shift hoga, auto analysis aayega
AUTO_REGIME_ALERT  = True

ASSETS = {
    "XAU/USD": {
        "mt5_name": "XAUUSD",
        "title": "Gold Spot / USD",
        "cmd_keys": ["/gold", "gold", "/xauusd", "xauusd"],
        "tv_tickers": ["ICMARKETS:XAUUSD", "PEPPERSTONE:XAUUSD", "OANDA:XAUUSD", "FOREXCOM:XAUUSD"],
        "tv_screener": "cfd",
        "yf_symbol": "GC=F",
        "decimals": 2,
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
        "decimals": 2,
        "is_crypto": True
    }
}

# Caches & Runtime State (No Trade State)
ohlc_cache       = {}
options_cache    = {}
macro_cache      = {"ts": 0.0, "data": None}
btc_micro_cache  = {"ts": 0.0, "data": None}
last_regime_seen = {k: None for k in ASSETS}
last_update_id   = 0

# =====================================================================
# 2. TIMEZONE & INSTITUTIONAL WINDOWS
# =====================================================================
def utc_now():
    return datetime.now(timezone.utc)

def ist_now():
    return utc_now() + timedelta(hours=5, minutes=30)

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

def get_institutional_window(is_crypto=False):
    now_utc = utc_now()
    try:
        lon_dt = now_utc.astimezone(ZoneInfo("Europe/London"))
        ny_dt  = now_utc.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        lon_dt = now_utc
        ny_dt  = now_utc - timedelta(hours=5)

    lon_hr = lon_dt.hour + lon_dt.minute / 60.0
    ny_hr  = ny_dt.hour + ny_dt.minute / 60.0

    if not is_crypto:
        if not is_gold_market_open():
            return False, "Weekend Closed"
        if 10.25 <= lon_hr <= 11.25:
            return True, "🔥 LBMA AM Fix Window"
        if 8.0 <= ny_hr <= 9.5:
            return True, "🔥 COMEX Open Window"
        if 14.75 <= lon_hr <= 15.75:
            return True, "🔥 LBMA PM Fix / NY Overlap"
        if (7.5 <= lon_hr <= 11.5) or (8.0 <= ny_hr <= 12.0):
            return True, "🟢 Active London/NY Session"
        return False, "⏸️ Off-Window (Low Institutional Flow)"
    else:
        if 9.25 <= ny_hr <= 11.5:
            return True, "🔥 US Spot ETF / NY Equity Open"
        if 7.5 <= lon_hr <= 11.5:
            return True, "🟢 London Institutional Flow"
        if 13.0 <= ny_hr <= 16.0:
            return True, "🟢 NY Afternoon Flow"
        return True, "🟡 24/7 Crypto (Off-Peak Flow)"

# =====================================================================
# 3. TELEGRAM HELPERS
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
        print(f"\n[TG ANALYSIS]\n{text}\n", flush=True)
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
                files={"photo": ("quant_analysis.png", photo_bytes, "image/png")},
                timeout=10
            )
            if r.status_code == 200 and r.json().get("ok"):
                return
        TELEGRAM_SESSION.post(
            url,
            data={"chat_id": target_chat_id},
            files={"photo": ("quant_analysis.png", photo_bytes, "image/png")},
            timeout=10
        )
        send_tg_message(caption_html, target_chat_id)
    except Exception as e:
        print(f"TG Photo Error: {e}", flush=True)
        send_tg_message(caption_html, target_chat_id)

def fmt(val, dec=2):
    return f"{float(val):,.{dec}f}"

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

def sanitize_df(df):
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
    return df[["Open", "High", "Low", "Close", "Volume"]] if len(df) >= 40 else None

def fetch_twelvedata_5m(symbol="XAU/USD", limit=288):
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
            timeout=4.0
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

def fetch_btc_5m_ohlc(limit=288):
    try:
        r = HTTP_SESSION.get(
            "https://api.exchange.coinbase.com/products/BTC-USD/candles",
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
            r = HTTP_SESSION.get(base, params={"symbol": "BTCUSDT", "interval": "5m", "limit": limit}, timeout=3.5).json()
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
            df_5m = fetch_btc_5m_ohlc(288)
        else:
            df_5m = fetch_twelvedata_5m("XAU/USD", 288)
            if df_5m is None:
                try:
                    raw = yf.Ticker(info["yf_symbol"]).history(period="5d", interval="5m", auto_adjust=False)
                    df_5m = sanitize_df(raw)
                except Exception:
                    df_5m = None

        if df_5m is not None:
            ohlc_cache[pair_key] = {"ts": time.time(), "bucket_5m": bucket_5m, "df_5m": df_5m.copy()}

    if df_5m is None:
        return None, None, None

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

    df_1h = df_5m.resample("1h").agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"
    }).dropna()

    return df_5m, df_1h, spot

# =====================================================================
# 5. ENGINE 1: STATISTICAL REGIME DETECTION (HURST + VARIANCE RATIO)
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
        regime, mode = "🔥 TRENDING (Momentum Favored)", "TRENDING"
    elif hurst <= 0.46 and vr <= 0.92:
        regime, mode = "🧲 MEAN-REVERTING (Range / Fade Favored)", "MEAN_REVERTING"
    else:
        regime, mode = "⚪ NEUTRAL / CHOP (No Clear Edge)", "CHOP"

    return {"hurst": hurst, "vr": vr, "regime": regime, "mode": mode}

# =====================================================================
# 6. ENGINE 2: AUCTION MARKET THEORY (SESSION VWAP + VALUE AREA)
# =====================================================================
def compute_amt_value_area(df_5m, decimals=2):
    session_df = df_5m.tail(144).copy()
    tp = (session_df["High"] + session_df["Low"] + session_df["Close"]) / 3.0

    if session_df["Volume"].sum() > 0:
        weights = session_df["Volume"].replace(0, session_df["Volume"].mean() * 0.1).values.astype(float)
    else:
        weights = np.maximum((session_df["High"] - session_df["Low"]).values.astype(float), 1e-6)

    vwap = round(float(np.sum(tp.values * weights) / max(np.sum(weights), 1e-9)), decimals)

    lo_p = float(session_df["Low"].min())
    hi_p = float(session_df["High"].max())
    if hi_p <= lo_p:
        return {"vwap": vwap, "vah": vwap, "poc": vwap, "val": vwap, "state": "INSIDE_VA", "state_label": "Inside Value"}

    n_bins = 32
    edges = np.linspace(lo_p, hi_p, n_bins + 1)
    centers = (edges[:-1] + edges[1:]) / 2.0
    hist, _ = np.histogram(tp.values, bins=edges, weights=weights)

    poc_idx = int(np.argmax(hist))
    poc = round(float(centers[poc_idx]), decimals)

    total_w = float(np.sum(hist))
    target_w = total_w * 0.70
    acc_w = float(hist[poc_idx])
    left_i, right_i = poc_idx, poc_idx

    while acc_w < target_w and (left_i > 0 or right_i < n_bins - 1):
        left_v = hist[left_i - 1] if left_i > 0 else -1.0
        right_v = hist[right_i + 1] if right_i < n_bins - 1 else -1.0
        if right_v >= left_v and right_i < n_bins - 1:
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
    c_close = float(c_prev["Close"])
    c_high  = float(c_prev["High"])
    c_low   = float(c_prev["Low"])

    if all(last3["Close"] > vah):
        state, state_label = "ACCEPT_ABOVE", "🟢 Bullish Acceptance Above VAH"
    elif all(last3["Close"] < val):
        state, state_label = "ACCEPT_BELOW", "🔴 Bearish Acceptance Below VAL"
    elif c_high > vah and c_close < vah:
        state, state_label = "REJECT_VAH", "🔴 Failed Auction Rejection at VAH"
    elif c_low < val and c_close > val:
        state, state_label = "REJECT_VAL", "🟢 Failed Auction Rejection at VAL"
    else:
        state, state_label = "INSIDE_VA", "⚪ Rotating Inside Value Area"

    return {
        "vwap": vwap, "vah": vah, "poc": poc, "val": val,
        "state": state, "state_label": state_label
    }

# =====================================================================
# 7. ENGINE 3: BTC DERIVATIVES MICROSTRUCTURE (OI + FUNDING + CB PREMIUM)
# =====================================================================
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

        oi_hist = HTTP_SESSION.get(
            "https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume?ccy=BTC&period=5m",
            timeout=3.5
        ).json()
        if oi_hist.get("data") and len(oi_hist["data"]) >= 6:
            oi_now  = float(oi_hist["data"][0][1])
            oi_prev = float(oi_hist["data"][5][1])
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
    price_chg_25m = float(df_5m_btc["Close"].iloc[-1] - df_5m_btc["Close"].iloc[-6]) if len(df_5m_btc) >= 6 else 0.0

    if price_chg_25m > 0 and oi_change_pct >= 0.15:
        oi_matrix, oi_bias = "🟢 Fresh Long Build-Up", +1
    elif price_chg_25m > 0 and oi_change_pct <= -0.15:
        oi_matrix, oi_bias = "🟡 Short Covering Rally (Weak)", 0
    elif price_chg_25m < 0 and oi_change_pct >= 0.15:
        oi_matrix, oi_bias = "🔴 Fresh Short Build-Up", -1
    elif price_chg_25m < 0 and oi_change_pct <= -0.15:
        oi_matrix, oi_bias = "🟡 Long Liquidation Flush", 0
    else:
        oi_matrix, oi_bias = "⚪ Neutral OI Flow", 0

    cb_bias = +1 if cb_premium_usd >= 15.0 else (-1 if cb_premium_usd <= -15.0 else 0)
    fund_note = "🔴 Crowded Longs" if funding_pct >= 0.025 else ("🟢 Crowded Shorts (Squeeze Risk)" if funding_pct <= -0.005 else "⚪ Healthy Funding")

    data = {
        "cb_premium_usd": cb_premium_usd,
        "funding_pct": funding_pct,
        "fund_note": fund_note,
        "oi_change_pct": oi_change_pct,
        "oi_matrix": oi_matrix,
        "score": oi_bias + cb_bias
    }
    btc_micro_cache["ts"] = now_ts
    btc_micro_cache["data"] = data
    return data

# =====================================================================
# 8. ENGINE 4: OPTIONS DEALER WALLS & GAMMA PROXY (DERIBIT BTC & GLD GOLD)
# =====================================================================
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
        items = r.get("result", [])
        call_oi_by_strike, put_oi_by_strike = {}, {}
        tot_call, tot_put = 0.0, 0.0

        for it in items:
            name = it.get("instrument_name", "")
            oi = float(it.get("open_interest", 0.0))
            if oi <= 0:
                continue
            parts = name.split("-")
            if len(parts) != 4:
                continue
            try:
                strike = float(parts[2])
            except Exception:
                continue
            opt_type = parts[3]
            if opt_type == "C":
                tot_call += oi
                if live_spot < strike <= live_spot * 1.15:
                    call_oi_by_strike[strike] = call_oi_by_strike.get(strike, 0.0) + oi
            elif opt_type == "P":
                tot_put += oi
                if live_spot * 0.85 <= strike < live_spot:
                    put_oi_by_strike[strike] = put_oi_by_strike.get(strike, 0.0) + oi

        call_wall = max(call_oi_by_strike, key=call_oi_by_strike.get) if call_oi_by_strike else round(live_spot * 1.03, 0)
        put_wall  = max(put_oi_by_strike, key=put_oi_by_strike.get) if put_oi_by_strike else round(live_spot * 0.97, 0)
        pcr = round(tot_put / max(tot_call, 1.0), 2)

        dist_call = (call_wall - live_spot) / max(live_spot, 1.0)
        dist_put  = (live_spot - put_wall) / max(live_spot, 1.0)
        if dist_call < 0.012 or dist_put < 0.012:
            gamma_regime = "🧲 Near Options Wall (Pinning / Volatility)"
        elif pcr < 0.70:
            gamma_regime = "🟢 Positive Gamma Lean (Call Heavy)"
        else:
            gamma_regime = "🔴 Negative Gamma Risk (Put Heavy)"

        res = {
            "source": "Deribit BTC Options",
            "call_wall": round(call_wall, 2),
            "put_wall": round(put_wall, 2),
            "pcr": pcr,
            "gamma_regime": gamma_regime,
            "ok": True
        }
        options_cache["BTC/USD"] = {"ts": time.time(), "data": res}
        return res
    except Exception:
        return {"source": "Deribit N/A", "call_wall": None, "put_wall": None, "pcr": 0.0, "gamma_regime": "⚪ N/A", "ok": False}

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

        tot_call = float(calls["openInterest"].sum())
        tot_put  = float(puts["openInterest"].sum())
        pcr = round(tot_put / max(tot_call, 1.0), 2)

        above_calls = calls[(calls["strike"] >= gld_spot) & (calls["strike"] <= gld_spot * 1.08)]
        below_puts  = puts[(puts["strike"] <= gld_spot) & (puts["strike"] >= gld_spot * 0.92)]

        call_wall = round(float(above_calls.loc[above_calls["openInterest"].idxmax(), "strike"]) * scale, 2) if not above_calls.empty else round(live_gold_spot * 1.02, 2)
        put_wall  = round(float(below_puts.loc[below_puts["openInterest"].idxmax(), "strike"]) * scale, 2) if not below_puts.empty else round(live_gold_spot * 0.98, 2)

        gamma_regime = "🟢 Positive Gamma Lean (Call Heavy)" if pcr < 0.75 else "🔴 Negative Gamma Risk (Put Hedging)"
        res = {
            "source": f"GLD Options ({exp})",
            "call_wall": call_wall,
            "put_wall": put_wall,
            "pcr": pcr,
            "gamma_regime": gamma_regime,
            "ok": True
        }
        options_cache["XAU/USD"] = {"ts": time.time(), "data": res}
        return res
    except Exception:
        return {"source": "GLD Options N/A", "call_wall": None, "put_wall": None, "pcr": 0.0, "gamma_regime": "⚪ N/A", "ok": False}

# =====================================================================
# 9. ENGINE 5: GOLD CROSS-MARKET LEAD-LAG (US10Y + DXY + USDJPY + EFP)
# =====================================================================
def fetch_gold_macro_lead_lag(live_gold_spot):
    now_ts = time.time()
    if macro_cache["data"] and (now_ts - macro_cache["ts"]) < 120:
        return macro_cache["data"]

    def _pct_move(sym):
        try:
            df = yf.Ticker(sym).history(period="2d", interval="15m")
            if df is not None and len(df) >= 5:
                c_now = float(df["Close"].iloc[-1])
                c_1h  = float(df["Close"].iloc[-5])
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
    if tnx_chg <= -0.15:
        score += 1
    elif tnx_chg >= 0.15:
        score -= 1

    if dxy_chg <= -0.05:
        score += 1
    elif dxy_chg >= 0.05:
        score -= 1

    if jpy_chg <= -0.06:
        score += 1
    elif jpy_chg >= 0.06:
        score -= 1

    efp_basis = round(gcf_px - live_gold_spot, 2) if (gcf_px and live_gold_spot) else 0.0

    if score >= 2:
        label = f"🟢 Strong Bullish Tailwind ({score:+d}/3)"
    elif score <= -2:
        label = f"🔴 Strong Bearish Headwind ({score:+d}/3)"
    else:
        label = f"⚪ Mixed Macro Drivers ({score:+d}/3)"

    data = {
        "tnx_chg": tnx_chg,
        "dxy_chg": dxy_chg,
        "jpy_chg": jpy_chg,
        "efp_basis": efp_basis,
        "score": score,
        "label": label
    }
    macro_cache["ts"] = now_ts
    macro_cache["data"] = data
    return data

# =====================================================================
# 10. SNAPSHOT & PURE ANALYSIS VERDICT ENGINE (NO TRADE CALLS)
# =====================================================================
def build_analysis_verdict(snap):
    mode  = snap["regime"]["mode"]
    amt   = snap["amt"]
    spot  = snap["spot"]
    score = snap["extra"]["score"]
    dec   = snap["info"]["decimals"]

    vwap_side = "Above VWAP (Buyers Control)" if spot >= amt["vwap"] else "Below VWAP (Sellers Control)"

    if mode == "CHOP":
        headline = "⚪ Choppy / Random Market — Breakout Traps High"
        detail   = f"Price {vwap_side}. Value Area ({fmt(amt['val'], dec)} – {fmt(amt['vah'], dec)}) ke beech direction clear nahi hai."
    elif mode == "TRENDING":
        if amt["state"] == "ACCEPT_ABOVE" and score >= 1 and spot > amt["vwap"]:
            headline = "🟢 Bullish Institutional Alignment (Momentum)"
            detail   = f"VAH ({fmt(amt['vah'], dec)}) ke upar acceptance + Macro/Flow buyers ke favour mein hai."
        elif amt["state"] == "ACCEPT_BELOW" and score <= -1 and spot < amt["vwap"]:
            headline = "🔴 Bearish Institutional Alignment (Momentum)"
            detail   = f"VAL ({fmt(amt['val'], dec)}) ke neeche acceptance + Macro/Flow sellers ke favour mein hai."
        else:
            headline = "🟡 Trending Volatility — Value Area Confirmation Pending"
            detail   = f"Price {vwap_side}. Clean acceptance ya drivers alignment ka intezaar hai."
    else:
        headline = "🧲 Mean-Reverting / Range Environment"
        detail   = f"Breakouts fail hone ka chance zyada; price POC ({fmt(amt['poc'], dec)}) aur VWAP ({fmt(amt['vwap'], dec)}) ki taraf khinch sakta hai."

    return headline, detail

def build_full_quant_snapshot(pair_key):
    info = ASSETS[pair_key]
    df_5m, df_1h, spot = get_synced_ohlc(pair_key)
    if df_5m is None or spot is None:
        return None

    regime = compute_regime_metrics(df_5m)
    amt    = compute_amt_value_area(df_5m, info["decimals"])
    win_ok, win_label = get_institutional_window(info["is_crypto"])

    if info["is_crypto"]:
        f_opt   = EXECUTOR.submit(fetch_btc_deribit_options, spot)
        f_extra = EXECUTOR.submit(fetch_btc_microstructure, df_5m)
    else:
        f_opt   = EXECUTOR.submit(fetch_gold_gld_options, spot)
        f_extra = EXECUTOR.submit(fetch_gold_macro_lead_lag, spot)

    snap = {
        "pair_key": pair_key,
        "info": info,
        "df_5m": df_5m,
        "df_1h": df_1h,
        "spot": spot,
        "regime": regime,
        "amt": amt,
        "options": f_opt.result(),
        "extra": f_extra.result(),
        "window_ok": win_ok,
        "window_label": win_label
    }
    snap["verdict_title"], snap["verdict_detail"] = build_analysis_verdict(snap)
    return snap

# =====================================================================
# 11. QUANT ANALYSIS CHART (CANDLES + VWAP + VALUE AREA + OPTIONS WALLS)
# =====================================================================
def generate_analysis_chart(snap):
    try:
        df   = snap["df_5m"].tail(72).copy()
        info = snap["info"]
        dec  = info["decimals"]
        amt  = snap["amt"]
        opt  = snap["options"]
        reg  = snap["regime"]
        spot = snap["spot"]

        fig = plt.figure(figsize=(10.5, 5.8), dpi=110, facecolor="#ffffff")
        ax  = fig.add_axes([0.02, 0.09, 0.87, 0.80], facecolor="#ffffff")

        n      = len(df)
        x      = np.arange(n)
        opens  = df["Open"].values.astype(float)
        highs  = df["High"].values.astype(float)
        lows   = df["Low"].values.astype(float)
        closes = df["Close"].values.astype(float)

        # Value Area + VWAP
        ax.axhspan(amt["val"], amt["vah"], color="#3b82f6", alpha=0.07, zorder=1)
        ax.axhline(amt["vah"],  color="#dc2626", linestyle="--", linewidth=0.9, alpha=0.8)
        ax.axhline(amt["poc"],  color="#f59e0b", linestyle="-",  linewidth=1.1, alpha=0.9)
        ax.axhline(amt["val"],  color="#059669", linestyle="--", linewidth=0.9, alpha=0.8)
        ax.axhline(amt["vwap"], color="#7c3aed", linestyle="-.", linewidth=1.1, alpha=0.9)

        ax.text(1, amt["vah"],  f" VAH ({fmt(amt['vah'], dec)})",   fontsize=7.5, fontweight="bold", color="#dc2626", va="bottom")
        ax.text(1, amt["poc"],  f" POC ({fmt(amt['poc'], dec)})",   fontsize=7.5, fontweight="bold", color="#b45309", va="bottom")
        ax.text(1, amt["val"],  f" VAL ({fmt(amt['val'], dec)})",   fontsize=7.5, fontweight="bold", color="#059669", va="top")
        ax.text(n * 0.45, amt["vwap"], f" VWAP ({fmt(amt['vwap'], dec)})", fontsize=7.5, fontweight="bold", color="#7c3aed", va="bottom")

        # Candlesticks
        bull  = closes >= opens
        bear  = ~bull
        span  = max(float(np.max(highs) - np.min(lows)), 1e-6)
        min_h = span * 0.004

        ax.vlines(x[bull], lows[bull], highs[bull], color="#089981", linewidth=1.1, zorder=4)
        ax.vlines(x[bear], lows[bear], highs[bear], color="#f23645", linewidth=1.1, zorder=4)
        ax.bar(x[bull], np.maximum(np.abs(closes[bull] - opens[bull]), min_h), bottom=np.minimum(opens[bull], closes[bull]), width=0.65, color="#089981", zorder=4)
        ax.bar(x[bear], np.maximum(np.abs(closes[bear] - opens[bear]), min_h), bottom=np.minimum(opens[bear], closes[bear]), width=0.65, color="#f23645", zorder=4)

        # Options Walls if nearby
        y_lo = min(float(np.min(lows)), amt["val"])
        y_hi = max(float(np.max(highs)), amt["vah"])
        if opt["ok"]:
            if opt["call_wall"] and y_lo <= opt["call_wall"] <= y_hi + span * 0.35:
                ax.axhline(opt["call_wall"], color="#991b1b", linestyle=":", linewidth=1.2)
                ax.text(n - 2, opt["call_wall"], f"OPT CALL WALL {fmt(opt['call_wall'], dec)}", fontsize=7.2, fontweight="bold", color="#991b1b", ha="right", va="bottom")
            if opt["put_wall"] and y_lo - span * 0.35 <= opt["put_wall"] <= y_hi:
                ax.axhline(opt["put_wall"], color="#065f46", linestyle=":", linewidth=1.2)
                ax.text(n - 2, opt["put_wall"], f"OPT PUT WALL {fmt(opt['put_wall'], dec)}", fontsize=7.2, fontweight="bold", color="#065f46", ha="right", va="top")

        ax.axhline(spot, color="#0f172a", linestyle=":", linewidth=0.9)
        ax.text(
            n + 0.5, spot, f" {fmt(spot, dec)} ", color="#ffffff", fontsize=8, fontweight="bold",
            va="center",
            bbox=dict(boxstyle="square,pad=0.2", facecolor="#089981" if closes[-1] >= opens[-1] else "#f23645", edgecolor="none"),
            clip_on=False
        )

        ax.set_ylim(y_lo - span * 0.12, y_hi + span * 0.12)
        ax.set_xlim(-1, n + 4)
        ax.yaxis.tick_right()
        ax.grid(True, linestyle="-", linewidth=0.45, color="#f0f3fa")
        for sp in ["top", "left"]:
            ax.spines[sp].set_visible(False)

        tick_pos = [2, int(n * 0.35), int(n * 0.68), n - 1]
        tick_lbl = [(df.index[i] + timedelta(hours=5, minutes=30)).strftime("%d %b %I:%M %p") for i in tick_pos]
        ax.set_xticks(tick_pos)
        ax.set_xticklabels(tick_lbl, fontsize=8)

        fig.text(0.02, 0.94, f"{info['mt5_name']} • INSTITUTIONAL ANALYSIS (5M AMT + REGIME + OPTIONS)", fontsize=10.2, fontweight="bold", color="#0f172a")
        fig.text(0.02, 0.905, f"Hurst: {reg['hurst']} | VR: {reg['vr']} | {reg['regime']} | {amt['state_label']}", fontsize=8.4, fontweight="bold", color="#334155")
        fig.text(0.02, 0.02, f"{snap['window_label']} | Analysis-Only Mode (No Trade Signals)", fontsize=8.2, color="#475569")

        buf = io.BytesIO()
        plt.savefig(buf, format="png", dpi=110, facecolor="#ffffff")
        plt.close(fig)
        buf.seek(0)
        return buf
    except Exception as e:
        print(f"Chart Error: {e}", flush=True)
        return None

# =====================================================================
# 12. TELEGRAM REPORTS & COMMAND HANDLER (ANALYSIS ONLY)
# =====================================================================
def format_analysis_caption(snap, is_regime_shift=False):
    info  = snap["info"]
    dec   = info["decimals"]
    reg   = snap["regime"]
    amt   = snap["amt"]
    opt   = snap["options"]
    extra = snap["extra"]

    tag = "🔔 <b>REGIME SHIFT UPDATE</b> — " if is_regime_shift else "🧠 "

    if info["is_crypto"]:
        driver_block = (
            f"📊 <b>BTC Derivatives Microstructure:</b>\n"
            f"• <b>OI Matrix (25M):</b> {extra['oi_matrix']} (<code>{extra['oi_change_pct']:+.2f}%</code>)\n"
            f"• <b>Funding Rate:</b> <code>{extra['funding_pct']:+.4f}%</code> ({extra['fund_note']})\n"
            f"• <b>Coinbase Spot Premium:</b> <code>${extra['cb_premium_usd']:+.2f}</code>\n\n"
        )
    else:
        driver_block = (
            f"🌍 <b>Gold Macro Lead-Lag & Basis:</b>\n"
            f"• <b>Macro Score:</b> {extra['label']}\n"
            f"• <b>1H Moves:</b> US10Y <code>{extra['tnx_chg']:+.2f}%</code> | DXY <code>{extra['dxy_chg']:+.2f}%</code> | USDJPY <code>{extra['jpy_chg']:+.2f}%</code>\n"
            f"• <b>EFP Basis (Futures - Spot):</b> <code>${extra['efp_basis']:+.2f}</code>\n\n"
        )

    opt_block = (
        f"🧲 <b>Options Positioning ({opt['source']}):</b>\n"
        f"• <b>Call Wall:</b> <code>{fmt(opt['call_wall'], dec)}</code> | <b>Put Wall:</b> <code>{fmt(opt['put_wall'], dec)}</code>\n"
        f"• <b>P/C OI Ratio:</b> <code>{opt['pcr']:.2f}</code> | {opt['gamma_regime']}\n\n"
        if opt["ok"] else
        f"🧲 <b>Options Positioning:</b> Standby\n\n"
    )

    return (
        f"{tag}<b>{info['mt5_name']} • MARKET ANALYSIS</b>\n"
        f"📍 <b>Live Spot:</b> <code>{fmt(snap['spot'], dec)}</code> | 🕒 {snap['window_label']}\n\n"
        f"📌 <b>Market Verdict:</b>\n"
        f"• {snap['verdict_title']}\n"
        f"• <i>{snap['verdict_detail']}</i>\n\n"
        f"📐 <b>Statistical Regime:</b> {reg['regime']}\n"
        f"• <b>Hurst:</b> <code>{reg['hurst']}</code> | <b>Variance Ratio:</b> <code>{reg['vr']}</code>\n\n"
        f"🏛️ <b>Auction Market Theory (AMT):</b>\n"
        f"• <b>State:</b> {amt['state_label']}\n"
        f"• <b>VAH / POC / VAL:</b> <code>{fmt(amt['vah'], dec)}</code> / <code>{fmt(amt['poc'], dec)}</code> / <code>{fmt(amt['val'], dec)}</code>\n"
        f"• <b>Session VWAP:</b> <code>{fmt(amt['vwap'], dec)}</code>\n\n"
        f"{driver_block}"
        f"{opt_block}"
        f"ℹ️ <i>Analysis Only — Final decision hamesha aapka hai.</i>"
    )

def send_analysis_report(pair_key, is_regime_shift=False):
    send_chat_action("upload_photo")
    snap = build_full_quant_snapshot(pair_key)
    if snap is None:
        send_tg_message(f"⚠️ {pair_key} data load nahi hua, 10 sec baad try karein.")
        return
    last_regime_seen[pair_key] = snap["regime"]["mode"]
    buf = generate_analysis_chart(snap)
    send_tg_photo(format_analysis_caption(snap, is_regime_shift=is_regime_shift), buf)

def send_quick_status():
    lines = ["🧠 <b>LIVE QUANT ANALYSIS SUMMARY (NO TRADES)</b>\n"]
    for p_key, info in ASSETS.items():
        snap = build_full_quant_snapshot(p_key)
        if snap is None:
            lines.append(f"🔹 <b>{info['mt5_name']}:</b> Data loading...")
            continue
        dec = info["decimals"]
        lines.append(
            f"🔹 <b>{info['mt5_name']}</b> (<code>{fmt(snap['spot'], dec)}</code>)\n"
            f"   • Regime: {snap['regime']['regime']} (H:<code>{snap['regime']['hurst']}</code>)\n"
            f"   • AMT: {snap['amt']['state_label']} | VWAP: <code>{fmt(snap['amt']['vwap'], dec)}</code>\n"
            f"   • Verdict: {snap['verdict_title']}\n"
        )
    lines.append("⚡ Commands: <code>/gold</code>, <code>/btc</code>, <code>/all</code>, <code>/status</code>")
    send_tg_message("\n".join(lines))

def flush_old_updates():
    global last_update_id
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        r = TELEGRAM_SESSION.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
            params={"timeout": 0},
            timeout=2.5
        ).json()
        if r.get("ok") and r.get("result"):
            last_update_id = r["result"][-1]["update_id"]
    except Exception:
        pass

def check_commands():
    global last_update_id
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
                send_quick_status()
            elif txt in ["/all", "all", "/quant", "quant", "/analysis", "analysis"]:
                send_analysis_report("XAU/USD")
                send_analysis_report("BTC/USD")
            else:
                for p_key, p_info in ASSETS.items():
                    if txt in p_info["cmd_keys"]:
                        send_analysis_report(p_key)
                        break
    except Exception:
        pass

# =====================================================================
# 13. BACKGROUND REGIME MONITOR (ANALYSIS ONLY)
# =====================================================================
def check_regime_shifts():
    if not AUTO_REGIME_ALERT:
        return
    for pair_key, info in ASSETS.items():
        check_commands()
        if (not info["is_crypto"]) and (not is_gold_market_open()):
            continue
        snap = build_full_quant_snapshot(pair_key)
        if snap is None:
            continue
        curr_mode = snap["regime"]["mode"]
        prev_mode = last_regime_seen.get(pair_key)
        if prev_mode is None:
            last_regime_seen[pair_key] = curr_mode
            continue
        # Sirf tab inform karo jab market CHOP se nikal kar TRENDING ya MEAN_REVERTING mein aaye
        if prev_mode == "CHOP" and curr_mode in ("TRENDING", "MEAN_REVERTING"):
            last_regime_seen[pair_key] = curr_mode
            buf = generate_analysis_chart(snap)
            send_tg_photo(format_analysis_caption(snap, is_regime_shift=True), buf)
        else:
            last_regime_seen[pair_key] = curr_mode

if __name__ == "__main__":
    print("Starting Institutional Analysis-Only Bot (BTC & Gold)...", flush=True)
    flush_old_updates()

    send_tg_message(
        "🧠 <b>QUANT ANALYSIS BOT ACTIVE (ANALYSIS ONLY · NO TRADES)</b>\n"
        "• <b>Markets:</b> XAUUSD & BTCUSD\n"
        "• <b>Data:</b> Hurst Regime + AMT (VAH/POC/VAL/VWAP) + Options Walls + Macro/OI Flow\n"
        "• <b>Commands:</b> <code>/gold</code>, <code>/btc</code>, <code>/all</code>, <code>/status</code>"
    )

    start_ts   = time.time()
    last_check = 0.0
    is_ci      = os.getenv("GITHUB_ACTIONS", "").lower() == "true"
    max_run    = 20400 if is_ci else 999999999

    while time.time() - start_ts < max_run:
        try:
            check_commands()
            if time.time() - last_check >= 60:
                check_regime_shifts()
                last_check = time.time()
            time.sleep(0.5)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"Loop Error: {e}", flush=True)
            time.sleep(3)
