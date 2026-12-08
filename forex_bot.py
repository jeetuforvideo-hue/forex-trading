import os
import io
import re
import csv
import sys
import math
import json
import html
import time
import uuid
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
# 1. CONFIGURATION (SNIPER + SNOWBALL COMPETITION ENGINE)
# =====================================================================
BOT_TOKEN          = os.getenv("BOT_TOKEN") or "YOUR_TELEGRAM_BOT_TOKEN"
CHAT_ID            = os.getenv("CHAT_ID") or "5610520408"
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY") or ""  # Optional free key

# Match-Trader (FundingPips) Official REST API
AUTO_TRADE_ENABLED    = os.getenv("AUTO_TRADE_ENABLED", "true").lower() == "true"
MATCH_TRADER_BASE_URL = (os.getenv("MATCH_TRADER_BASE_URL") or "https://trader-api.match-trader.com").rstrip("/")
MATCH_TRADER_TOKEN    = os.getenv("MATCH_TRADER_TOKEN") or "YOUR_MATCH_TRADER_TOKEN"

# Competition Drawdown & Dynamic Snowball Risk Rules (Base at $100k / $5k Daily Limit)
STARTING_CAPITAL_USD    = 100000.0
DAILY_LOSS_PCT_OF_START = 0.05     # Daily loss limit = 5% of start-of-day equity/balance
BASE_RISK_USD           = 1250.0   # Base risk (scales proportionally with 5% daily limit)
DEFENSE_RISK_USD        = 800.0    # Drops here if Daily PnL <= -40% of daily limit
BOOST_RISK_TIER1_USD    = 1600.0   # Unlocks when Total PnL >= +$3,000 and Daily PnL >= $0
BOOST_RISK_TIER2_USD    = 1920.0   # Unlocks when Total PnL >= +$8,000 and Daily PnL >= $0
HARD_MAX_RISK_USD       = 1920.0   # Base cap (38.4% of daily limit -> scales as daily limit grows)
HOUSE_MONEY_BOOST_PCT   = 0.35     # Adds 35% of intraday realized profit to same-day risk budget
MAX_ROOM_SINGLE_RISK    = 0.48     # Never risk >48% of remaining daily safe room on one trade
DAILY_STOP_LOSS_USD     = 5000.0   # Base 5% daily limit at $100k
DAILY_HARD_LOCK_USD     = 3800.0   # Base 76% hard lock (scales proportionally with daily limit)
OVERALL_MAX_LOSS_USD    = 10000.0
OVERALL_HARD_LOCK       = 8200.0   # Stops trading at -$8,200 overall loss
MAX_SPLIT_TICKETS       = 3        # Initial fill + up to 2 top-up tickets if per-ticket cap hit
FREE_MARGIN_BUF_PCT     = 0.18     # Always keep at least 18% of equity free after top-ups
OPPOSITE_DIR_LOCK_MIN   = 120      # Blocks instant BUY<->SELL flip for 120 mins ONLY after a loss/SL

# Sniper Quality & Snowball Pyramiding Rules
MIN_ADX_15M             = 19.0     # Blocks flat/choppy sideways markets
GRADE_A_RISK_MULT       = 0.70     # Grade A gets 70% risk; Grade A++ gets 100% risk
MAX_PYRAMID_LAYERS      = 3        # Up to 3 stacked layers per pair (only after prior layer BE-locked)
PYRAMID_STEP_MIN_R      = 0.80     # Price must advance >= 0.80R beyond last entry before stacking
PYRAMID_LAYER_MULTS     = {1: 1.00, 2: 0.75, 3: 0.60}

# Open Runner Targets & 4-Stage Wide Trailing (Captures 5R-8R Competition Moves)
MIN_RR_RATIO            = 2.00
TARGET_RR_RATIO         = 6.00     # Default open runner target
MAX_RR_CAP              = 8.00     # Ceiling for explosive trend sessions
TRAIL_S1_TRIGGER_R      = 1.15     # +1.15R -> Move SL to Entry +0.10R (Risk-Free + unlocks Pyramid)
TRAIL_S1_LOCK_R         = 0.10
TRAIL_S2_TRIGGER_R      = 2.00     # +2.00R -> Lock +1.00R profit
TRAIL_S2_LOCK_R         = 1.00
TRAIL_S3_TRIGGER_R      = 3.20     # +3.20R -> Lock +2.00R profit
TRAIL_S3_LOCK_R         = 2.00
TRAIL_S4_TRIGGER_R      = 4.50     # +4.50R+ -> Wide 15M swing runner trail (min +3.00R floor)
TRAIL_S4_FLOOR_R        = 3.00
ROLLOVER_LOCK_UTC_HR    = 23       # 23:35-23:58 UTC: tight-lock >= +1.2R winners before daily reset
ROLLOVER_LOCK_UTC_MIN   = 35

JOURNAL_CSV_PATH        = "master_trading_journal.csv"
STATE_JSON_PATH         = "bot_runtime_state.json"

ASSETS = {
    "XAU/USD": {
        "mt5_name": "XAUUSD",
        "broker_symbol": "XAUUSD",
        "symbol_aliases": ["XAUUSD", "XAU/USD", "GOLD"],
        "title": "Gold Spot / USD",
        "cmd_keys": ["/gold", "gold", "/xauusd", "xauusd"],
        "tv_tickers": ["ICMARKETS:XAUUSD", "PEPPERSTONE:XAUUSD", "OANDA:XAUUSD", "FOREXCOM:XAUUSD"],
        "tv_screener": "cfd",
        "yf_symbol": "GC=F",
        "smt_pair_name": "Silver (SI=F)",
        "smt_yf_symbol": "SI=F",
        "decimals": 2,
        "contract_size": 100.0,      # HARD-LOCKED: 1.00 XAUUSD lot = $100 per $1.00 move
        "spread_cost": 0.35,
        "max_live_spread": 1.00,     # Live Spread Guard (blocks rollover/news spike spreads)
        "slip_cushion": 0.45,
        "comm_per_lot": 3.00,
        "min_sl_dist": 4.50,
        "max_sl_dist": 12.00,
        "min_sl_atr_mult": 1.45,
        "sl_atr_buf": 0.45,
        "min_tp_dist": 9.00,
        "max_reachable_tp": 90.00,   # Supports up to 8R open Gold runners
        "min_lot": 0.01,
        "max_lot": 3.80,
        "is_crypto": False,
        "is_index": False
    },
    "BTC/USD": {
        "mt5_name": "BTCUSD",
        "broker_symbol": "BTCUSD",
        "symbol_aliases": ["BTCUSD", "BTC/USD", "BTCUSDT", "BITCOIN"],
        "title": "Bitcoin / USD",
        "cmd_keys": ["/btc", "btc", "/btcusd", "btcusd"],
        "tv_tickers": ["ICMARKETS:BTCUSD", "PEPPERSTONE:BTCUSD", "COINBASE:BTCUSD", "BINANCE:BTCUSDT"],
        "tv_screener": "crypto",
        "coinbase_symbol": "BTC-USD",
        "binance_symbol": "BTCUSDT",
        "yf_symbol": "BTC-USD",
        "smt_pair_name": "Ethereum (ETH)",
        "smt_yf_symbol": "ETH-USD",
        "decimals": 2,
        "contract_size": 1.0,        # HARD-LOCKED: 1.00 BTCUSD lot = $1 per $1.00 move
        "spread_cost": 25.00,
        "max_live_spread": 75.00,    # Live Spread Guard
        "slip_cushion": 35.00,
        "comm_per_lot": 3.00,
        "min_sl_dist": 380.00,
        "max_sl_dist": 1050.00,
        "min_sl_atr_mult": 2.30,
        "sl_atr_buf": 0.55,
        "min_tp_dist": 760.00,
        "max_reachable_tp": 8000.00, # Supports up to 8R open BTC runners
        "min_lot": 0.01,
        "max_lot": 3.00,
        "is_crypto": True,
        "is_index": False
    },
    "NDX100": {
        "mt5_name": "NDX100",
        "broker_symbol": "NDX100",
        "symbol_aliases": ["NDX100", "NAS100", "US100", "USTEC", "NASDAQ100", "NDX", "NASDAQ"],
        "title": "Nasdaq 100 / USD",
        "cmd_keys": ["/ndx", "ndx", "/ndx100", "ndx100", "/nas100", "nas100"],
        "tv_tickers": ["PEPPERSTONE:NAS100", "ICMARKETS:USTEC", "OANDA:NAS100USD", "CAPITALCOM:US100"],
        "tv_screener": "cfd",
        "yf_symbol": "NQ=F",
        "smt_pair_name": "S&P 500 (ES=F)",
        "smt_yf_symbol": "ES=F",
        "decimals": 2,
        "contract_size": 20.0,       # HARD-LOCKED: 1.00 NDX100 lot = $20 per 1.00 move ($0.20 per 0.01)
        "spread_cost": 1.80,
        "max_live_spread": 4.50,     # Live Spread Guard
        "slip_cushion": 2.50,
        "comm_per_lot": 1.00,
        "min_sl_dist": 25.00,
        "max_sl_dist": 120.00,
        "min_sl_atr_mult": 1.50,
        "sl_atr_buf": 0.45,
        "min_tp_dist": 50.00,
        "max_reachable_tp": 900.00,  # Supports up to 8R open NDX100 runners
        "min_lot": 0.01,
        "max_lot": 3.50,
        "is_crypto": False,
        "is_index": True
    }
}

# Caches & Runtime State
ohlc_cache              = {}
smt_cache               = {}
mt_symbol_cache         = {"ts": 0.0, "items": []}
mt_route_cache          = {"quote_idx": None, "candle_idx": None, "closed_idx": None}
macro_cache             = {"ts": 0.0, "data": {"tnx_chg": 0.0, "dxy_chg": 0.0, "jpy_chg": 0.0, "efp_basis": 0.0, "score": 0, "label": "⚪ Syncing"}}
btc_micro_cache         = {"ts": 0.0, "data": {"cb_premium_usd": 0.0, "funding_pct": 0.0, "oi_change_pct": 0.0, "oi_matrix": "⚪ Syncing", "score": 0}}
news_cache              = {"ts": 0.0, "events": []}
last_signal_candle      = {k: None for k in ASSETS}
last_skip_reason        = {k: "Initializing scanner..." for k in ASSETS}
pair_cooldown_until     = {k: datetime.min.replace(tzinfo=timezone.utc) for k in ASSETS}
last_trade_dir          = {k: None for k in ASSETS}
opposite_dir_lock_until = {k: datetime.min.replace(tzinfo=timezone.utc) for k in ASSETS}
last_update_id          = 0

broker_equity           = STARTING_CAPITAL_USD
broker_balance          = STARTING_CAPITAL_USD
broker_free_margin      = STARTING_CAPITAL_USD
day_start_equity        = STARTING_CAPITAL_USD
intraday_realized_pnl   = 0.0
daily_pnl_source        = "EST"
trades_today            = 0
losses_today            = 0
daily_pnl               = 0.0
total_pnl               = 0.0
open_trades             = []
closed_trades           = []

current_day_utc         = datetime.now(timezone.utc).date()

def get_dynamic_daily_limits():
    """
    Calculates today's 5% dynamic daily loss limit from start-of-day equity/balance,
    and scales the daily hard lock, base risk cap, and lot ceiling proportionally.
    """
    base_eq      = max(STARTING_CAPITAL_USD * 0.90, float(day_start_equity or STARTING_CAPITAL_USD))
    daily_limit  = round(base_eq * DAILY_LOSS_PCT_OF_START, 2)
    scale_factor = daily_limit / DAILY_STOP_LOSS_USD
    daily_lock   = round(DAILY_HARD_LOCK_USD * scale_factor, 2)
    hard_cap_tr  = round(HARD_MAX_RISK_USD * scale_factor, 2)
    return daily_limit, daily_lock, hard_cap_tr, scale_factor

# =====================================================================
# 2. MATCH-TRADER OFFICIAL REST API BRIDGE (SPREAD GUARD + AUTO SPLIT)
# =====================================================================
def _is_mt_token_ready():
    return bool(MATCH_TRADER_TOKEN and MATCH_TRADER_TOKEN != "YOUR_MATCH_TRADER_TOKEN")

def _mt_headers(with_idempotency=False):
    hdr = {
        "Authorization": f"Bearer {MATCH_TRADER_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json"
    }
    if with_idempotency:
        hdr["Idempotency-Key"] = str(uuid.uuid4())
    return hdr

def _norm_sym(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())

def _extract_list_from_payload(raw, keys):
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for k in keys:
            v = raw.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                nested = _extract_list_from_payload(v, keys)
                if nested is not None:
                    return nested
    return None

def mt_floor_volume(vol, vmin=0.01, vmax=100.0, vstep=0.01):
    try:
        vstep = max(float(vstep or 0.01), 0.001)
        vmin  = max(float(vmin or 0.01), vstep)
        vmax  = max(float(vmax or 100.0), vmin)
        v     = min(float(vol), vmax)
        if v < vmin - 1e-9:
            return None
        steps = math.floor(((v - vmin) + 1e-9) / vstep)
        res   = min(vmax, max(vmin, vmin + steps * vstep))
        step_str = f"{vstep:.4f}".rstrip("0")
        prec = len(step_str.split(".")[1]) if "." in step_str else 0
        return round(res, prec) if prec > 0 else float(int(res))
    except Exception:
        return None

def mt_fetch_all_symbols(force=False):
    if not _is_mt_token_ready():
        return []
    now_ts = time.time()
    if (not force) and mt_symbol_cache["items"] and (now_ts - mt_symbol_cache["ts"]) < 1800:
        return mt_symbol_cache["items"]
    try:
        r = HTTP_SESSION.get(
            f"{MATCH_TRADER_BASE_URL}/v1/symbols",
            headers=_mt_headers(with_idempotency=False),
            timeout=6.0
        )
        if r.status_code == 200 and r.content:
            items = _extract_list_from_payload(r.json(), ("symbols", "content", "data", "items", "result"))
            if items:
                mt_symbol_cache["items"] = items
                mt_symbol_cache["ts"] = now_ts
                return items
    except Exception as e:
        print(f"MT Symbols Fetch Warning: {e}", flush=True)
    return mt_symbol_cache["items"]

def mt_resolve_symbol_spec(pair_key, risk_scale_override=None):
    info = ASSETS[pair_key]
    _, _, _, scale = get_dynamic_daily_limits()
    eff_scale   = max(1.0, float(risk_scale_override) if risk_scale_override else scale)
    dyn_max_lot = round(info["max_lot"] * eff_scale, 2)
    fallback = {
        "symbol": info["broker_symbol"],
        "min_lot": info["min_lot"],
        "max_lot": dyn_max_lot,
        "step": 0.01,
        "digits": info["decimals"],
        "contract_size": info["contract_size"],
        "matched": False
    }
    items = mt_fetch_all_symbols()
    if not items:
        return fallback

    aliases = [_norm_sym(a) for a in info.get("symbol_aliases", [info["broker_symbol"]])]
    chosen = None

    for it in items:
        if not isinstance(it, dict):
            continue
        sym_raw = it.get("symbol") or it.get("name") or it.get("instrument") or ""
        if _norm_sym(sym_raw) in aliases:
            chosen = it
            break

    if chosen is None:
        for it in items:
            if not isinstance(it, dict):
                continue
            sym_n = _norm_sym(it.get("symbol") or it.get("name") or it.get("instrument") or "")
            if any(sym_n.startswith(a) for a in aliases):
                chosen = it
                break

    if chosen is None:
        return fallback

    sym_name    = str(chosen.get("symbol") or chosen.get("name") or info["broker_symbol"])
    vmin        = float(chosen.get("volumeMin") or chosen.get("minVolume") or chosen.get("minOrderVolume") or info["min_lot"])
    vmax_broker = float(chosen.get("volumeMax") or chosen.get("maxVolume") or chosen.get("maxOrderVolume") or dyn_max_lot)
    vstep       = float(chosen.get("volumeStep") or chosen.get("stepVolume") or chosen.get("volumeIncrement") or 0.01)
    digits      = int(chosen.get("pricePrecision") or chosen.get("digits") or info["decimals"])

    return {
        "symbol": sym_name,
        "min_lot": max(vmin, 0.01),
        "max_lot": min(vmax_broker, dyn_max_lot),
        "step": max(vstep, 0.01),
        "digits": digits,
        "contract_size": info["contract_size"],  # ALWAYS LOCKED (100.0 Gold, 1.0 BTC, 20.0 NDX100)
        "matched": True
    }

def _extract_quote_from_payload(raw, target_norm):
    def _parse_obj(obj):
        if not isinstance(obj, dict):
            return None
        bid = obj.get("bid") or obj.get("bidPrice") or obj.get("b")
        ask = obj.get("ask") or obj.get("askPrice") or obj.get("a")
        if bid is not None and ask is not None:
            try:
                bf, af = float(bid), float(ask)
                if bf > 0 and af > 0:
                    return {"bid": bf, "ask": af, "mid": (bf + af) / 2.0, "spread": max(af - bf, 0.0)}
            except Exception:
                return None
        return None

    direct = _parse_obj(raw)
    if direct:
        return direct

    if isinstance(raw, dict):
        for k, v in raw.items():
            if _norm_sym(k) == target_norm and isinstance(v, dict):
                q = _parse_obj(v)
                if q:
                    return q
        for key in ("quotes", "content", "data", "items", "result", "prices"):
            sub = raw.get(key)
            if sub is not None:
                found = _extract_quote_from_payload(sub, target_norm)
                if found:
                    return found

    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            sym = item.get("symbol") or item.get("instrument") or item.get("name") or ""
            if len(raw) == 1 or _norm_sym(sym) == target_norm:
                q = _parse_obj(item)
                if q:
                    return q
    return None

def mt_get_live_quote(broker_symbol, fallback_spread=0.35):
    if not _is_mt_token_ready():
        return None

    target_norm = _norm_sym(broker_symbol)
    routes = [
        (f"{MATCH_TRADER_BASE_URL}/v1/quotes", {"symbol": broker_symbol}),
        (f"{MATCH_TRADER_BASE_URL}/v1/quotes", {"symbols": broker_symbol}),
        (f"{MATCH_TRADER_BASE_URL}/v1/quotes/{broker_symbol}", None),
        (f"{MATCH_TRADER_BASE_URL}/v1/quotes", None),
    ]

    order = list(range(len(routes)))
    if mt_route_cache["quote_idx"] is not None:
        ci = mt_route_cache["quote_idx"]
        order = [ci] + [i for i in order if i != ci]

    for idx in order:
        url, params = routes[idx]
        try:
            r = HTTP_SESSION.get(
                url,
                params=params,
                headers=_mt_headers(with_idempotency=False),
                timeout=3.0
            )
            if r.status_code != 200 or not r.content:
                continue
            q = _extract_quote_from_payload(r.json(), target_norm)
            if q:
                mt_route_cache["quote_idx"] = idx
                return {**q, "source": "MT_QUOTES"}
        except Exception:
            continue

    df_c = mt_fetch_candles(broker_symbol, interval="M1", days_back=1, min_bars=1)
    if df_c is not None and not df_c.empty:
        mid = float(df_c["Close"].iloc[-1])
        half_sp = fallback_spread / 2.0
        return {"bid": mid - half_sp, "ask": mid + half_sp, "mid": mid, "spread": fallback_spread, "source": "MT_CANDLES"}
    return None

def _parse_mt_candles_payload(raw, min_bars=40):
    arr = _extract_list_from_payload(raw, ("candles", "content", "data", "items", "bars", "result"))
    if not arr or len(arr) < min_bars:
        return None
    rows = []
    for c in arr:
        if not isinstance(c, dict):
            continue
        t_val = c.get("time") or c.get("timestamp") or c.get("openTime") or c.get("t") or c.get("date")
        o_val = c.get("open") if c.get("open") is not None else c.get("o")
        h_val = c.get("high") if c.get("high") is not None else c.get("h")
        l_val = c.get("low")  if c.get("low")  is not None else c.get("l")
        c_val = c.get("close") if c.get("close") is not None else c.get("c")
        v_val = c.get("volume") if c.get("volume") is not None else (c.get("tickVolume") or c.get("v") or 0.0)
        if t_val is None or o_val is None or h_val is None or l_val is None or c_val is None:
            continue
        try:
            if isinstance(t_val, (int, float)):
                ts = pd.to_datetime(t_val, unit="ms" if t_val > 1e11 else "s", utc=True)
            else:
                ts = pd.to_datetime(str(t_val), utc=True)
            rows.append({
                "Date": ts,
                "Open": float(o_val),
                "High": float(h_val),
                "Low": float(l_val),
                "Close": float(c_val),
                "Volume": float(v_val or 0.0)
            })
        except Exception:
            continue
    if len(rows) < min_bars:
        return None
    df = pd.DataFrame(rows).set_index("Date")
    return sanitize_df(df, min_bars=min_bars)

def mt_fetch_candles(broker_symbol, interval="M5", days_back=5, min_bars=180):
    if not _is_mt_token_ready():
        return None
    now_u  = utc_now()
    t_to   = now_u.strftime("%Y-%m-%dT%H:%M:%SZ")
    t_from = (now_u - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tf_alt = "5m" if interval == "M5" else "1m"

    routes = [
        (f"{MATCH_TRADER_BASE_URL}/v1/candles", {"symbol": broker_symbol, "interval": interval, "from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/candles", {"symbol": broker_symbol, "timeframe": interval, "from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/candles/{broker_symbol}", {"interval": interval, "from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/candles", {"symbol": broker_symbol, "interval": tf_alt, "limit": 500}),
    ]

    order = list(range(len(routes)))
    if mt_route_cache["candle_idx"] is not None:
        ci = mt_route_cache["candle_idx"]
        order = [ci] + [i for i in order if i != ci]

    for idx in order:
        url, params = routes[idx]
        try:
            r = HTTP_SESSION.get(
                url,
                params=params,
                headers=_mt_headers(with_idempotency=False),
                timeout=4.5
            )
            if r.status_code != 200 or not r.content:
                continue
            df = _parse_mt_candles_payload(r.json(), min_bars=min_bars)
            if df is not None:
                mt_route_cache["candle_idx"] = idx
                return df
        except Exception:
            continue
    return None

def mt_get_open_positions():
    if not _is_mt_token_ready():
        return None
    try:
        r = HTTP_SESSION.get(
            f"{MATCH_TRADER_BASE_URL}/v1/positions",
            headers=_mt_headers(with_idempotency=False),
            timeout=4.5
        )
        if r.status_code == 200 and r.content:
            items = _extract_list_from_payload(r.json(), ("positions", "content", "data", "items", "result"))
            return items if items is not None else []
    except Exception:
        pass
    return None

def mt_get_closed_positions_today():
    if not _is_mt_token_ready():
        return None
    now_u     = utc_now()
    day_start = now_u.replace(hour=0, minute=0, second=0, microsecond=0)
    t_from    = day_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    t_to      = now_u.strftime("%Y-%m-%dT%H:%M:%SZ")

    routes = [
        (f"{MATCH_TRADER_BASE_URL}/v1/closed-positions", {"from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/closed-positions", {"fromDate": t_from, "toDate": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/closed-positions", None),
        (f"{MATCH_TRADER_BASE_URL}/v1/positions/closed", {"from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/history/closed-positions", {"from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/history/closed-positions", None),
    ]

    order = list(range(len(routes)))
    if mt_route_cache["closed_idx"] is not None:
        ci = mt_route_cache["closed_idx"]
        order = [ci] + [i for i in order if i != ci]

    list_keys = ("closedPositions", "positions", "content", "operations", "trades", "history", "data", "items", "records", "result")

    for idx in order:
        url, params = routes[idx]
        try:
            r = HTTP_SESSION.get(
                url,
                params=params,
                headers=_mt_headers(with_idempotency=False),
                timeout=4.0
            )
            if r.status_code != 200 or not r.content:
                continue
            raw = r.json()
            items = _extract_list_from_payload(raw, list_keys)
            if items is None:
                continue

            mt_route_cache["closed_idx"] = idx
            today_pnl    = 0.0
            today_cnt    = 0
            today_losses = 0

            for p in items:
                if not isinstance(p, dict):
                    continue
                ct = p.get("closeTime") or p.get("closedAt") or p.get("closeDate") or p.get("time") or p.get("updatedAt") or p.get("timestamp")
                if ct is not None:
                    try:
                        if isinstance(ct, (int, float)):
                            cdt = pd.to_datetime(ct, unit="ms" if ct > 1e11 else "s", utc=True)
                        else:
                            cdt = pd.to_datetime(str(ct), utc=True)
                        if cdt < day_start:
                            continue
                    except Exception:
                        pass

                net_p = p.get("netProfit")
                if net_p is not None:
                    net = float(net_p)
                else:
                    prof = float(p.get("profit") or p.get("realizedProfit") or p.get("pnl") or 0.0)
                    comm = float(p.get("commission") or 0.0)
                    swap = float(p.get("swap") or 0.0)
                    net  = prof + comm + swap

                today_pnl += net
                today_cnt += 1
                if net < -50.0:
                    today_losses += 1

            return {"realized_pnl": round(today_pnl, 2), "count": today_cnt, "losses": today_losses}
        except Exception:
            continue
    return None

def mt_check_account():
    if not AUTO_TRADE_ENABLED:
        return {"ok": False, "status": "⏸️ Auto-Trade OFF (Signal Only)", "equity": None, "balance": None, "free_margin": None, "margin": None, "daily_native": None, "access": "OFF"}
    if not _is_mt_token_ready():
        return {"ok": False, "status": "⚠️ MATCH_TRADER_TOKEN Not Set", "equity": None, "balance": None, "free_margin": None, "margin": None, "daily_native": None, "access": "NO_TOKEN"}
    try:
        r = HTTP_SESSION.get(
            f"{MATCH_TRADER_BASE_URL}/v1/account",
            headers=_mt_headers(with_idempotency=False),
            timeout=6.0
        )
        if r.status_code == 200:
            data   = r.json() if r.content else {}
            access = data.get("accessRight") or "FULL"
            bal    = data.get("balance")
            eq     = data.get("equity")
            fm     = data.get("freeMargin") or data.get("marginFree") or data.get("availableMargin")
            mgn    = data.get("margin") or data.get("usedMargin")
            d_nat  = None

            try:
                rs = HTTP_SESSION.get(
                    f"{MATCH_TRADER_BASE_URL}/v1/account-summary",
                    headers=_mt_headers(with_idempotency=False),
                    timeout=4.0
                )
                if rs.status_code == 200 and rs.content:
                    sd = rs.json()
                    if isinstance(sd, dict):
                        eq  = sd.get("equity") if sd.get("equity") is not None else eq
                        bal = sd.get("balance") if sd.get("balance") is not None else bal
                        fm  = (
                            sd.get("freeMargin")
                            if sd.get("freeMargin") is not None
                            else (sd.get("marginFree") if sd.get("marginFree") is not None else (sd.get("availableMargin") if sd.get("availableMargin") is not None else fm))
                        )
                        mgn = sd.get("margin") if sd.get("margin") is not None else (sd.get("usedMargin") if sd.get("usedMargin") is not None else mgn)
                        for dk in ("dailyProfit", "dayProfit", "todayProfit", "dailyPnl", "realizedProfitToday"):
                            if sd.get(dk) is not None:
                                d_nat = float(sd.get(dk))
                                break
            except Exception:
                pass

            eq_f  = float(eq) if eq is not None else None
            bal_f = float(bal) if bal is not None else None
            fm_f  = float(fm) if fm is not None else None
            mg_f  = float(mgn) if mgn is not None else None

            parts = [f"✅ CONNECTED ({access})"]
            if eq_f is not None:
                parts.append(f"Eq: ${eq_f:,.2f}")
            elif bal_f is not None:
                parts.append(f"Bal: ${bal_f:,.2f}")
            if fm_f is not None:
                parts.append(f"FreeMgn: ${fm_f:,.2f}")

            return {"ok": True, "status": " | ".join(parts), "equity": eq_f, "balance": bal_f, "free_margin": fm_f, "margin": mg_f, "daily_native": d_nat, "access": access}
        if r.status_code == 401:
            return {"ok": False, "status": "❌ 401 Invalid/Expired Token", "equity": None, "balance": None, "free_margin": None, "margin": None, "daily_native": None, "access": "401"}
        if r.status_code == 403:
            return {"ok": False, "status": "⚠️ 403 Account Read Scope Missing", "equity": None, "balance": None, "free_margin": None, "margin": None, "daily_native": None, "access": "403"}
        return {"ok": False, "status": f"⚠️ API Status {r.status_code}", "equity": None, "balance": None, "free_margin": None, "margin": None, "daily_native": None, "access": str(r.status_code)}
    except Exception as e:
        return {"ok": False, "status": f"⚠️ Connection Error: {str(e)[:80]}", "equity": None, "balance": None, "free_margin": None, "margin": None, "daily_native": None, "access": "ERR"}

def mt_modify_sl(position_id, new_sl_price, dec=2):
    if not AUTO_TRADE_ENABLED or not _is_mt_token_ready() or not position_id:
        return {"ok": False, "status": "Manual SL Update Required (No Position ID)"}

    url = f"{MATCH_TRADER_BASE_URL}/v1/positions/{position_id}"
    payload = {"slPrice": round(float(new_sl_price), dec)}

    try:
        r = HTTP_SESSION.patch(
            url,
            json=payload,
            headers=_mt_headers(with_idempotency=False),
            timeout=8.0
        )
        if r.status_code in (200, 201, 204):
            return {"ok": True, "status": f"✅ Match-Trader SL Updated to {round(float(new_sl_price), dec):,.{dec}f}"}

        err_msg = (r.text or "")[:120]
        try:
            err_j = r.json()
            if isinstance(err_j, dict):
                err_msg = f"{err_j.get('title', '')} - {err_j.get('detail', '')}".strip(" -")
        except Exception:
            pass
        return {"ok": False, "status": f"⚠️ SL Update Reject ({r.status_code}): {err_msg[:100]}"}
    except Exception as e:
        return {"ok": False, "status": f"⚠️ SL Update Error: {str(e)[:100]}"}

def mt_emergency_close_position(position_id):
    if not AUTO_TRADE_ENABLED or not _is_mt_token_ready() or not position_id:
        return False
    attempts = [
        ("DELETE", f"{MATCH_TRADER_BASE_URL}/v1/positions/{position_id}", None),
        ("POST",   f"{MATCH_TRADER_BASE_URL}/v1/positions/{position_id}/close", {}),
    ]
    for method, url, body in attempts:
        try:
            r = HTTP_SESSION.request(
                method,
                url,
                json=body,
                headers=_mt_headers(with_idempotency=(method == "POST")),
                timeout=8.0
            )
            if r.status_code in (200, 201, 204):
                return True
        except Exception:
            continue
    return False

def _submit_single_mt_order(broker_symbol, direction, try_vol, final_sl, final_tp, p_dec, c_size, comm_per_lot, hard_cap_usd, post_fill_cap, broker_entry, comment):
    url = f"{MATCH_TRADER_BASE_URL}/v1/positions"
    payload = {
        "symbol": str(broker_symbol),
        "side": direction.upper(),
        "volume": try_vol,
        "tpPrice": round(float(final_tp), p_dec),
        "slPrice": round(float(final_sl), p_dec),
        "comment": str(comment)[:32]
    }
    try:
        r = HTTP_SESSION.post(url, json=payload, headers=_mt_headers(with_idempotency=True), timeout=10.0)
    except Exception as e:
        return {"ok": False, "code": 0, "err": str(e)[:120]}

    if r.status_code in (200, 201):
        pos_id    = None
        real_fill = broker_entry
        exec_vol  = try_vol
        try:
            data = r.json()
            if isinstance(data, dict):
                inner  = data.get("data") if isinstance(data.get("data"), dict) else data
                pos_id = inner.get("id") or inner.get("positionId") or inner.get("orderId") or data.get("id")
                op_val = inner.get("openPrice") or inner.get("entryPrice") or inner.get("price")
                if op_val is not None and float(op_val) > 0:
                    real_fill = round(float(op_val), p_dec)
                vol_val = inner.get("volume")
                if vol_val is not None and float(vol_val) > 0:
                    exec_vol = float(vol_val)
            elif isinstance(data, (str, int)):
                pos_id = str(data)
        except Exception:
            txt = (r.text or "").strip().strip('"')
            if txt and len(txt) < 80:
                pos_id = txt

        live_positions = mt_get_open_positions()
        if live_positions:
            matched_p = None
            for p in live_positions:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id") or p.get("positionId") or "")
                if pos_id and pid == str(pos_id):
                    matched_p = p
                    break
            if matched_p is None:
                tn = _norm_sym(broker_symbol)
                same_sym = [p for p in live_positions if isinstance(p, dict) and _norm_sym(p.get("symbol") or "") == tn]
                if same_sym:
                    matched_p = same_sym[-1]
            if matched_p:
                pos_id = pos_id or matched_p.get("id") or matched_p.get("positionId")
                op_v   = matched_p.get("openPrice") or matched_p.get("entryPrice")
                if op_v is not None and float(op_v) > 0:
                    real_fill = round(float(op_v), p_dec)
                vv = matched_p.get("volume")
                if vv is not None and float(vv) > 0:
                    exec_vol = float(vv)

        actual_sl_dist   = abs(real_fill - final_sl)
        actual_fill_risk = round((actual_sl_dist * exec_vol * c_size) + (exec_vol * comm_per_lot), 2)
        sl_cap_note      = ""

        if actual_fill_risk > post_fill_cap and pos_id:
            safe_dist = max(0.5, (hard_cap_usd - (exec_vol * comm_per_lot)) / max(exec_vol * c_size, 1e-9))
            capped_sl = round(real_fill - safe_dist, p_dec) if direction.upper() == "BUY" else round(real_fill + safe_dist, p_dec)
            mod_res   = mt_modify_sl(pos_id, capped_sl, p_dec)
            if mod_res["ok"]:
                final_sl         = capped_sl
                actual_sl_dist   = abs(real_fill - final_sl)
                actual_fill_risk = round((actual_sl_dist * exec_vol * c_size) + (exec_vol * comm_per_lot), 2)
                sl_cap_note      = " [SL Auto-Capped]"
            elif actual_fill_risk > max(hard_cap_usd * 1.25, hard_cap_usd + 180.0):
                closed_ok = mt_emergency_close_position(pos_id)
                if closed_ok:
                    return {"ok": False, "code": 499, "err": f"Emergency Closed: Slip Risk ${actual_fill_risk:,.0f}"}
                sl_cap_note = f" ⚠️ HIGH SLIP ${actual_fill_risk:,.0f}"

        return {
            "ok": True,
            "code": r.status_code,
            "position_id": pos_id,
            "lot": exec_vol,
            "entry": real_fill,
            "sl": round(float(final_sl), p_dec),
            "tp": round(float(final_tp), p_dec),
            "risk_usd": actual_fill_risk,
            "note": sl_cap_note
        }

    err_msg = (r.text or "")[:180]
    try:
        err_j = r.json()
        if isinstance(err_j, dict):
            err_msg = f"{err_j.get('title', '')} - {err_j.get('detail', err_j.get('type', ''))}".strip(" -")
    except Exception:
        pass
    return {"ok": False, "code": r.status_code, "err": err_msg}

def mt_open_market_order(pair_key, direction, signal_entry, sl_dist, tp_dist, risk_budget_usd, dyn_hard_cap, dec=2, comment="MasterBot"):
    """
    HARD-LOCKED BROKER EXECUTION WITH LIVE SPREAD GUARD + AUTO SPLIT-ORDER.
    """
    info = ASSETS[pair_key]
    empty_res = {"ok": False, "status": "", "tickets": [], "total_lot": 0.0, "total_risk": 0.0, "broker_entry": None, "sl": None, "tp": None, "exec_note": ""}
    if not AUTO_TRADE_ENABLED:
        return {**empty_res, "status": "⏸️ Auto-Trade OFF (Signal Only)"}
    if not _is_mt_token_ready():
        return {**empty_res, "status": "⚠️ MATCH_TRADER_TOKEN Missing (Signal Only)"}

    eff_scale     = max(1.0, float(dyn_hard_cap) / HARD_MAX_RISK_USD)
    spec          = mt_resolve_symbol_spec(pair_key, risk_scale_override=eff_scale)
    broker_symbol = spec["symbol"]
    vmin          = spec["min_lot"]
    vmax          = spec["max_lot"]
    vstep         = spec["step"]
    p_dec         = spec["digits"]
    c_size        = float(info["contract_size"])
    comm_per_lot  = float(info["comm_per_lot"])
    slip_cushion  = float(info["slip_cushion"])

    live_q = mt_get_live_quote(broker_symbol, fallback_spread=info["spread_cost"])
    if not live_q:
        return {**empty_res, "status": "❌ Blocked: Match-Trader Live Quote Unavailable"}

    raw_spread = float(live_q.get("spread", 0.0))
    # LIVE SPREAD GUARD: blocks rollover/spike wide spreads
    if raw_spread > float(info["max_live_spread"]):
        return {
            **empty_res,
            "status": f"❌ Spread Guard: Live Spread {raw_spread:.2f} > Max {info['max_live_spread']:.2f} (Rollover/Spike Avoided)"
        }

    broker_entry = round(live_q["ask"] if direction.upper() == "BUY" else live_q["bid"], p_dec)
    live_spread  = max(raw_spread, info["spread_cost"])

    adverse_move = (broker_entry - signal_entry) if direction.upper() == "BUY" else (signal_entry - broker_entry)
    if adverse_move > (sl_dist * 0.35):
        return {**empty_res, "broker_entry": broker_entry, "status": f"❌ Blocked: Price Already Slipped {adverse_move:.2f} pts Against Entry"}

    if direction.upper() == "BUY":
        final_sl = round(broker_entry - sl_dist, p_dec)
        final_tp = round(broker_entry + tp_dist, p_dec)
    else:
        final_sl = round(broker_entry + sl_dist, p_dec)
        final_tp = round(broker_entry - tp_dist, p_dec)

    true_sl_dist = abs(broker_entry - final_sl)
    hard_cap_usd = min(float(risk_budget_usd), float(dyn_hard_cap))
    loss_per_lot = ((true_sl_dist + live_spread + slip_cushion) * c_size) + comm_per_lot
    start_vol    = mt_floor_volume(hard_cap_usd / max(loss_per_lot, 1e-9), vmin, vmax, vstep)

    if start_vol is None:
        return {**empty_res, "broker_entry": broker_entry, "sl": final_sl, "tp": final_tp, "status": f"❌ Blocked: Min lot {vmin} risks > ${hard_cap_usd:,.0f}"}

    while start_vol > vmin and ((start_vol * ((true_sl_dist + live_spread) * c_size + comm_per_lot)) > hard_cap_usd):
        next_v = mt_floor_volume(start_vol - vstep, vmin, vmax, vstep)
        if next_v is None or next_v >= start_vol:
            break
        start_vol = next_v

    acct_pre  = mt_check_account()
    fm_before = acct_pre.get("free_margin")
    eq_pre    = acct_pre.get("equity") or broker_equity

    multipliers      = [1.0, 0.80, 0.64, 0.50, 0.40, 0.30, 0.22, 0.15, 0.08, 0.0]
    tried_vols       = []
    first_reject_msg = ""
    last_err         = ""
    last_code        = 0
    fatal_kw         = ["market closed", "trading disabled", "not authorized", "forbidden", "symbol not found", "unknown symbol", "account disabled"]

    ticket_1      = None
    step_idx_hit  = 0
    post_fill_cap = round(hard_cap_usd * 1.03, 2)

    for idx, mult in enumerate(multipliers):
        target_v = vmin if mult == 0.0 else (start_vol * mult)
        try_vol  = mt_floor_volume(target_v, vmin, vmax, vstep)
        if try_vol is None or try_vol in tried_vols:
            continue

        pre_send_risk = (true_sl_dist * try_vol * c_size) + (try_vol * comm_per_lot)
        if pre_send_risk > round(hard_cap_usd * 1.02, 2):
            return {**empty_res, "broker_entry": broker_entry, "sl": final_sl, "tp": final_tp, "status": f"❌ Risk Lock Abort: ${pre_send_risk:,.0f} > ${hard_cap_usd:,.0f}"}

        tried_vols.append(try_vol)
        res = _submit_single_mt_order(
            broker_symbol, direction, try_vol, final_sl, final_tp,
            p_dec, c_size, comm_per_lot, hard_cap_usd, post_fill_cap, broker_entry, comment
        )
        if res["ok"]:
            ticket_1     = res
            step_idx_hit = idx
            break

        last_code = res["code"]
        last_err  = res["err"]
        if not first_reject_msg:
            first_reject_msg = f"{try_vol:.2f}L rejected ({last_code}): {last_err[:65]}"
        print(f"MT Order Reject ({broker_symbol} {direction} {try_vol}L, HTTP {last_code}): {last_err}", flush=True)

        low_err = last_err.lower()
        if (last_code in (409, 400)) and (not any(k in low_err for k in fatal_kw)) and (idx < len(multipliers) - 1):
            time.sleep(0.20)
            continue
        break

    if ticket_1 is None:
        last_tried = tried_vols[-1] if tried_vols else 0.0
        return {**empty_res, "broker_entry": broker_entry, "sl": final_sl, "tp": final_tp, "status": f"❌ Reject ({last_code}) [Tried: {last_tried:.2f}L]: {last_err[:115]}"}

    filled_tickets = [ticket_1]
    exec_notes     = []
    if first_reject_msg:
        exec_notes.append(first_reject_msg)

    vol_1 = float(ticket_1["lot"])
    if step_idx_hit > 0 and vol_1 < (start_vol * 0.85):
        acct_post = mt_check_account()
        fm_after  = acct_post.get("free_margin")
        eq_now    = acct_post.get("equity") or eq_pre

        margin_used_1  = (fm_before - fm_after) if (fm_before is not None and fm_after is not None and fm_before > fm_after) else None
        margin_per_lot = (margin_used_1 / vol_1) if (margin_used_1 is not None and margin_used_1 > 50.0 and vol_1 > 0) else None

        if margin_used_1 is not None and fm_after is not None:
            exec_notes.append(f"Mgn: ${margin_used_1:,.0f} used | ${fm_after:,.0f} free")

        suspicious_mult = bool(info["is_crypto"] and margin_per_lot is not None and margin_per_lot > (ticket_1["entry"] * 1.30))
        if suspicious_mult:
            exec_notes.append(f"⚠️ High Mgn/Lot (${margin_per_lot:,.0f}/L) — Split paused")
        else:
            fm_cur = fm_after
            for split_n in range(2, MAX_SPLIT_TICKETS + 1):
                total_vol_so_far  = sum(t["lot"] for t in filled_tickets)
                total_risk_so_far = sum(t["risk_usd"] for t in filled_tickets)
                rem_vol_needed    = start_vol - total_vol_so_far
                rem_risk_budget   = hard_cap_usd - total_risk_so_far

                if rem_vol_needed < max(vmin, start_vol * 0.12) or rem_risk_budget < 120.0:
                    break

                max_by_risk = mt_floor_volume(rem_risk_budget / max(loss_per_lot, 1e-9), vmin, vmax, vstep)
                if max_by_risk is None:
                    break

                cand_topup = min(rem_vol_needed, max_by_risk, vol_1)

                if fm_cur is not None and margin_per_lot is not None:
                    min_free_reserve = max(eq_now * FREE_MARGIN_BUF_PCT, 12000.0)
                    usable_fm        = max(0.0, fm_cur - min_free_reserve)
                    max_by_margin    = (usable_fm * 0.90) / margin_per_lot
                    cand_topup       = min(cand_topup, max_by_margin)
                elif "margin" in first_reject_msg.lower():
                    break

                topup_vol = mt_floor_volume(cand_topup, vmin, vmax, vstep)
                if topup_vol is None or topup_vol < max(vmin, start_vol * 0.10):
                    break

                q_now = mt_get_live_quote(broker_symbol, fallback_spread=info["spread_cost"])
                cur_ent = round(q_now["ask"] if direction.upper() == "BUY" else q_now["bid"], p_dec) if q_now else ticket_1["entry"]
                adv_mv  = (cur_ent - ticket_1["entry"]) if direction.upper() == "BUY" else (ticket_1["entry"] - cur_ent)
                if adv_mv > (true_sl_dist * 0.25):
                    exec_notes.append("Split skipped: price moved")
                    break

                top_ok = None
                for tv_m in (1.0, 0.65):
                    tv = mt_floor_volume(topup_vol * tv_m, vmin, vmax, vstep)
                    if tv is None:
                        continue
                    tr_cap = max(rem_risk_budget, 150.0)
                    r_top = _submit_single_mt_order(
                        broker_symbol, direction, tv, final_sl, final_tp,
                        p_dec, c_size, comm_per_lot, tr_cap, tr_cap + 45.0, cur_ent, f"{comment} #{split_n}"
                    )
                    if r_top["ok"]:
                        top_ok = r_top
                        break
                    time.sleep(0.18)

                if top_ok:
                    filled_tickets.append(top_ok)
                    if fm_cur is not None and margin_per_lot is not None:
                        fm_cur = max(0.0, fm_cur - (top_ok["lot"] * margin_per_lot))
                else:
                    break

    tot_lot  = round(sum(t["lot"] for t in filled_tickets), 2)
    tot_risk = round(sum(t["risk_usd"] for t in filled_tickets), 2)
    avg_ent  = round(sum(t["entry"] * t["lot"] for t in filled_tickets) / max(tot_lot, 1e-9), p_dec)
    ids_txt  = ", ".join([str(t["position_id"] or "OK") for t in filled_tickets])

    if len(filled_tickets) > 1:
        tag = f" [Split x{len(filled_tickets)}: {tot_lot:.2f}L]"
    elif step_idx_hit > 0:
        tag = f" [Broker-Cap: {tot_lot:.2f}L / {start_vol:.2f}L]"
    else:
        tag = ""

    return {
        "ok": True,
        "status": f"✅ AUTO-EXECUTED (ID: {ids_txt}){tag}{ticket_1.get('note', '')}",
        "tickets": filled_tickets,
        "total_lot": tot_lot,
        "total_risk": tot_risk,
        "broker_entry": avg_ent,
        "sl": ticket_1["sl"],
        "tp": ticket_1["tp"],
        "exec_note": " | ".join(exec_notes)
    }

# =====================================================================
# 3. REAL BROKER STATE SYNC (LOSS-ONLY ANTI-FLIP + REALIZED HOUSE-MONEY)
# =====================================================================
def save_local_state():
    try:
        payload = {
            "day_utc": str(current_day_utc),
            "day_start_equity": day_start_equity,
            "trades_today": trades_today,
            "losses_today": losses_today,
            "open_trades": open_trades,
            "last_trade_dir": last_trade_dir,
            "opposite_dir_lock_until": {k: v.isoformat() for k, v in opposite_dir_lock_until.items()}
        }
        with open(STATE_JSON_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass

def load_local_state():
    global day_start_equity, trades_today, losses_today, open_trades
    if not os.path.isfile(STATE_JSON_PATH):
        return
    try:
        with open(STATE_JSON_PATH, "r", encoding="utf-8") as f:
            st = json.load(f)
        if st.get("day_utc") == str(current_day_utc):
            day_start_equity = float(st.get("day_start_equity", STARTING_CAPITAL_USD))
            trades_today     = int(st.get("trades_today", 0))
            losses_today     = int(st.get("losses_today", 0))
        if isinstance(st.get("open_trades"), list):
            open_trades = st["open_trades"]
        if isinstance(st.get("last_trade_dir"), dict):
            for k in ASSETS:
                if k in st["last_trade_dir"]:
                    last_trade_dir[k] = st["last_trade_dir"][k]
        if isinstance(st.get("opposite_dir_lock_until"), dict):
            for k in ASSETS:
                raw_t = st["opposite_dir_lock_until"].get(k)
                if raw_t:
                    try:
                        opposite_dir_lock_until[k] = datetime.fromisoformat(raw_t).astimezone(timezone.utc)
                    except Exception:
                        pass
    except Exception:
        pass

def _match_pair_key_from_broker_sym(sym_str):
    sn = _norm_sym(sym_str)
    for pk, info in ASSETS.items():
        aliases = [_norm_sym(a) for a in info.get("symbol_aliases", [info["broker_symbol"]])]
        if sn in aliases or any(sn.startswith(a) for a in aliases):
            return pk
    return None

def sync_broker_account_and_positions(startup=False):
    global broker_equity, broker_balance, broker_free_margin, day_start_equity
    global intraday_realized_pnl, total_pnl, daily_pnl, daily_pnl_source
    global trades_today, losses_today, open_trades

    if not _is_mt_token_ready():
        return

    acct = mt_check_account()
    if acct["ok"]:
        if acct["equity"] is not None:
            broker_equity = float(acct["equity"])
        if acct["balance"] is not None:
            broker_balance = float(acct["balance"])
        if acct["free_margin"] is not None:
            broker_free_margin = float(acct["free_margin"])
        total_pnl = round(broker_equity - STARTING_CAPITAL_USD, 2)
        if startup and not os.path.isfile(STATE_JSON_PATH):
            day_start_equity = broker_balance

    floating_pnl = round(broker_equity - broker_balance, 2)
    hist_today   = mt_get_closed_positions_today()

    if hist_today is not None:
        intraday_realized_pnl = float(hist_today["realized_pnl"])
        daily_pnl             = round(intraday_realized_pnl + floating_pnl, 2)
        daily_pnl_source      = "MT_HIST"
        trades_today          = max(trades_today, hist_today["count"])
        losses_today          = max(losses_today, hist_today["losses"])
        calc_start            = round(broker_balance - intraday_realized_pnl, 2)
        if calc_start > 0:
            day_start_equity = calc_start
    elif acct.get("daily_native") is not None:
        intraday_realized_pnl = float(acct["daily_native"])
        daily_pnl             = round(intraday_realized_pnl + floating_pnl, 2)
        daily_pnl_source      = "MT_SUMMARY"
    else:
        intraday_realized_pnl = round(broker_balance - day_start_equity, 2)
        est_daily             = round(broker_equity - day_start_equity, 2)
        daily_pnl             = min(est_daily, total_pnl) if total_pnl < 0 else est_daily
        daily_pnl_source      = "SESSION_EST"

    live_pos = mt_get_open_positions()
    if live_pos is None:
        return

    live_by_id = {}
    for p in live_pos:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("positionId") or "")
        if pid:
            live_by_id[pid] = p

    for tr in list(open_trades):
        pid = str(tr.get("mt_position_id") or "")
        if pid and pid not in live_by_id:
            open_trades.remove(tr)
            pair_cooldown_until[tr["pair_key"]] = utc_now() + timedelta(minutes=8)
            last_trade_dir[tr["pair_key"]]      = tr.get("direction")

            # SMART ANTI-FLIP: Trigger 120m opposite-dir lock ONLY if trade had NOT reached BE (loss/SL)
            if not tr.get("be_locked", False):
                opposite_dir_lock_until[tr["pair_key"]] = utc_now() + timedelta(minutes=OPPOSITE_DIR_LOCK_MIN)
                exit_tag = "🛑 Closed (Pre-BE / SL — 120m Anti-Flip ON)"
            else:
                exit_tag = "✅ Closed (BE / Trailing Profit — Reversal Unlocked)"

            send_tg_message(
                f"📌 <b>POSITION CLOSED — {esc(tr['mt5_name'])} (L{tr.get('pyramid_layer', 1)} · {tr['lot']:.2f}L)</b>\n"
                f"ℹ️ {exit_tag}\n"
                f"💰 <b>Live Equity:</b> <code>${broker_equity:,.2f}</code> | <b>Daily PnL ({daily_pnl_source}):</b> <code>${daily_pnl:+,.2f}</code>"
            )

    tracked_ids = {str(t.get("mt_position_id") or "") for t in open_trades}
    for pid, p in live_by_id.items():
        if pid in tracked_ids:
            continue
        pk = _match_pair_key_from_broker_sym(p.get("symbol") or "")
        if not pk:
            continue
        info   = ASSETS[pk]
        dec    = info["decimals"]
        side   = str(p.get("side") or p.get("type") or "BUY").upper()
        dir_s  = "BUY" if "BUY" in side else "SELL"
        entry  = round(float(p.get("openPrice") or p.get("entryPrice") or 0.0), dec)
        sl_px  = round(float(p.get("slPrice") or p.get("stopLoss") or 0.0), dec)
        tp_px  = round(float(p.get("tpPrice") or p.get("takeProfit") or 0.0), dec)
        vol    = round(float(p.get("volume") or 0.01), 2)
        if entry <= 0:
            continue

        sl_dist    = abs(entry - sl_px) if sl_px > 0 else info["min_sl_dist"]
        tp_dist    = abs(tp_px - entry) if tp_px > 0 else round(sl_dist * TARGET_RR_RATIO, dec)
        c_size     = float(info["contract_size"])
        risk_u     = round((sl_dist * vol * c_size) + (vol * info["comm_per_lot"]), 2)
        be_already = (dir_s == "BUY" and sl_px >= entry) or (dir_s == "SELL" and sl_px > 0 and sl_px <= entry)

        existing_layers = len({t.get("pyramid_layer", 1) for t in open_trades if t["pair_key"] == pk})
        last_trade_dir[pk] = dir_s
        open_trades.append({
            "pair_key": pk,
            "mt5_name": info["mt5_name"],
            "broker_symbol": str(p.get("symbol") or info["broker_symbol"]),
            "mt_position_id": pid,
            "direction": dir_s,
            "setup_source": "SYNCED",
            "grade": "A",
            "pyramid_layer": existing_layers + 1,
            "entry": entry,
            "sl": sl_px,
            "initial_sl_dist": max(sl_dist, info["min_sl_dist"]),
            "sl_dist": sl_dist,
            "tp2": tp_px if tp_px > 0 else (entry + tp_dist if dir_s == "BUY" else entry - tp_dist),
            "tp_dist": tp_dist,
            "tp_reason": "Broker-Synced Runner",
            "actual_rr": round(tp_dist / max(sl_dist, 1e-6), 2),
            "lot": vol,
            "risk_usd": 0.0 if be_already else risk_u,
            "reward_usd": round(tp_dist * vol * c_size, 2),
            "trail_stage": 1 if be_already else 0,
            "be_locked": be_already,
            "rollover_locked": False
        })
        print(f"Synced Live Broker Position: {pk} {dir_s} {vol}L @ {entry} (ID: {pid}, Risk: ${risk_u:,.2f})", flush=True)

    save_local_state()

# =====================================================================
# 4. TIMEZONE, ALL-SESSION ACTIVE & HIGH-IMPACT USD NEWS FILTER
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
    ny_hr   = ny_dt.hour + ny_dt.minute / 60.0
    ny_min  = ny_dt.minute

    if (not is_crypto) and (not is_gold_market_open()):
        return {"active": False, "killzone": "Weekend Closed", "silver_bullet": "Inactive", "macro": "Standby", "inst_window": "Weekend Closed"}

    if 2.0 <= ny_hr < 6.0:
        kz = "🔥 London Session (02:00–06:00 NY)"
    elif 8.0 <= ny_hr < 12.0:
        kz = "🔥 NY AM Session (08:00–12:00 NY)"
    elif 13.5 <= ny_hr < 16.0:
        kz = "🟢 NY PM Session (13:30–16:00 NY)"
    elif 12.0 <= ny_hr < 13.5:
        kz = "🟡 NY Lunch (Active)"
    elif 20.0 <= ny_hr or ny_hr < 2.0:
        kz = "🌏 Asian Session (Active)"
    else:
        kz = "🌐 All-Session Active"

    if 3.0 <= ny_hr < 4.0:
        sb = "🎯 London Silver Bullet"
    elif 10.0 <= ny_hr < 11.0:
        sb = "🎯 NY AM Silver Bullet"
    elif 14.0 <= ny_hr < 15.0:
        sb = "🎯 NY PM Silver Bullet"
    else:
        sb = "Inactive"

    in_macro  = (ny_min >= 50 or ny_min <= 10)
    macro_txt = "⚡ ACTIVE ICT MACRO" if in_macro else "Standby"
    inst_w    = "24x5 Market Flow" if not is_crypto else "24x7 Crypto Flow"

    return {"active": True, "killzone": kz, "silver_bullet": sb, "macro": macro_txt, "inst_window": inst_w}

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
# 5. TELEGRAM HELPERS
# =====================================================================
def esc(val):
    return html.escape(str(val), quote=False) if val is not None else ""

def strip_html_tags(text):
    return html.unescape(re.sub(r"<[^>]+>", "", str(text)))

def send_chat_action(action="upload_photo", target_chat_id=CHAT_ID):
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        TELEGRAM_SESSION.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendChatAction", json={"chat_id": target_chat_id, "action": action}, timeout=2.0)
    except Exception:
        pass

def send_tg_message(text, target_chat_id=CHAT_ID):
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        print(f"\n[TG MSG]\n{text}\n", flush=True)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r = TELEGRAM_SESSION.post(url, json={"chat_id": target_chat_id, "text": text, "parse_mode": "HTML"}, timeout=6)
        if r.status_code == 200 and r.json().get("ok"):
            return
        TELEGRAM_SESSION.post(url, json={"chat_id": target_chat_id, "text": strip_html_tags(text)}, timeout=6)
    except Exception as e:
        print(f"TG Message Error: {e}", flush=True)

def send_tg_photo(caption_html, img_buf, target_chat_id=CHAT_ID):
    if img_buf is None or not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        send_tg_message(caption_html, target_chat_id)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    photo_bytes = img_buf.getvalue()
    plain_cap   = strip_html_tags(caption_html)
    try:
        if len(caption_html) <= 1020:
            r = TELEGRAM_SESSION.post(url, data={"chat_id": target_chat_id, "caption": caption_html, "parse_mode": "HTML"}, files={"photo": ("master_signal.png", photo_bytes, "image/png")}, timeout=10)
            if r.status_code == 200 and r.json().get("ok"):
                return
        if len(plain_cap) <= 1020:
            r2 = TELEGRAM_SESSION.post(url, data={"chat_id": target_chat_id, "caption": plain_cap}, files={"photo": ("master_signal.png", photo_bytes, "image/png")}, timeout=10)
            if r2.status_code == 200 and r2.json().get("ok"):
                return
        TELEGRAM_SESSION.post(url, data={"chat_id": target_chat_id}, files={"photo": ("master_signal.png", photo_bytes, "image/png")}, timeout=10)
        send_tg_message(caption_html, target_chat_id)
    except Exception as e:
        print(f"TG Photo Error: {e}", flush=True)
        send_tg_message(caption_html, target_chat_id)

def fmt(val, dec=2):
    return "N/A" if val is None else f"{float(val):,.{dec}f}"

def log_trade_csv(tr, result_label, pnl_usd, r_mult):
    row = {
        "Time_IST": ist_now().strftime("%Y-%m-%d %I:%M %p"),
        "Asset": tr["mt5_name"],
        "Engine": tr.get("setup_source", "SMC+ICT"),
        "Grade": tr.get("grade", "A"),
        "Layer": tr.get("pyramid_layer", 1),
        "Direction": tr["direction"],
        "SL_Reason": tr.get("sl_reason", "Protected Structure"),
        "Target_Reason": tr.get("tp_reason", "Open Runner"),
        "Entry": tr["entry"],
        "SL": tr["sl"],
        "TP2": tr["tp2"],
        "Lot": tr["lot"],
        "MT_Pos_ID": tr.get("mt_position_id") or "",
        "Result": result_label,
        "R": f"{r_mult:+.2f}R",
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
# 6. CLEAN ZERO-BASIS-SHIFT OHLC ENGINE + ADX CHOP FILTER
# =====================================================================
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
    df["Volume"] = pd.to_numeric(df["Volume"], errors="coerce").fillna(0.0) if "Volume" in df.columns else 0.0
    df.dropna(subset=["Open", "High", "Low", "Close"], inplace=True)
    df = df[df["Close"] > 0]
    return df[["Open", "High", "Low", "Close", "Volume"]] if len(df) >= min_bars else None

def fetch_twelvedata_5m(symbol="XAU/USD", limit=450):
    if not TWELVEDATA_API_KEY:
        return None
    try:
        r = HTTP_SESSION.get(
            "https://api.twelvedata.com/time_series",
            params={"symbol": symbol, "interval": "5min", "outputsize": limit, "timezone": "UTC", "apikey": TWELVEDATA_API_KEY},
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
        r = HTTP_SESSION.get(f"https://api.exchange.coinbase.com/products/{cb_product}/candles", params={"granularity": 300}, timeout=3.5)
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
    info      = ASSETS[pair_key]
    now       = utc_now()
    bucket_5m = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
    cached    = ohlc_cache.get(pair_key)

    spec      = mt_resolve_symbol_spec(pair_key)
    mt_future = EXECUTOR.submit(mt_get_live_quote, spec["symbol"], info["spread_cost"])

    df_5m    = None
    feed_src = cached["feed_src"] if cached else "UNKNOWN"

    if cached and cached["bucket_5m"] == bucket_5m and (time.time() - cached["ts"]) < 290:
        df_5m = cached["df_5m"].copy()
    else:
        df_mt = mt_fetch_candles(spec["symbol"], interval="M5", days_back=5, min_bars=180)
        if df_mt is not None:
            df_5m    = df_mt.tail(450).copy()
            feed_src = "MT_NATIVE"
        else:
            if info["is_crypto"]:
                df_5m    = fetch_crypto_5m_ohlc("BTC-USD", "BTCUSDT", 450)
                feed_src = "CRYPTO_ANCHORED"
            elif info.get("is_index"):
                df_5m    = fetch_twelvedata_5m("NDX", 450)
                feed_src = "TWELVEDATA_ANCHORED"
                if df_5m is None:
                    try:
                        raw      = yf.Ticker(info["yf_symbol"]).history(period="5d", interval="5m", auto_adjust=False)
                        df_5m    = sanitize_df(raw)
                        feed_src = "YF_ANCHORED"
                    except Exception:
                        df_5m = None
            else:
                df_5m    = fetch_twelvedata_5m("XAU/USD", 450)
                feed_src = "TWELVEDATA_ANCHORED"
                if df_5m is None:
                    try:
                        raw      = yf.Ticker(info["yf_symbol"]).history(period="5d", interval="5m", auto_adjust=False)
                        df_5m    = sanitize_df(raw)
                        feed_src = "YF_ANCHORED"
                    except Exception:
                        df_5m = None

            mt_q_init = mt_future.result()
            if df_5m is not None and mt_q_init and mt_q_init["mid"] > 0:
                raw_cl = float(df_5m["Close"].iloc[-1])
                basis  = mt_q_init["mid"] - raw_cl
                if abs(basis) < mt_q_init["mid"] * 0.08 and abs(basis) > 0:
                    for c in ["Open", "High", "Low", "Close"]:
                        df_5m[c] = df_5m[c] + basis

        if df_5m is not None:
            ohlc_cache[pair_key] = {"ts": time.time(), "bucket_5m": bucket_5m, "df_5m": df_5m.copy(), "feed_src": feed_src}

    if df_5m is None:
        return None, None, None, None, "ERR"

    mt_quote = mt_future.result()
    spot     = mt_quote["mid"] if (mt_quote and mt_quote["mid"] > 0) else float(df_5m["Close"].iloc[-1])

    ts = pd.Timestamp(bucket_5m)
    if ts in df_5m.index:
        df_5m.loc[ts, "High"]  = max(float(df_5m.loc[ts, "High"]), spot)
        df_5m.loc[ts, "Low"]   = min(float(df_5m.loc[ts, "Low"]), spot)
        df_5m.loc[ts, "Close"] = spot
    elif ts > df_5m.index[-1]:
        prev_cl  = float(df_5m["Close"].iloc[-1])
        vol_fill = float(df_5m["Volume"].iloc[-1])
        row = pd.DataFrame(
            [{"Open": prev_cl, "High": max(prev_cl, spot), "Low": min(prev_cl, spot), "Close": spot, "Volume": vol_fill}],
            index=pd.DatetimeIndex([ts])
        )
        df_5m = pd.concat([df_5m, row]).sort_index()

    if pair_key in ohlc_cache:
        ohlc_cache[pair_key]["df_5m"] = df_5m.copy()

    df_15m = df_5m.resample("15min").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna()
    df_1h  = df_5m.resample("1h").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna()
    return df_5m, df_15m, df_1h, spot, feed_src

def compute_atr(df, period=14):
    hl = df["High"] - df["Low"]
    hc = np.abs(df["High"] - df["Close"].shift())
    lc = np.abs(df["Low"] - df["Close"].shift())
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    return float(tr.rolling(period).mean().bfill().iloc[-1])

def compute_adx(df, period=14):
    """Wilder-smoothed ADX to detect genuine trend strength and filter flat chop."""
    if df is None or len(df) < (period * 2 + 2):
        return 25.0
    try:
        high = df["High"].astype(float)
        low  = df["Low"].astype(float)
        cl   = df["Close"].astype(float)

        up_move = high - high.shift(1)
        dn_move = low.shift(1) - low
        plus_dm  = pd.Series(np.where((up_move > dn_move) & (up_move > 0), up_move, 0.0), index=df.index)
        minus_dm = pd.Series(np.where((dn_move > up_move) & (dn_move > 0), dn_move, 0.0), index=df.index)

        tr = pd.concat([
            high - low,
            (high - cl.shift(1)).abs(),
            (low - cl.shift(1)).abs()
        ], axis=1).max(axis=1)

        atr_s   = tr.ewm(alpha=1.0 / period, adjust=False).mean().replace(0, np.nan)
        plus_di = 100.0 * (plus_dm.ewm(alpha=1.0 / period, adjust=False).mean() / atr_s)
        minus_di = 100.0 * (minus_dm.ewm(alpha=1.0 / period, adjust=False).mean() / atr_s)

        denom = (plus_di + minus_di).replace(0, np.nan)
        dx    = (100.0 * (plus_di - minus_di).abs() / denom).fillna(0.0)
        adx   = dx.ewm(alpha=1.0 / period, adjust=False).mean()
        val   = float(adx.iloc[-1])
        return round(val, 1) if np.isfinite(val) else 25.0
    except Exception:
        return 25.0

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
# 7. SNIPER SMC + ICT + 15M TREND-STRENGTH & 5-PATTERN CANDLE ENGINE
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

    pd_zone = f"🔴 PREMIUM ({pos_pct:.0f}%)" if pos_pct > 55.0 else (f"🟢 DISCOUNT ({pos_pct:.0f}%)" if pos_pct < 45.0 else f"⚪ EQUILIBRIUM ({pos_pct:.0f}%)")

    bull_ote_hi = round(dr_high - dr_rng * 0.618, dec)
    bull_ote_lo = round(dr_high - dr_rng * 0.786, dec)
    bear_ote_lo = round(dr_low + dr_rng * 0.618, dec)
    bear_ote_hi = round(dr_low + dr_rng * 0.786, dec)

    intra_win = df_15m.iloc[-21:-1] if len(df_15m) >= 22 else df_15m.iloc[:-1]
    i_hi, i_lo = float(intra_win["High"].max()), float(intra_win["Low"].min())
    i_rng = max(i_hi - i_lo, 1e-6)
    in_intra_bull_ote = bool((i_hi - i_rng * 0.786) <= spot <= (i_hi - i_rng * 0.50))
    in_intra_bear_ote = bool((i_lo + i_rng * 0.50) <= spot <= (i_lo + i_rng * 0.786))

    ema20_1h = float(sub_1h["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
    ema50_1h = float(sub_1h["Close"].ewm(span=50, adjust=False).mean().iloc[-1])
    c1h      = float(sub_1h["Close"].iloc[-1])

    if len(sw1h_h) >= 2 and len(sw1h_l) >= 2:
        hh = sw1h_h[-1]["price"] > sw1h_h[-2]["price"]
        hl = sw1h_l[-1]["price"] > sw1h_l[-2]["price"]
        lh = sw1h_h[-1]["price"] < sw1h_h[-2]["price"]
        ll = sw1h_l[-1]["price"] < sw1h_l[-2]["price"]
        if c1h > ema20_1h and ((hh and hl) or (ema20_1h > ema50_1h and c1h > ema50_1h)) and not (lh and ll):
            h1_bias = "BULLISH"
        elif c1h < ema20_1h and ((lh and ll) or (ema20_1h < ema50_1h and c1h < ema50_1h)) and not (hh and hl):
            h1_bias = "BEARISH"
        else:
            h1_bias = "RANGING"
    else:
        if c1h > ema20_1h and ema20_1h >= ema50_1h:
            h1_bias = "BULLISH"
        elif c1h < ema20_1h and ema20_1h <= ema50_1h:
            h1_bias = "BEARISH"
        else:
            h1_bias = "RANGING"

    # SNIPER 15M TREND-STRENGTH: EMA20 vs EMA50 + EMA20 slope + Wilder ADX
    sub_15_bias  = df_15m.iloc[:-1] if len(df_15m) > 25 else df_15m
    ema20_15_ser = sub_15_bias["Close"].ewm(span=20, adjust=False).mean()
    ema50_15_ser = sub_15_bias["Close"].ewm(span=50, adjust=False).mean()
    ema20_15m    = float(ema20_15_ser.iloc[-1])
    ema20_15m_p3 = float(ema20_15_ser.iloc[-4]) if len(ema20_15_ser) >= 4 else ema20_15m
    ema50_15m    = float(ema50_15_ser.iloc[-1])
    c15          = float(sub_15_bias["Close"].iloc[-1])
    adx_15m      = compute_adx(sub_15_bias, 14)

    if c15 > ema20_15m and (ema20_15m >= ema50_15m or ema20_15m > ema20_15m_p3):
        m15_bias = "BULLISH"
    elif c15 < ema20_15m and (ema20_15m <= ema50_15m or ema20_15m < ema20_15m_p3):
        m15_bias = "BEARISH"
    else:
        m15_bias = "RANGING"

    in_bull_ote = (bull_ote_lo <= spot <= bull_ote_hi) or in_intra_bull_ote
    in_bear_ote = (bear_ote_lo <= spot <= bear_ote_hi) or in_intra_bear_ote
    ote_status  = "🎯 Inside Bullish OTE" if in_bull_ote else ("🎯 Inside Bearish OTE" if in_bear_ote else "Outside OTE")

    sub_5m = df_5m.iloc[-65:-1]
    sw5_h, sw5_l = detect_swings(sub_5m, left=2, right=2)
    c0_close = float(sub_5m["Close"].iloc[-1])

    ltf_event, ltf_bias = "⚪ Internal Consolidation", "NEUTRAL"
    ltf_broke_up, ltf_broke_down = False, False
    idm_sweep_bull, idm_sweep_bear, idm_sweep_txt = False, False, "None"

    if sw5_h and sw5_l:
        prev_sw_h = [x["price"] for x in sw5_h if x["idx"] <= len(sub_5m) - 3]
        prev_sw_l = [x["price"] for x in sw5_l if x["idx"] <= len(sub_5m) - 3]
        last_sh = prev_sw_h[-1] if prev_sw_h else sw5_h[-1]["price"]
        last_sl = prev_sw_l[-1] if prev_sw_l else sw5_l[-1]["price"]

        recent_3 = sub_5m["Close"].iloc[-3:]
        ltf_broke_up   = bool((c0_close > last_sh) and (float(sub_5m["Close"].iloc[-4]) <= last_sh or any(recent_3 > last_sh)))
        ltf_broke_down = bool((c0_close < last_sl) and (float(sub_5m["Close"].iloc[-4]) >= last_sl or any(recent_3 < last_sl)))

        rec4_lo = float(sub_5m["Low"].iloc[-4:].min())
        rec4_hi = float(sub_5m["High"].iloc[-4:].max())
        if rec4_lo < last_sl and c0_close > last_sl:
            idm_sweep_bull = True
            idm_sweep_txt  = f"🟢 5M Bullish IDM Sweep ({fmt(last_sl, dec)})"
        if rec4_hi > last_sh and c0_close < last_sh:
            idm_sweep_bear = True
            idm_sweep_txt  = f"🔴 5M Bearish IDM Sweep ({fmt(last_sh, dec)})"

        if ltf_broke_up:
            ltf_bias  = "BULLISH"
            ltf_event = f"🟢 5M Bullish BOS/MSS (Above {fmt(last_sh, dec)})" if h1_bias == "BULLISH" else f"⚡ 5M Bullish CHoCH (Above {fmt(last_sh, dec)})"
        elif ltf_broke_down:
            ltf_bias  = "BEARISH"
            ltf_event = f"🔴 5M Bearish BOS/MSS (Below {fmt(last_sl, dec)})" if h1_bias == "BEARISH" else f"⚡ 5M Bearish CHoCH (Below {fmt(last_sl, dec)})"
        else:
            ltf_bias = "BULLISH" if c0_close > (last_sh + last_sl) / 2.0 else "BEARISH"

    sub_15 = df_15m.iloc[-60:-1]
    bull_obs, bear_obs, bull_breakers, bear_breakers = [], [], [], []
    for i in range(2, len(sub_15) - 2):
        o, h, l, c = float(sub_15["Open"].iloc[i]), float(sub_15["High"].iloc[i]), float(sub_15["Low"].iloc[i]), float(sub_15["Close"].iloc[i])
        nxt_body = float(sub_15["Close"].iloc[i + 1] - sub_15["Open"].iloc[i + 1])
        future_bars = sub_15.iloc[i + 2:]

        if c < o and nxt_body > (atr_15m * 0.65):
            broken = any(future_bars["Close"] < l)
            if not broken and spot >= l:
                bull_obs.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i]})
            elif broken and spot < l:
                bear_breakers.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i]})

        if c > o and (-nxt_body) > (atr_15m * 0.65):
            broken = any(future_bars["Close"] > h)
            if not broken and spot <= h:
                bear_obs.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i]})
            elif broken and spot > h:
                bull_breakers.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i]})

    bull_obs_5m, bear_obs_5m = [], []
    for i in range(2, len(sub_5m) - 2):
        o, h, l, c = float(sub_5m["Open"].iloc[i]), float(sub_5m["High"].iloc[i]), float(sub_5m["Low"].iloc[i]), float(sub_5m["Close"].iloc[i])
        nxt_body = float(sub_5m["Close"].iloc[i + 1] - sub_5m["Open"].iloc[i + 1])
        future_bars = sub_5m.iloc[i + 2:]
        if c < o and nxt_body > (atr_5m * 0.70) and (not any(future_bars["Close"] < l)) and spot >= l:
            bull_obs_5m.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_5m.index[i]})
        if c > o and (-nxt_body) > (atr_5m * 0.70) and (not any(future_bars["Close"] > h)) and spot <= h:
            bear_obs_5m.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_5m.index[i]})

    nearest_bull_ob    = min(bull_obs, key=lambda z: abs(spot - z["top"])) if bull_obs else None
    nearest_bear_ob    = min(bear_obs, key=lambda z: abs(z["bot"] - spot)) if bear_obs else None
    nearest_bull_bb    = min(bull_breakers, key=lambda z: abs(spot - z["top"])) if bull_breakers else None
    nearest_bear_bb    = min(bear_breakers, key=lambda z: abs(z["bot"] - spot)) if bear_breakers else None
    nearest_bull_ob_5m = min(bull_obs_5m, key=lambda z: abs(spot - z["top"])) if bull_obs_5m else None
    nearest_bear_ob_5m = min(bear_obs_5m, key=lambda z: abs(z["bot"] - spot)) if bear_obs_5m else None

    rec6_lo = float(df_5m.iloc[-7:-1]["Low"].min())
    rec6_hi = float(df_5m.iloc[-7:-1]["High"].max())
    tapped_bull_poi   = bool((nearest_bull_ob and rec6_lo <= (nearest_bull_ob["top"] + atr_5m * 0.55) and c0_close >= nearest_bull_ob["bot"]) or (nearest_bull_bb and rec6_lo <= (nearest_bull_bb["top"] + atr_5m * 0.55) and c0_close >= nearest_bull_bb["bot"]))
    tapped_bear_poi   = bool((nearest_bear_ob and rec6_hi >= (nearest_bear_ob["bot"] - atr_5m * 0.55) and c0_close <= nearest_bear_ob["top"]) or (nearest_bear_bb and rec6_hi >= (nearest_bear_bb["bot"] - atr_5m * 0.55) and c0_close <= nearest_bear_bb["top"]))
    tapped_bull_5m_ob = bool(nearest_bull_ob_5m and rec6_lo <= (nearest_bull_ob_5m["top"] + atr_5m * 0.35) and c0_close >= nearest_bull_ob_5m["bot"])
    tapped_bear_5m_ob = bool(nearest_bear_ob_5m and rec6_hi >= (nearest_bear_ob_5m["bot"] - atr_5m * 0.35) and c0_close <= nearest_bear_ob_5m["top"])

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

    sw15_above = min([x["price"] for x in sw15_h if x["price"] > spot], default=None)
    sw15_below = max([x["price"] for x in sw15_l if x["price"] < spot], default=None)

    return {
        "h1_bias": h1_bias, "m15_bias": m15_bias, "adx_15m": adx_15m,
        "ltf_bias": ltf_bias, "ltf_event": ltf_event,
        "ltf_broke_up": ltf_broke_up, "ltf_broke_down": ltf_broke_down,
        "idm_sweep_bull": idm_sweep_bull, "idm_sweep_bear": idm_sweep_bear, "idm_sweep_txt": idm_sweep_txt,
        "dr_high": dr_high, "dr_low": dr_low, "eq_50": eq_50, "pos_pct": pos_pct, "pd_zone": pd_zone,
        "in_bull_ote": in_bull_ote, "in_bear_ote": in_bear_ote, "ote_status": ote_status,
        "bull_ob": nearest_bull_ob, "bear_ob": nearest_bear_ob,
        "bull_bb": nearest_bull_bb, "bear_bb": nearest_bear_bb,
        "bull_ob_5m": nearest_bull_ob_5m, "bear_ob_5m": nearest_bear_ob_5m,
        "tapped_bull_poi": tapped_bull_poi, "tapped_bear_poi": tapped_bear_poi,
        "tapped_bull_5m_ob": tapped_bull_5m_ob, "tapped_bear_5m_ob": tapped_bear_5m_ob,
        "eqh": eqh_lvl, "eql": eql_lvl,
        "sw15_above": round(sw15_above, dec) if sw15_above else None,
        "sw15_below": round(sw15_below, dec) if sw15_below else None
    }

def validate_candle_behavior(df_5m, atr, direction):
    """
    COMPLETE 5M SETUP CANDLE BEHAVIOR ENGINE (5 Institutional Confirmations):
      1) Strong Momentum / Engulfing Close beyond previous candle body
      2) Sweep & Rejection Pinbar / Hammer / Shooting Star (same-color OR strong opposite-color)
      3) 2-Candle Sweep/Rejection + Follow-Through Breakout beyond c1 High/Low
      4) CISD / Deep 60%+ Body Recovery of an opposing candle
      5) Inside-Bar Coil Breakout expanding in bias direction
    """
    if len(df_5m) < 5:
        return False, "Candle Behavior: Insufficient 5M bars"

    c0 = df_5m.iloc[-2]
    c1 = df_5m.iloc[-3]
    c2 = df_5m.iloc[-4]

    o0, h0, l0, cl0 = float(c0["Open"]), float(c0["High"]), float(c0["Low"]), float(c0["Close"])
    o1, h1, l1, cl1 = float(c1["Open"]), float(c1["High"]), float(c1["Low"]), float(c1["Close"])
    o2, h2, l2, cl2 = float(c2["Open"]), float(c2["High"]), float(c2["Low"]), float(c2["Close"])

    rng0       = max(h0 - l0, 1e-9)
    rng1       = max(h1 - l1, 1e-9)
    body0      = abs(cl0 - o0)
    body1      = abs(cl1 - o1)
    body_r     = body0 / rng0
    close_pos  = (cl0 - l0) / rng0
    upper_wick = (h0 - max(o0, cl0)) / rng0
    lower_wick = (min(o0, cl0) - l0) / rng0

    if rng0 < (atr * 0.55):
        return False, f"Candle Behavior: Chhoti/choppy candle ({rng0/atr:.2f}x ATR < 0.55x)"
    if rng0 > (atr * 2.50):
        return False, f"Climax spike candle ({rng0/atr:.1f}x ATR — trap avoid)"

    c1_inside = (h1 <= h2) and (l1 >= l2)

    if direction == "BUY":
        if upper_wick > 0.25:
            return False, f"Candle Behavior: Upper rejection wick ({upper_wick*100:.0f}%) — BUY skip"

        prev_body_top = max(o1, cl1)
        c1_lower_wick = (min(o1, cl1) - l1) / rng1

        is_momentum = (
            cl0 > o0 and body_r >= 0.50 and close_pos >= 0.72 and cl0 > prev_body_top
        )
        is_same_pinbar = (
            cl0 >= o0 and rng0 >= atr * 0.65 and l0 < l1
            and lower_wick >= 0.35 and upper_wick <= 0.20 and close_pos >= 0.68
        )
        is_opp_hammer = (
            cl0 < o0 and rng0 >= atr * 0.70 and l0 < l1
            and lower_wick >= 0.50 and upper_wick <= 0.15 and close_pos >= 0.70
        )
        is_2bar_follow = (
            cl0 > o0 and ((l1 < l2) or (c1_lower_wick >= 0.32))
            and body_r >= 0.45 and close_pos >= 0.68 and cl0 > h1
        )
        is_cisd_recovery = (
            cl1 < o1 and body1 >= atr * 0.35 and cl0 > o0
            and body_r >= 0.50 and upper_wick <= 0.22 and close_pos >= 0.70
            and cl0 >= (cl1 + body1 * 0.60)
        )
        is_inside_brk = (
            c1_inside and cl0 > o0 and body_r >= 0.50
            and upper_wick <= 0.22 and close_pos >= 0.72
            and cl0 > h1 and cl0 > max(o2, cl2)
        )

        if is_momentum:
            return True, "Candle: Bullish Momentum/Engulfing"
        if is_2bar_follow:
            return True, "Candle: 2-Bar Sweep + Bullish Breakout"
        if is_same_pinbar or is_opp_hammer:
            return True, "Candle: Bullish Sweep & Rejection Hammer"
        if is_cisd_recovery:
            return True, "Candle: Bullish CISD (60%+ Recovery)"
        if is_inside_brk:
            return True, "Candle: Bullish Inside-Bar Breakout"
        return False, f"Candle Behavior: No BUY confirmation (body {body_r*100:.0f}%, close {close_pos*100:.0f}%)"

    if direction == "SELL":
        if lower_wick > 0.25:
            return False, f"Candle Behavior: Lower rejection wick ({lower_wick*100:.0f}%) — SELL skip"

        prev_body_bot = min(o1, cl1)
        c1_upper_wick = (h1 - max(o1, cl1)) / rng1

        is_momentum = (
            cl0 < o0 and body_r >= 0.50 and close_pos <= 0.28 and cl0 < prev_body_bot
        )
        is_same_pinbar = (
            cl0 <= o0 and rng0 >= atr * 0.65 and h0 > h1
            and upper_wick >= 0.35 and lower_wick <= 0.20 and close_pos <= 0.32
        )
        is_opp_star = (
            cl0 > o0 and rng0 >= atr * 0.70 and h0 > h1
            and upper_wick >= 0.50 and lower_wick <= 0.15 and close_pos <= 0.30
        )
        is_2bar_follow = (
            cl0 < o0 and ((h1 > h2) or (c1_upper_wick >= 0.32))
            and body_r >= 0.45 and close_pos <= 0.32 and cl0 < l1
        )
        is_cisd_recovery = (
            cl1 > o1 and body1 >= atr * 0.35 and cl0 < o0
            and body_r >= 0.50 and lower_wick <= 0.22 and close_pos <= 0.30
            and cl0 <= (cl1 - body1 * 0.60)
        )
        is_inside_brk = (
            c1_inside and cl0 < o0 and body_r >= 0.50
            and lower_wick <= 0.22 and close_pos <= 0.28
            and cl0 < l1 and cl0 < min(o2, cl2)
        )

        if is_momentum:
            return True, "Candle: Bearish Momentum/Engulfing"
        if is_2bar_follow:
            return True, "Candle: 2-Bar Sweep + Bearish Breakdown"
        if is_same_pinbar or is_opp_star:
            return True, "Candle: Bearish Sweep & Shooting Star"
        if is_cisd_recovery:
            return True, "Candle: Bearish CISD (60%+ Recovery)"
        if is_inside_brk:
            return True, "Candle: Bearish Inside-Bar Breakdown"
        return False, f"Candle Behavior: No SELL confirmation (body {body_r*100:.0f}%, close {close_pos*100:.0f}%)"

    return False, "Candle Behavior: Invalid direction"

def fetch_live_smt_divergence(pair_key, df_5m):
    cached = smt_cache.get(pair_key)
    if cached and (time.time() - cached["ts"]) < 120:
        return cached["data"]

    info = ASSETS[pair_key]
    corr_df, corr_label = None, info["smt_pair_name"]
    if info["is_crypto"]:
        corr_df = fetch_crypto_5m_ohlc("ETH-USD", "ETHUSDT", 120)
    else:
        smt_sym = info.get("smt_yf_symbol", "SI=F")
        try:
            corr_df = sanitize_df(yf.Ticker(smt_sym).history(period="2d", interval="5m", auto_adjust=False), min_bars=25)
        except Exception:
            corr_df = None

    res = {"status": f"⚪ No SMT vs {corr_label}", "bias": 0, "pair": corr_label}
    if corr_df is not None:
        joined = df_5m[["High", "Low"]].tail(40).join(corr_df[["High", "Low"]].tail(60), how="inner", lsuffix="_a", rsuffix="_b")
        if len(joined) >= 16:
            mid = len(joined) // 2
            p1, p2 = joined.iloc[:mid], joined.iloc[mid:]
            a_hi1, a_hi2 = float(p1["High_a"].max()), float(p2["High_a"].max())
            a_lo1, a_lo2 = float(p1["Low_a"].min()),  float(p2["Low_a"].min())
            b_hi1, b_hi2 = float(p1["High_b"].max()), float(p2["High_b"].max())
            b_lo1, b_lo2 = float(p1["Low_b"].min()),  float(p2["Low_b"].min())
            if a_lo2 < a_lo1 and b_lo2 > b_lo1:
                res = {"status": f"🟢 BULLISH SMT vs {corr_label}", "bias": +1, "pair": corr_label}
            elif a_hi2 > a_hi1 and b_hi2 < b_hi1:
                res = {"status": f"🔴 BEARISH SMT vs {corr_label}", "bias": -1, "pair": corr_label}
            elif a_lo2 > a_lo1 and b_lo2 < b_lo1:
                res = {"status": f"🟢 BULLISH SMT ({corr_label} Swept Low)", "bias": +1, "pair": corr_label}
            elif a_hi2 < a_hi1 and b_hi2 > b_hi1:
                res = {"status": f"🔴 BEARISH SMT ({corr_label} Swept High)", "bias": -1, "pair": corr_label}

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

    today_ny   = df_ny["ny_date"].iloc[-1]
    u_dates    = sorted(pd.unique(df_ny["ny_date"]))
    prev_ny    = [d for d in u_dates if d < today_ny][-1] if len(u_dates) >= 2 else today_ny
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

    lon_bars = today_bars[(today_bars["ny_hr"] >= 2.0) & (today_bars["ny_hr"] < 6.0)]
    if lon_bars.empty:
        lon_bars = prev_bars[(prev_bars["ny_hr"] >= 2.0) & (prev_bars["ny_hr"] < 6.0)]
    lon_h = round(float(lon_bars["High"].max()), dec) if not lon_bars.empty else pdh
    lon_l = round(float(lon_bars["Low"].min()), dec)  if not lon_bars.empty else pdl

    today_hi = float(today_bars["High"].max()) if not today_bars.empty else spot
    today_lo = float(today_bars["Low"].min())  if not today_bars.empty else spot

    if asia_l <= spot <= asia_h and today_hi <= asia_h * 1.001 and today_lo >= asia_l * 0.999:
        po3_phase = "📦 ACCUMULATION (Asian Range)"
    elif (today_lo < asia_l and spot > midnight_open) or (today_hi > asia_h and spot < midnight_open):
        po3_phase = "🎭 JUDAS SWING ➔ DISTRIBUTION"
    elif (spot < midnight_open and today_lo < asia_l) or (spot > midnight_open and today_hi > asia_h):
        po3_phase = "🚀 EXPANSION / DISTRIBUTION"
    else:
        po3_phase = "🎭 MANIPULATION ZONE"

    sub_5   = df_5m.iloc[-55:-1]
    min_gap = atr_5m * 0.16
    bull_fvgs, bear_fvgs, bull_ifvgs, bear_ifvgs = [], [], [], []

    for i in range(2, len(sub_5)):
        h_p2, l_p2 = float(sub_5["High"].iloc[i - 2]), float(sub_5["Low"].iloc[i - 2])
        h_c, l_c   = float(sub_5["High"].iloc[i]), float(sub_5["Low"].iloc[i])
        after      = sub_5.iloc[i + 1:]
        bars_ago   = (len(sub_5) - 1) - i

        if (l_c - h_p2) >= min_gap:
            gb, gt = round(h_p2, dec), round(l_c, dec)
            gce = round((gb + gt) / 2.0, dec)
            dis = any(after["Close"] < gb) if not after.empty else False
            if not dis and spot >= gb:
                bull_fvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago})
            elif dis and spot <= gt:
                bear_ifvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago})

        if (l_p2 - h_c) >= min_gap:
            gb, gt = round(h_c, dec), round(l_p2, dec)
            gce = round((gb + gt) / 2.0, dec)
            dis = any(after["Close"] > gt) if not after.empty else False
            if not dis and spot <= gt:
                bear_fvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago})
            elif dis and spot >= gb:
                bull_ifvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago})

    near_bull_fvg  = min(bull_fvgs, key=lambda g: abs(spot - g["ce"])) if bull_fvgs else None
    near_bear_fvg  = min(bear_fvgs, key=lambda g: abs(g["ce"] - spot)) if bear_fvgs else None
    near_bull_ifvg = min(bull_ifvgs, key=lambda g: abs(spot - g["ce"])) if bull_ifvgs else None
    near_bear_ifvg = min(bear_ifvgs, key=lambda g: abs(g["ce"] - spot)) if bear_ifvgs else None

    bull_fvg_fresh  = bool(any(g["bars_ago"] <= 5 for g in bull_fvgs))
    bear_fvg_fresh  = bool(any(g["bars_ago"] <= 5 for g in bear_fvgs))
    bull_ifvg_fresh = bool(near_bull_ifvg and (spot - near_bull_ifvg["top"]) <= atr_5m * 2.5)
    bear_ifvg_fresh = bool(near_bear_ifvg and (near_bear_ifvg["bot"] - spot) <= atr_5m * 2.5)

    rec4_lo = float(df_5m.iloc[-5:-1]["Low"].min())
    rec4_hi = float(df_5m.iloc[-5:-1]["High"].max())
    c0_cl   = float(df_5m["Close"].iloc[-2])
    tapped_bull_fvg = bool(near_bull_fvg and rec4_lo <= (near_bull_fvg["top"] + atr_5m * 0.25) and c0_cl >= near_bull_fvg["bot"])
    tapped_bear_fvg = bool(near_bear_fvg and rec4_hi >= (near_bear_fvg["bot"] - atr_5m * 0.25) and c0_cl <= near_bear_fvg["top"])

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
    rec_hi, rec_lo, rec_cl = float(recent_8["High"].max()), float(recent_8["Low"].min()), float(recent_8["Close"].iloc[-1])

    sweep_event, sweep_bias = "None", 0
    for name, lvl in ssl_pools:
        if rec_lo < lvl and rec_cl > lvl:
            sweep_event, sweep_bias = f"🟢 SSL Turtle Soup ({name} @ {fmt(lvl, dec)})", +1
            break
    if sweep_bias == 0:
        for name, lvl in bsl_pools:
            if rec_hi > lvl and rec_cl < lvl:
                sweep_event, sweep_bias = f"🔴 BSL Turtle Soup ({name} @ {fmt(lvl, dec)})", -1
                break

    return {
        "kz": kz_info, "midnight_open": midnight_open, "asia_h": asia_h, "asia_l": asia_l,
        "lon_h": lon_h, "lon_l": lon_l, "pdh": pdh, "pdl": pdl, "po3_phase": po3_phase,
        "bull_fvg": near_bull_fvg, "bear_fvg": near_bear_fvg,
        "bull_ifvg": near_bull_ifvg, "bear_ifvg": near_bear_ifvg,
        "bull_fvg_fresh": bull_fvg_fresh, "bear_fvg_fresh": bear_fvg_fresh,
        "bull_ifvg_fresh": bull_ifvg_fresh, "bear_ifvg_fresh": bear_ifvg_fresh,
        "tapped_bull_fvg": tapped_bull_fvg, "tapped_bear_fvg": tapped_bear_fvg,
        "bsl_pools": bsl_pools, "ssl_pools": ssl_pools,
        "nearest_bsl": nearest_bsl, "nearest_ssl": nearest_ssl,
        "sweep_event": sweep_event, "sweep_bias": sweep_bias,
        "smt": smt_data or {"status": "⚪ N/A", "bias": 0}
    }

def compute_amt_value_area(df_5m, decimals=2):
    session_df = df_5m.tail(144).copy()
    tp = (session_df["High"] + session_df["Low"] + session_df["Close"]) / 3.0
    weights = session_df["Volume"].replace(0, session_df["Volume"].mean() * 0.1).values.astype(float) if session_df["Volume"].sum() > 0 else np.maximum((session_df["High"] - session_df["Low"]).values.astype(float), 1e-6)
    vwap = round(float(np.sum(tp.values * weights) / max(np.sum(weights), 1e-9)), decimals)
    lo_p, hi_p = float(session_df["Low"].min()), float(session_df["High"].max())
    if hi_p <= lo_p:
        return {"vwap": vwap, "vah": vwap, "poc": vwap, "val": vwap, "state": "INSIDE_VA", "state_label": "Inside Value"}

    edges   = np.linspace(lo_p, hi_p, 33)
    centers = (edges[:-1] + edges[1:]) / 2.0
    hist, _ = np.histogram(tp.values, bins=edges, weights=weights)
    poc_idx = int(np.argmax(hist))
    poc     = round(float(centers[poc_idx]), decimals)

    target_w = float(np.sum(hist)) * 0.70
    acc_w, li, ri = float(hist[poc_idx]), poc_idx, poc_idx
    while acc_w < target_w and (li > 0 or ri < 31):
        lv = hist[li - 1] if li > 0 else -1.0
        rv = hist[ri + 1] if ri < 31 else -1.0
        if rv >= lv and ri < 31:
            ri += 1; acc_w += float(hist[ri])
        elif li > 0:
            li -= 1; acc_w += float(hist[li])
        else:
            break

    vah, val = round(float(centers[ri]), decimals), round(float(centers[li]), decimals)
    last3    = df_5m.iloc[-4:-1]
    c_prev   = df_5m.iloc[-2]
    cc, ch, cl = float(c_prev["Close"]), float(c_prev["High"]), float(c_prev["Low"])

    if all(last3["Close"] > vah):
        st, sl = "ACCEPT_ABOVE", "🟢 Acceptance Above VAH"
    elif all(last3["Close"] < val):
        st, sl = "ACCEPT_BELOW", "🔴 Acceptance Below VAL"
    elif ch > vah and cc < vah:
        st, sl = "REJECT_VAH", "🔴 Failed Auction at VAH"
    elif cl < val and cc > val:
        st, sl = "REJECT_VAL", "🟢 Failed Auction at VAL"
    else:
        st, sl = "INSIDE_VA", "⚪ Rotating Inside VA"
    return {"vwap": vwap, "vah": vah, "poc": poc, "val": val, "state": st, "state_label": sl}

def refresh_optional_context_bg(pair_key, spot, df_5m):
    now_ts = time.time()
    info = ASSETS[pair_key]
    if info.get("is_index"):
        return
    if info["is_crypto"]:
        if (now_ts - btc_micro_cache["ts"]) < 90:
            return
        def _btc_job():
            try:
                cb = float(HTTP_SESSION.get("https://api.exchange.coinbase.com/products/BTC-USD/ticker", timeout=2.5).json().get("price", 0))
                tk = HTTP_SESSION.get("https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP", timeout=2.5).json()
                perp = float(tk["data"][0]["last"]) if tk.get("data") else 0.0
                oi_h = HTTP_SESSION.get("https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume?ccy=BTC&period=5m", timeout=2.5).json()
                oi_chg = 0.0
                if oi_h.get("data") and len(oi_h["data"]) >= 6:
                    o0, o5 = float(oi_h["data"][0][1]), float(oi_h["data"][5][1])
                    if o5 > 0:
                        oi_chg = round(((o0 - o5) / o5) * 100.0, 2)
                cb_prem = round(cb - perp, 2) if (cb and perp) else 0.0
                px_chg  = float(df_5m["Close"].iloc[-1] - df_5m["Close"].iloc[-6]) if len(df_5m) >= 6 else 0.0
                oi_bias = +1 if (px_chg > 0 and oi_chg >= 0.15) else (-1 if (px_chg < 0 and oi_chg >= 0.15) else 0)
                cb_bias = +1 if cb_prem >= 20.0 else (-1 if cb_prem <= -20.0 else 0)
                mat = "🟢 Fresh Longs" if oi_bias == 1 else ("🔴 Fresh Shorts" if oi_bias == -1 else "⚪ Neutral OI")
                btc_micro_cache["data"] = {"cb_premium_usd": cb_prem, "oi_change_pct": oi_chg, "oi_matrix": mat, "score": oi_bias + cb_bias}
                btc_micro_cache["ts"] = time.time()
            except Exception:
                btc_micro_cache["ts"] = time.time()
        EXECUTOR.submit(_btc_job)
    else:
        if (now_ts - macro_cache["ts"]) < 180:
            return
        def _gold_job():
            try:
                def _chg(sym):
                    d = yf.Ticker(sym).history(period="2d", interval="15m")
                    if d is not None and len(d) >= 5:
                        c1, c0 = float(d["Close"].iloc[-1]), float(d["Close"].iloc[-5])
                        return round(((c1 - c0) / max(abs(c0), 1e-9)) * 100.0, 3)
                    return 0.0
                tnx, dxy, jpy = _chg("^TNX"), _chg("DX-Y.NYB"), _chg("USDJPY=X")
                sc = (1 if tnx <= -0.15 else (-1 if tnx >= 0.15 else 0)) + (1 if dxy <= -0.05 else (-1 if dxy >= 0.05 else 0)) + (1 if jpy <= -0.06 else (-1 if jpy >= 0.06 else 0))
                lbl = f"🟢 Tailwind ({sc:+d}/3)" if sc >= 2 else (f"🔴 Headwind ({sc:+d}/3)" if sc <= -2 else f"⚪ Mixed ({sc:+d}/3)")
                macro_cache["data"] = {"tnx_chg": tnx, "dxy_chg": dxy, "jpy_chg": jpy, "score": sc, "label": lbl}
                macro_cache["ts"] = time.time()
            except Exception:
                macro_cache["ts"] = time.time()
        EXECUTOR.submit(_gold_job)

# =====================================================================
# 8. SNOWBALL DYNAMIC RISK + OPEN RUNNER PLANNER + SNIPER EVALUATOR
# =====================================================================
def get_dynamic_competition_risk():
    """
    SNOWBALL HOUSE-MONEY RISK ENGINE:
    - Base/Compound tiers scale with start-of-day 5% daily limit.
    - When intraday realized profit > $0 and daily PnL > $0, adds 35% of today's
      realized profit as same-day House-Money Boost (strictly capped <= 48% of
      remaining safe daily drawdown room so the 5% breach line stays guarded).
    """
    daily_limit, daily_lock, hard_cap_tr, scale = get_dynamic_daily_limits()

    if daily_pnl <= -daily_lock or total_pnl <= -OVERALL_HARD_LOCK:
        return 0.0, "🔴 DRAWDOWN LOCKED", hard_cap_tr

    open_risk   = sum(t["risk_usd"] for t in open_trades if not t.get("be_locked"))
    rem_daily   = daily_lock + daily_pnl - open_risk
    rem_overall = OVERALL_HARD_LOCK + total_pnl - open_risk
    safe_room   = min(rem_daily, rem_overall)
    if safe_room < 350.0:
        return 0.0, "🔴 OPEN RISK CAP REACHED", hard_cap_tr

    def_trigger = round(2000.0 * scale, 2)
    def_risk    = round(DEFENSE_RISK_USD * scale, 2)
    base_risk   = round(BASE_RISK_USD * scale, 2)
    t1_risk     = round(BOOST_RISK_TIER1_USD * scale, 2)
    t2_risk     = round(BOOST_RISK_TIER2_USD * scale, 2)

    house_bonus = 0.0
    if intraday_realized_pnl > 250.0 and daily_pnl > 0.0:
        house_bonus = round(intraday_realized_pnl * HOUSE_MONEY_BOOST_PCT, 2)

    max_allowed_room_cap = round(max(hard_cap_tr, safe_room * MAX_ROOM_SINGLE_RISK), 2)
    dyn_hard_cap         = round(min(hard_cap_tr + house_bonus, max_allowed_room_cap), 2)

    if daily_pnl <= -def_trigger or total_pnl <= -3500.0:
        target_r, mode = def_risk, f"🛡️ DEFENSE (${def_risk:,.0f})"
    elif total_pnl >= 8000.0 and daily_pnl >= 0.0:
        target_r = round(t2_risk + house_bonus, 2)
        mode     = f"🚀 SNOWBALL T2 (${min(target_r, dyn_hard_cap):,.0f})" if house_bonus > 0 else f"🚀 COMPOUND T2 (${t2_risk:,.0f})"
    elif total_pnl >= 3000.0 and daily_pnl >= 0.0:
        target_r = round(t1_risk + house_bonus, 2)
        mode     = f"🔥 SNOWBALL T1 (${min(target_r, dyn_hard_cap):,.0f})" if house_bonus > 0 else f"🔥 COMPOUND T1 (${t1_risk:,.0f})"
    else:
        target_r = round(base_risk + house_bonus, 2)
        mode     = f"⚖️ SNOWBALL BASE (${min(target_r, dyn_hard_cap):,.0f})" if house_bonus > 0 else f"⚖️ BASE (${base_risk:,.0f})"

    final_r = round(min(target_r, safe_room, dyn_hard_cap), 2)
    return final_r, mode, dyn_hard_cap

def calc_lot_size_strict(pair_key, sl_dist, risk_budget_usd, dyn_hard_cap):
    info = ASSETS[pair_key]
    if risk_budget_usd <= 0 or sl_dist < info["min_sl_dist"] or sl_dist > info["max_sl_dist"]:
        return None, 0.0

    eff_scale    = max(1.0, float(dyn_hard_cap) / HARD_MAX_RISK_USD)
    spec         = mt_resolve_symbol_spec(pair_key, risk_scale_override=eff_scale)
    c_size       = float(info["contract_size"])
    vmax         = spec["max_lot"]
    hard_cap_usd = min(float(risk_budget_usd), float(dyn_hard_cap))
    loss_per_lot = ((sl_dist + info["spread_cost"] + info["slip_cushion"]) * c_size) + info["comm_per_lot"]
    lot          = mt_floor_volume(hard_cap_usd / max(loss_per_lot, 1e-9), spec["min_lot"], vmax, spec["step"])
    if lot is None:
        return None, 0.0

    est_risk = round((lot * (sl_dist + info["spread_cost"]) * c_size) + (lot * info["comm_per_lot"]), 2)
    return lot, est_risk

def build_competition_trade_plan(snap, direction, entry, risk_budget_usd, dyn_hard_cap):
    """
    OPEN RUNNER PLANNER (2.0R min, 6.0R-8.0R Open Ceiling):
    Lets big trending sessions run cleanly via 4-Stage Trailing instead of cutting at 2.6R.
    """
    info   = snap["info"]
    dec    = info["decimals"]
    atr_5m = snap["atr_5m"]
    df_5m  = snap["df_5m"]
    amt    = snap["amt"]
    smc    = snap["smc"]
    ict    = snap["ict"]

    min_sl_floor = max(info["min_sl_dist"], round(atr_5m * info["min_sl_atr_mult"], dec))
    min_sl_floor = round(min(min_sl_floor, info["max_sl_dist"] * 0.72), dec)
    max_sl_cap   = info["max_sl_dist"]
    sl_buffer    = max(atr_5m * info["sl_atr_buf"], info["spread_cost"] * 2.0)

    sl_options = []
    def _add_sl(raw_lvl, reason, priority, max_allow=None):
        if raw_lvl is None:
            return
        cap  = max_allow if max_allow is not None else max_sl_cap
        dist = (entry - (raw_lvl - sl_buffer)) if direction == "BUY" else ((raw_lvl + sl_buffer) - entry)
        if dist <= 0:
            return
        dist = round(max(dist, min_sl_floor), dec)
        if min_sl_floor <= dist <= cap:
            sl_options.append((dist, reason, priority))

    if direction == "BUY":
        if smc["bull_ob"] and smc["bull_ob"]["bot"] < entry:
            _add_sl(smc["bull_ob"]["bot"], "Behind 15M Bull OB", 1, max_sl_cap * 0.90)
        if smc["bull_ob_5m"] and smc["bull_ob_5m"]["bot"] < entry:
            _add_sl(smc["bull_ob_5m"]["bot"], "Behind 5M Bull OB", 1, max_sl_cap * 0.90)
        _add_sl(float(df_5m.iloc[-9:-1]["Low"].min()), "Behind 40M Swing Low", 2)
        _add_sl(float(df_5m.iloc[-6:-1]["Low"].min()), "Behind 25M Swing Low", 3)
        _add_sl(float(df_5m.iloc[-4:-1]["Low"].min()), "Protected Floor SL", 4)
    else:
        if smc["bear_ob"] and smc["bear_ob"]["top"] > entry:
            _add_sl(smc["bear_ob"]["top"], "Behind 15M Bear OB", 1, max_sl_cap * 0.90)
        if smc["bear_ob_5m"] and smc["bear_ob_5m"]["top"] > entry:
            _add_sl(smc["bear_ob_5m"]["top"], "Behind 5M Bear OB", 1, max_sl_cap * 0.90)
        _add_sl(float(df_5m.iloc[-9:-1]["High"].max()), "Behind 40M Swing High", 2)
        _add_sl(float(df_5m.iloc[-6:-1]["High"].max()), "Behind 25M Swing High", 3)
        _add_sl(float(df_5m.iloc[-4:-1]["High"].max()), "Protected Floor SL", 4)

    if not sl_options:
        return None, f"Overextended move (SL > Max {fmt(max_sl_cap, dec)} pts)"

    sl_options.sort(key=lambda x: (x[2], x[0]))

    front_run   = max(atr_5m * 0.25, info["spread_cost"] * 2.0)
    raw_targets = []
    major_walls = []

    if direction == "BUY":
        for name, lvl in ict["bsl_pools"]:
            raw_targets.append((f"HTF Liquidity {name}", lvl))
        raw_targets.append(("1H Range High", smc["dr_high"]))
        if smc["bear_ob"]:
            major_walls.append(("15M Bear OB", smc["bear_ob"]["bot"]))
        if smc["bear_bb"]:
            major_walls.append(("Bear Breaker", smc["bear_bb"]["bot"]))
    else:
        for name, lvl in ict["ssl_pools"]:
            raw_targets.append((f"HTF Liquidity {name}", lvl))
        raw_targets.append(("1H Range Low", smc["dr_low"]))
        if smc["bull_ob"]:
            major_walls.append(("15M Bull OB", smc["bull_ob"]["top"]))
        if smc["bull_bb"]:
            major_walls.append(("Bull Breaker", smc["bull_bb"]["top"]))

    selected_sl_dist, selected_sl_reason = None, None
    selected_tp_dist, selected_tp_price, selected_tp_reason = None, None, None
    last_reject_msg = ""

    for cand_sl_dist, cand_sl_reason, _ in sl_options:
        req_min_tp = max(info["min_tp_dist"], round(cand_sl_dist * MIN_RR_RATIO, dec))
        max_tp_cap = min(info["max_reachable_tp"], round(cand_sl_dist * MAX_RR_CAP, dec))

        if req_min_tp > info["max_reachable_tp"]:
            last_reject_msg = f"SL ({fmt(cand_sl_dist, dec)}) ke liye 2.0R TP reach cap se bahar hai"
            continue

        # Block if major opposing institutional wall sits right before +1.40R (clears Stage 1 BE room)
        wall_block = None
        for w_name, w_lvl in major_walls:
            if w_lvl is None:
                continue
            dist_to_wall = (w_lvl - entry) if direction == "BUY" else (entry - w_lvl)
            if 0 < dist_to_wall < (cand_sl_dist * 1.40):
                wall_block = f"Wall Shield: Opposing {w_name} saamne ({fmt(dist_to_wall, dec)} pts)"
                break
        if wall_block:
            last_reject_msg = wall_block
            continue

        # Prefer high-RR HTF liquidity targets (>= 3.5R); else open 6.0R-8.0R runner ceiling
        valid_targets = []
        for label, lvl in raw_targets:
            if lvl is None:
                continue
            adj_tp = (lvl - front_run) if direction == "BUY" else (lvl + front_run)
            dist   = (adj_tp - entry) if direction == "BUY" else (entry - adj_tp)
            if (cand_sl_dist * 3.50) <= dist <= max_tp_cap:
                valid_targets.append((dist, round(adj_tp, dec), label))

        selected_sl_dist   = cand_sl_dist
        selected_sl_reason = cand_sl_reason
        if valid_targets:
            ideal_dist = cand_sl_dist * TARGET_RR_RATIO
            valid_targets.sort(key=lambda x: abs(x[0] - ideal_dist))
            selected_tp_dist, selected_tp_price, selected_tp_reason = valid_targets[0]
        else:
            selected_tp_dist   = round(min(max(cand_sl_dist * TARGET_RR_RATIO, req_min_tp), max_tp_cap), dec)
            selected_tp_price  = round(entry + selected_tp_dist, dec) if direction == "BUY" else round(entry - selected_tp_dist, dec)
            selected_tp_reason = f"Open Snowball Runner ({round(selected_tp_dist/cand_sl_dist, 1):.1f}R Ceiling)"
        break

    if selected_sl_dist is None or selected_tp_dist is None:
        return None, last_reject_msg or "Safe SL + Open Runner Target match nahi hua"

    actual_rr = round(selected_tp_dist / max(selected_sl_dist, 1e-9), 2)
    sl_price  = round(entry - selected_sl_dist, dec) if direction == "BUY" else round(entry + selected_sl_dist, dec)
    be_price  = round(entry + selected_sl_dist * TRAIL_S1_TRIGGER_R, dec) if direction == "BUY" else round(entry - selected_sl_dist * TRAIL_S1_TRIGGER_R, dec)

    lot, risk_usd = calc_lot_size_strict(snap["pair_key"], selected_sl_dist, risk_budget_usd, dyn_hard_cap)
    if lot is None:
        return None, f"Risk-capped lot limits ke bahar (SL {fmt(selected_sl_dist, dec)} pts)"

    reward_usd = round(selected_tp_dist * lot * float(info["contract_size"]), 2)
    return {
        "sl": sl_price,
        "initial_sl_dist": selected_sl_dist,
        "sl_dist": selected_sl_dist,
        "sl_reason": selected_sl_reason,
        "tp1": be_price,
        "tp2": selected_tp_price,
        "tp_dist": round(selected_tp_dist, dec),
        "tp_reason": selected_tp_reason,
        "actual_rr": actual_rr,
        "lot": lot,
        "risk_usd": risk_usd,
        "reward_usd": reward_usd
    }, "READY"

def build_full_master_snapshot(pair_key):
    info = ASSETS[pair_key]
    df_5m, df_15m, df_1h, spot, feed_src = get_synced_ohlc(pair_key)
    if df_5m is None or spot is None:
        return None

    dec   = info["decimals"]
    f_smt = EXECUTOR.submit(fetch_live_smt_divergence, pair_key, df_5m)
    refresh_optional_context_bg(pair_key, spot, df_5m)

    amt    = compute_amt_value_area(df_5m, dec)
    smc    = compute_master_smc(df_5m, df_15m, df_1h, spot, dec)
    smt    = f_smt.result()
    ict    = compute_master_ict(df_5m, df_15m, spot, dec, info["is_crypto"], smt, smc)
    atr_5m = max(compute_atr(df_5m, 14), info["min_sl_dist"] * 0.20)
    if info["is_crypto"]:
        extra = btc_micro_cache["data"]
    elif info.get("is_index"):
        extra = {"score": 0, "label": "⚪ Index Flow"}
    else:
        extra = macro_cache["data"]

    return {
        "pair_key": pair_key, "info": info, "feed_src": feed_src,
        "df_5m": df_5m, "df_15m": df_15m, "df_1h": df_1h,
        "spot": spot, "atr_5m": atr_5m, "amt": amt, "smc": smc, "ict": ict, "extra": extra
    }

def evaluate_master_smc_ict_signal(snap, risk_budget_usd, dyn_hard_cap, pyramid_layer=1, forced_dir=None):
    """
    5-LAYER SNIPER ENTRY EVALUATOR:
    1) Strict 1H + 15M EMA-Slope Bias Alignment (No Ranging) + ADX >= 19 Chop Filter
    2) Smart Anti-Flip Lock (only after losses)
    3) Complete 5-Pattern 5M Candle Behavior Gatekeeper
    4) Anti-Chase Value Zone (<=72% BUY / >=28% SELL) + Opposing 15M OB Wall Shield
    5) Genuine 2-Step Institutional Sequence (Trigger + Independent Structure/FVG Confirmation)
       with Setup Grading (A++ = 100% risk, A = 70% risk) & Pyramid Layer sizing.
    """
    pair_key = snap["pair_key"]
    info     = snap["info"]
    dec      = info["decimals"]
    df_5m    = snap["df_5m"]
    spot     = snap["spot"]
    atr      = snap["atr_5m"]
    smc      = snap["smc"]
    ict      = snap["ict"]
    amt      = snap["amt"]
    extra    = snap["extra"]

    if not ict["kz"]["active"]:
        return None, f"Market Closed ({ict['kz']['killzone']})"
    news_ok, news_title = is_usd_news_clear()
    if not news_ok:
        return None, f"High-Impact USD News Guard ({news_title})"

    # 1. STRICT DIRECTIONAL BIAS + 15M ADX CHOP GUARD
    h1_bias  = smc["h1_bias"]
    m15_bias = smc["m15_bias"]
    adx_15m  = smc["adx_15m"]

    if h1_bias == "RANGING":
        return None, f"Bias Lock: 1H RANGING ({smc['pos_pct']:.0f}%) — no clear trend"
    if m15_bias != h1_bias:
        return None, f"Bias Lock: 1H {h1_bias} vs 15M {m15_bias} mismatch"
    if adx_15m < MIN_ADX_15M:
        return None, f"Chop Guard: 15M ADX {adx_15m:.1f} < {MIN_ADX_15M:.0f} (flat market)"

    allowed_dir = "BUY" if h1_bias == "BULLISH" else "SELL"
    if forced_dir and allowed_dir != forced_dir:
        return None, f"Pyramid Lock: Open trade {forced_dir} hai, bias {allowed_dir}"

    # 2. SMART LOSS-ONLY ANTI-FLIP LOCK
    if pyramid_layer == 1:
        prev_dir = last_trade_dir.get(pair_key)
        if prev_dir and prev_dir != allowed_dir and utc_now() < opposite_dir_lock_until[pair_key]:
            rem_m = int((opposite_dir_lock_until[pair_key] - utc_now()).total_seconds() // 60) + 1
            return None, f"Anti-Flip Lock: Pichhla {prev_dir} SL tha — {allowed_dir} {rem_m}m blocked"

    # 3. 5-PATTERN 5M CANDLE BEHAVIOR GATEKEEPER
    candle_ok, candle_msg = validate_candle_behavior(df_5m, atr, allowed_dir)
    if not candle_ok:
        return None, candle_msg

    # 4. ANTI-CHASE VALUE ZONE + OPPOSING 15M OB WALL SHIELD
    in_sb_or_macro = (ict["kz"]["silver_bullet"] != "Inactive") or ("ACTIVE" in ict["kz"]["macro"])
    vwap_dist_atr  = (spot - amt["vwap"]) / max(atr, 1e-6)

    if allowed_dir == "BUY":
        if smc["pos_pct"] > 72.0 and amt["state"] != "ACCEPT_ABOVE" and pyramid_layer == 1:
            return None, f"Anti-Chase: High Premium ({smc['pos_pct']:.0f}% > 72%) — wait pullback"
        if smc["bear_ob"] and (smc["bear_ob"]["bot"] - atr * 0.45) <= spot <= smc["bear_ob"]["top"]:
            return None, f"Wall Shield: Price opposing 15M Bear OB ({fmt(smc['bear_ob']['bot'], dec)}) ke andar hai"
        if extra.get("score", 0) <= -2:
            return None, f"Bearish Macro/OI Headwind (score {extra['score']})"
    else:
        if smc["pos_pct"] < 28.0 and amt["state"] != "ACCEPT_BELOW" and pyramid_layer == 1:
            return None, f"Anti-Chase: Deep Discount ({smc['pos_pct']:.0f}% < 28%) — wait pullback"
        if smc["bull_ob"] and smc["bull_ob"]["bot"] <= spot <= (smc["bull_ob"]["top"] + atr * 0.45):
            return None, f"Wall Shield: Price opposing 15M Bull OB ({fmt(smc['bull_ob']['top'], dec)}) ke andar hai"
        if extra.get("score", 0) >= 2:
            return None, f"Bullish Macro/OI Tailwind (score {extra['score']})"

    # 5. TRUE 2-STEP INSTITUTIONAL SEQUENCE (NO SELF-CONFIRMING LOOPHOLE)
    smc_triggers, smc_confirms = [], []
    ict_triggers, ict_confirms = [], []

    if allowed_dir == "BUY":
        if smc["tapped_bull_poi"]:
            smc_triggers.append("SMC: 15M Bullish OB / Breaker Tap")
        if smc["tapped_bull_5m_ob"]:
            smc_triggers.append("SMC: 5M Fresh Bullish OB Tap")
        if smc["idm_sweep_bull"]:
            smc_triggers.append(f"SMC: {smc['idm_sweep_txt']}")
        if smc["in_bull_ote"]:
            smc_triggers.append("SMC: Pullback into Bullish OTE")
        if smc["pos_pct"] <= 48.0 and amt["state"] in ("REJECT_VAL", "ACCEPT_ABOVE"):
            smc_triggers.append(f"SMC: Discount Zone + {amt['state_label']}")

        # Independent SMC confirmation (Structure break OR Liquidity Sweep + 15M POI)
        if smc["ltf_broke_up"]:
            smc_confirms.append(f"SMC: {smc['ltf_event']}")
        if smc["tapped_bull_poi"] and (smc["idm_sweep_bull"] or ict["sweep_bias"] == +1):
            smc_confirms.append("SMC: 15M POI + Liquidity Sweep Confirm")

        if ict["sweep_bias"] == +1:
            ict_triggers.append(f"ICT: {ict['sweep_event']}")
        if ict["smt"]["bias"] == +1:
            ict_triggers.append(f"ICT: {ict['smt']['status']}")
        if ict["tapped_bull_fvg"]:
            ict_triggers.append("ICT: 5M Bullish FVG Pullback Tap")
        if spot > ict["midnight_open"] and "DISTRIBUTION" in ict["po3_phase"] and (in_sb_or_macro or (0.0 <= vwap_dist_atr <= 2.4)):
            ict_triggers.append("ICT: PO3 Distribution + VWAP/Macro Aligned")

        # Independent ICT confirmation (Fresh FVG, IFVG, or Sweep + SMT)
        if ict["bull_fvg_fresh"]:
            ict_confirms.append("ICT: Fresh 5M Bullish FVG (BISI)")
        if ict["bull_ifvg_fresh"]:
            ict_confirms.append("ICT: 5M Bullish Inverse FVG (IFVG)")
        if ict["sweep_bias"] == +1 and ict["smt"]["bias"] == +1:
            ict_confirms.append("ICT: Sweep + SMT Institutional Confirm")
    else:
        if smc["tapped_bear_poi"]:
            smc_triggers.append("SMC: 15M Bearish OB / Breaker Tap")
        if smc["tapped_bear_5m_ob"]:
            smc_triggers.append("SMC: 5M Fresh Bearish OB Tap")
        if smc["idm_sweep_bear"]:
            smc_triggers.append(f"SMC: {smc['idm_sweep_txt']}")
        if smc["in_bear_ote"]:
            smc_triggers.append("SMC: Pullback into Bearish OTE")
        if smc["pos_pct"] >= 52.0 and amt["state"] in ("REJECT_VAH", "ACCEPT_BELOW"):
            smc_triggers.append(f"SMC: Premium Zone + {amt['state_label']}")

        if smc["ltf_broke_down"]:
            smc_confirms.append(f"SMC: {smc['ltf_event']}")
        if smc["tapped_bear_poi"] and (smc["idm_sweep_bear"] or ict["sweep_bias"] == -1):
            smc_confirms.append("SMC: 15M POI + Liquidity Sweep Confirm")

        if ict["sweep_bias"] == -1:
            ict_triggers.append(f"ICT: {ict['sweep_event']}")
        if ict["smt"]["bias"] == -1:
            ict_triggers.append(f"ICT: {ict['smt']['status']}")
        if ict["tapped_bear_fvg"]:
            ict_triggers.append("ICT: 5M Bearish FVG Pullback Tap")
        if spot < ict["midnight_open"] and "DISTRIBUTION" in ict["po3_phase"] and (in_sb_or_macro or (-2.4 <= vwap_dist_atr <= 0.0)):
            ict_triggers.append("ICT: PO3 Distribution + VWAP/Macro Aligned")

        if ict["bear_fvg_fresh"]:
            ict_confirms.append("ICT: Fresh 5M Bearish FVG (SIBI)")
        if ict["bear_ifvg_fresh"]:
            ict_confirms.append("ICT: 5M Bearish Inverse FVG (IFVG)")
        if ict["sweep_bias"] == -1 and ict["smt"]["bias"] == -1:
            ict_confirms.append("ICT: Sweep + SMT Institutional Confirm")

    smc_full    = bool(smc_triggers and smc_confirms)
    ict_full    = bool(ict_triggers and ict_confirms)
    cross_combo = bool((smc_triggers and ict_confirms) or (ict_triggers and smc_confirms))

    if not (smc_full or ict_full or cross_combo):
        return None, f"{allowed_dir} candle OK ({candle_msg}), waiting Trigger ({len(smc_triggers)+len(ict_triggers)}) + Structure/FVG Confirm ({len(smc_confirms)+len(ict_confirms)})"

    has_sweep_or_smt = (ict["sweep_bias"] != 0) or (ict["smt"]["bias"] != 0) or smc["idm_sweep_bull"] or smc["idm_sweep_bear"]
    has_htf_poi      = smc["tapped_bull_poi"] or smc["tapped_bear_poi"] or ict["tapped_bull_fvg"] or ict["tapped_bear_fvg"]

    # SETUP GRADING: A++ gets 100% risk budget; A gets 70% risk budget
    if (smc_full and ict_full) or (cross_combo and has_sweep_or_smt and has_htf_poi):
        grade = "A++"
        setup_source = "SMC + ICT"
        setup_badge  = "🔥 A++ SNIPER CONFLUENCE"
        reasons = [candle_msg] + (smc_triggers[:1] or ict_triggers[:1]) + (ict_triggers[:1] if smc_triggers else []) + (smc_confirms[:1] or ict_confirms[:1])
    elif smc_full:
        grade = "A++" if (has_sweep_or_smt and has_htf_poi) else "A"
        setup_source = "SMC"
        setup_badge  = f"🏛️ {grade} SMC SNIPER"
        reasons = [candle_msg] + smc_triggers[:2] + smc_confirms[:1]
    elif ict_full:
        grade = "A++" if (has_sweep_or_smt and has_htf_poi) else "A"
        setup_source = "ICT"
        setup_badge  = f"🕰️ {grade} ICT SNIPER"
        reasons = [candle_msg] + ict_triggers[:2] + ict_confirms[:1]
    else:
        grade = "A"
        setup_source = "SMC + ICT"
        setup_badge  = "⚡ A HYBRID SNIPER"
        reasons = [candle_msg] + (smc_triggers[:1] + ict_triggers[:1]) + (smc_confirms[:1] + ict_confirms[:1])

    if grade != "A++" and pyramid_layer == 1:
        if allowed_dir == "BUY" and vwap_dist_atr > 2.8:
            return None, f"Trap Guard: Overextended +{vwap_dist_atr:.1f}x ATR above VWAP"
        if allowed_dir == "SELL" and vwap_dist_atr < -2.8:
            return None, f"Trap Guard: Overextended {vwap_dist_atr:.1f}x ATR below VWAP"

    # Compute Grade + Pyramid Layer Risk Budget
    grade_mult = 1.00 if grade == "A++" else GRADE_A_RISK_MULT
    layer_mult = PYRAMID_LAYER_MULTS.get(pyramid_layer, 0.60)
    eff_risk   = round(risk_budget_usd * grade_mult * layer_mult, 2)
    eff_cap    = round(dyn_hard_cap * layer_mult, 2)

    entry = round(spot, dec)
    plan, plan_reason = build_competition_trade_plan(snap, allowed_dir, entry, eff_risk, eff_cap)
    if plan is None:
        return None, f"{setup_source} {allowed_dir} ({grade}) mila par SL/TP Guard ne roka: {plan_reason}"

    sb_tag  = " · SILVER BULLET" if ict["kz"]["silver_bullet"] != "Inactive" else ""
    pyr_tag = f" · PYRAMID L{pyramid_layer}" if pyramid_layer > 1 else ""
    return {
        "direction": allowed_dir,
        "action": "BUY (LONG) 🟢" if allowed_dir == "BUY" else "SELL (SHORT) 🔴",
        "setup_source": setup_source,
        "grade": grade,
        "pyramid_layer": pyramid_layer,
        "setup_badge": setup_badge,
        "setup_title": f"{setup_badge}{sb_tag}{pyr_tag}",
        "entry": entry,
        "eff_risk_budget": eff_risk,
        "eff_hard_cap": eff_cap,
        **plan,
        "reasons": reasons[:4]
    }, f"✅ EXECUTED {grade} {setup_source} {allowed_dir} (L{pyramid_layer})"

# =====================================================================
# 9. WALK-FORWARD HISTORICAL BACKTEST SIMULATOR (5M DATA)
# =====================================================================
def run_walkforward_backtest(pair_key):
    df_5m, _, _, _, feed_src = get_synced_ohlc(pair_key)
    if df_5m is None or len(df_5m) < 120:
        return None

    info  = ASSETS[pair_key]
    df    = df_5m.copy()
    hl    = df["High"] - df["Low"]
    hc    = np.abs(df["High"] - df["Close"].shift())
    lc    = np.abs(df["Low"] - df["Close"].shift())
    df["ATR"]   = pd.concat([hl, hc, lc], axis=1).max(axis=1).rolling(14).mean().bfill()
    df["EMA20"] = df["Close"].ewm(span=60, adjust=False).mean()
    df["EMA50"] = df["Close"].ewm(span=180, adjust=False).mean()

    trades_r = []
    i = 65
    n = len(df) - 2
    while i < n:
        c = df.iloc[i]
        o, h, l, cl, atr = float(c["Open"]), float(c["High"]), float(c["Low"]), float(c["Close"]), max(float(c["ATR"]), info["min_sl_dist"] * 0.25)
        rng = max(h - l, 1e-9)
        body_r = abs(cl - o) / rng
        if body_r < 0.45 or rng < atr * 0.55 or rng > atr * 2.5:
            i += 1
            continue

        trend_up = cl > float(c["EMA20"]) and float(c["EMA20"]) > float(c["EMA50"])
        trend_dn = cl < float(c["EMA20"]) and float(c["EMA20"]) < float(c["EMA50"])
        bull_fvg = float(df["Low"].iloc[i]) > float(df["High"].iloc[i - 2]) + atr * 0.16
        bear_fvg = float(df["High"].iloc[i]) < float(df["Low"].iloc[i - 2]) - atr * 0.16
        bos_up   = cl > float(df["High"].iloc[i - 12:i - 2].max())
        bos_dn   = cl < float(df["Low"].iloc[i - 12:i - 2].min())

        direction = None
        if trend_up and cl > o and ((cl - l) / rng >= 0.68) and (bull_fvg or bos_up):
            direction = "BUY"
        elif trend_dn and cl < o and ((cl - l) / rng <= 0.32) and (bear_fvg or bos_dn):
            direction = "SELL"

        if not direction:
            i += 1
            continue

        entry = cl
        if direction == "BUY":
            raw_sl = float(df["Low"].iloc[i - 6:i + 1].min()) - atr * info["sl_atr_buf"]
            sl_d   = max(info["min_sl_dist"], entry - raw_sl)
        else:
            raw_sl = float(df["High"].iloc[i - 6:i + 1].max()) + atr * info["sl_atr_buf"]
            sl_d   = max(info["min_sl_dist"], raw_sl - entry)

        if sl_d > info["max_sl_dist"]:
            i += 1
            continue

        sl_px = entry - sl_d if direction == "BUY" else entry + sl_d
        tp_px = entry + sl_d * TARGET_RR_RATIO if direction == "BUY" else entry - sl_d * TARGET_RR_RATIO
        stage = 0
        exit_r = None

        for j in range(i + 1, min(i + 120, len(df))):
            bj = df.iloc[j]
            bh, bl = float(bj["High"]), float(bj["Low"])
            if direction == "BUY":
                if bl <= sl_px:
                    exit_r = round((sl_px - entry) / sl_d, 2)
                    break
                if bh >= tp_px:
                    exit_r = round(TARGET_RR_RATIO, 2)
                    break
                cur_r = (bh - entry) / sl_d
                if cur_r >= TRAIL_S4_TRIGGER_R and stage < 4:
                    sl_px = max(sl_px, entry + sl_d * TRAIL_S4_FLOOR_R); stage = 4
                elif cur_r >= TRAIL_S3_TRIGGER_R and stage < 3:
                    sl_px = max(sl_px, entry + sl_d * TRAIL_S3_LOCK_R); stage = 3
                elif cur_r >= TRAIL_S2_TRIGGER_R and stage < 2:
                    sl_px = max(sl_px, entry + sl_d * TRAIL_S2_LOCK_R); stage = 2
                elif cur_r >= TRAIL_S1_TRIGGER_R and stage < 1:
                    sl_px = max(sl_px, entry + sl_d * TRAIL_S1_LOCK_R); stage = 1
            else:
                if bh >= sl_px:
                    exit_r = round((entry - sl_px) / sl_d, 2)
                    break
                if bl <= tp_px:
                    exit_r = round(TARGET_RR_RATIO, 2)
                    break
                cur_r = (entry - bl) / sl_d
                if cur_r >= TRAIL_S4_TRIGGER_R and stage < 4:
                    sl_px = min(sl_px, entry - sl_d * TRAIL_S4_FLOOR_R); stage = 4
                elif cur_r >= TRAIL_S3_TRIGGER_R and stage < 3:
                    sl_px = min(sl_px, entry - sl_d * TRAIL_S3_LOCK_R); stage = 3
                elif cur_r >= TRAIL_S2_TRIGGER_R and stage < 2:
                    sl_px = min(sl_px, entry - sl_d * TRAIL_S2_LOCK_R); stage = 2
                elif cur_r >= TRAIL_S1_TRIGGER_R and stage < 1:
                    sl_px = min(sl_px, entry - sl_d * TRAIL_S1_LOCK_R); stage = 1
            i = j

        if exit_r is not None:
            trades_r.append(exit_r)
        i += 4

    wins   = sum(1 for r in trades_r if r > 0.25)
    bes    = sum(1 for r in trades_r if -0.10 <= r <= 0.25)
    losses = sum(1 for r in trades_r if r < -0.10)
    net_r  = round(sum(trades_r), 2)
    gw     = sum(r for r in trades_r if r > 0)
    gl     = abs(sum(r for r in trades_r if r < 0))
    pf     = round(gw / max(gl, 0.01), 2) if trades_r else 0.0
    wr     = round((wins / max(wins + losses, 1)) * 100.0, 1)
    return {"total": len(trades_r), "wins": wins, "bes": bes, "losses": losses, "net_r": net_r, "pf": pf, "wr": wr, "feed": feed_src}

# =====================================================================
# 10. MASTER CHART (5M CANDLES)
# =====================================================================
def generate_master_chart(snap, signal=None):
    try:
        df   = snap["df_5m"].tail(78).copy()
        info = snap["info"]
        dec  = info["decimals"]
        amt  = snap["amt"]
        smc  = snap["smc"]
        ict  = snap["ict"]
        spot = snap["spot"]

        fig = plt.figure(figsize=(11.0, 6.2), dpi=110, facecolor="#ffffff")
        ax  = fig.add_axes([0.02, 0.08, 0.84, 0.80], facecolor="#ffffff")

        n      = len(df)
        x      = np.arange(n)
        opens, highs, lows, closes = df["Open"].values.astype(float), df["High"].values.astype(float), df["Low"].values.astype(float), df["Close"].values.astype(float)
        y_lo, y_hi = float(np.min(lows)), float(np.max(highs))
        if signal:
            y_lo = min(y_lo, signal["sl"], signal["tp1"])
            y_hi = max(y_hi, signal["sl"], signal["tp1"])
            # Keep chart readable even with 6R-8R open runner TP
            tp_cap_view = signal["entry"] + (signal["sl_dist"] * 3.5) if signal["direction"] == "BUY" else signal["entry"] - (signal["sl_dist"] * 3.5)
            y_lo = min(y_lo, tp_cap_view)
            y_hi = max(y_hi, tp_cap_view)
        span    = max(y_hi - y_lo, 1e-6)
        right_x = n + 14

        ax.axhspan(amt["val"], amt["vah"], color="#3b82f6", alpha=0.05, zorder=1)
        ax.axhline(amt["vwap"], color="#7c3aed", linestyle="-.", linewidth=1.0, alpha=0.85, zorder=2)
        ax.text(n * 0.30, amt["vwap"], f" VWAP ({fmt(amt['vwap'], dec)})", fontsize=6.9, fontweight="bold", color="#7c3aed", va="bottom")

        def _draw_zone(z, label, col, xr=0.55, al=0.15):
            if not z:
                return
            if not (y_lo - span * 0.2 <= z["top"] <= y_hi + span * 0.2 or y_lo - span * 0.2 <= z["bot"] <= y_hi + span * 0.2):
                return
            xs = int(n * xr)
            ax.add_patch(mpatches.Rectangle((xs, z["bot"]), n - xs + 2, max(z["top"] - z["bot"], span * 0.004), facecolor=col, edgecolor=col, alpha=al, linewidth=0.7, zorder=2))
            ax.text(n + 1.5, (z["top"] + z["bot"]) / 2.0, label, fontsize=6.3, fontweight="bold", color=col, ha="right", va="center", zorder=6)

        _draw_zone(ict["bull_fvg"],   "BULL FVG",    "#10b981", 0.60, 0.16)
        _draw_zone(ict["bear_fvg"],   "BEAR FVG",    "#ef4444", 0.60, 0.16)
        _draw_zone(smc["bull_ob"],    "15M BULL OB", "#047857", 0.30, 0.13)
        _draw_zone(smc["bear_ob"],    "15M BEAR OB", "#b91c1c", 0.30, 0.13)
        _draw_zone(smc["bull_ob_5m"], "5M BULL OB",  "#16a34a", 0.52, 0.11)
        _draw_zone(smc["bear_ob_5m"], "5M BEAR OB",  "#dc2626", 0.52, 0.11)

        bull, bear = closes >= opens, closes < opens
        min_h = span * 0.004
        ax.vlines(x[bull], lows[bull], highs[bull], color="#089981", linewidth=1.1, zorder=4)
        ax.vlines(x[bear], lows[bear], highs[bear], color="#f23645", linewidth=1.1, zorder=4)
        ax.bar(x[bull], np.maximum(np.abs(closes[bull] - opens[bull]), min_h), bottom=np.minimum(opens[bull], closes[bull]), width=0.65, color="#089981", zorder=4)
        ax.bar(x[bear], np.maximum(np.abs(closes[bear] - opens[bear]), min_h), bottom=np.minimum(opens[bear], closes[bear]), width=0.65, color="#f23645", zorder=4)

        if signal:
            x0, w = n - 1, 13
            ent, sl, tp1, tp2 = signal["entry"], signal["sl"], signal["tp1"], signal["tp2"]
            tp_draw = min(tp2, y_hi) if signal["direction"] == "BUY" else max(tp2, y_lo)
            ax.add_patch(mpatches.Rectangle((x0, min(ent, sl)),      w, abs(ent - sl),      facecolor="#f23645", alpha=0.18, edgecolor="#f23645", linewidth=0.9, zorder=5))
            ax.add_patch(mpatches.Rectangle((x0, min(ent, tp_draw)), w, abs(tp_draw - ent), facecolor="#089981", alpha=0.16, edgecolor="#089981", linewidth=0.9, zorder=5))
            ax.plot([x0 - 2, right_x], [ent, ent], color="#2563eb", linestyle="--", linewidth=1.3, zorder=7)
            ax.plot([x0, x0 + w], [tp1, tp1], color="#f59e0b", linestyle="--", linewidth=1.0, zorder=6)
            ax.plot([x0, x0 + w], [tp_draw, tp_draw], color="#089981", linewidth=1.4, zorder=6)
            ax.plot([x0, x0 + w], [sl, sl],   color="#f23645", linewidth=1.4, zorder=6)

            for y_lvl, lbl, bg in [
                (tp_draw, f" TP {fmt(tp2, dec)} (1:{signal['actual_rr']:.1f}) ", "#089981"),
                (tp1,     f" BE {fmt(tp1, dec)} ",                               "#d97706"),
                (ent,     f" ENTRY {fmt(ent, dec)} ",                            "#2563eb"),
                (sl,      f" SL {fmt(sl, dec)} ",                                "#f23645")
            ]:
                ax.text(right_x + 0.3, y_lvl, lbl, fontsize=7.1, fontweight="bold", color="#ffffff", va="center", ha="left",
                        bbox=dict(boxstyle="square,pad=0.16", facecolor=bg, edgecolor="none"), clip_on=False, zorder=10)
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

        mode_hdr = f"{signal['grade']} {signal['setup_source']} L{signal['pyramid_layer']} ({signal['direction']} · 1:{signal['actual_rr']:.1f}R)" if signal else f"LIVE SNIPER ANALYSIS (5M · {snap['feed_src']})"
        fig.text(0.02, 0.945, f"{info['mt5_name']} • {mode_hdr}", fontsize=10.0, fontweight="bold", color="#0f172a")
        fig.text(0.02, 0.908, f"1H: {smc['h1_bias']} / 15M: {smc['m15_bias']} | ADX: {smc['adx_15m']} | {smc['pd_zone']} | {ict['kz']['killzone']}", fontsize=8.0, fontweight="bold", color="#334155")
        sub_foot = f"SL: {fmt(signal['sl_dist'], dec)} pts | Lot: {signal['lot']:.2f} | Risk: ${signal['risk_usd']:,.0f} | 4-Stage Open Trail" if signal else f"PO3: {ict['po3_phase']} | All Sessions ON ({snap['feed_src']})"
        fig.text(0.02, 0.018, sub_foot, fontsize=8.0, color="#475569")

        buf = io.BytesIO()
        plt.savefig(buf, format="png", dpi=110, facecolor="#ffffff")
        plt.close(fig)
        buf.seek(0)
        return buf
    except Exception as e:
        print(f"Chart Error: {e}", flush=True)
        return None

# =====================================================================
# 11. TELEGRAM REPORTS & COMMANDS
# =====================================================================
def _zone_txt(z, dec):
    return f"<code>{fmt(z['bot'], dec)}–{fmt(z['top'], dec)}</code>" if z else "None"

def format_signal_caption(snap, sig, exec_res, risk_mode):
    info  = snap["info"]
    dec   = info["decimals"]
    ict   = snap["ict"]
    daily_limit, _, _, _ = get_dynamic_daily_limits()
    checklist = "\n".join([f"✅ {esc(r)}" for r in sig["reasons"]])
    note_line = f"\nℹ️ <b>Exec Detail:</b> <i>{esc(exec_res['exec_note'])}</i>" if exec_res.get("exec_note") else ""

    return (
        f"🚨 <b>SNIPER SNOWBALL — {esc(info['mt5_name'])} (L{sig['pyramid_layer']})</b> 🚨\n"
        f"🤖 <b>Match-Trader:</b> <b>{esc(exec_res['status'])}</b>{note_line}\n"
        f"🏷️ <b>Engine:</b> <b>{esc(sig['setup_title'])}</b> | {esc(risk_mode)}\n\n"
        f"📢 <b>Action:</b> <b>{esc(sig['action'])}</b> | 🕒 {esc(ict['kz']['killzone'])}\n"
        f"🎯 <b>ENTRY:</b> <b><code>{fmt(sig['entry'], dec)}</code></b> | 💼 <b>Lot:</b> <b><code>{sig['lot']:.2f}</code></b>\n"
        f"🚀 <b>Open Runner TP (1:{sig['actual_rr']:.1f} · {fmt(sig['tp_dist'], dec)} pts):</b> <b><code>{fmt(sig['tp2'], dec)}</code></b> (<code>+${sig['reward_usd']:,.0f}</code>)\n"
        f"🛡️ <b>4-Stage Trail:</b> +1.15R BE (<code>{fmt(sig['tp1'], dec)}</code>) ➔ +2R(+1R) ➔ +3.2R(+2R) ➔ 15M Trail\n"
        f"🛑 <b>SL ({fmt(sig['sl_dist'], dec)} pts):</b> <code>{fmt(sig['sl'], dec)}</code> (Risk: <code>${sig['risk_usd']:,.2f}</code>)\n\n"
        f"🔍 <b>Confirmations:</b>\n{checklist}\n\n"
        f"💰 <b>Equity:</b> <code>${broker_equity:,.2f}</code> | Daily ({daily_pnl_source}): <code>${daily_pnl:+,.2f}</code> / -${daily_limit:,.0f}"
    )

def format_analysis_caption(snap, section="ALL"):
    info, dec, amt, smc, ict = snap["info"], snap["info"]["decimals"], snap["amt"], snap["smc"], snap["ict"]
    head = f"🧠 <b>{esc(info['mt5_name'])} • {esc(snap['feed_src'])}</b>\n📍 <b>Spot:</b> <code>{fmt(snap['spot'], dec)}</code> | ADX: <code>{smc['adx_15m']}</code> | 🕒 {esc(ict['kz']['killzone'])}\n\n"
    smc_b = (
        f"🏛️ <b>SMC:</b> 1H <b>{esc(smc['h1_bias'])}</b> / 15M <b>{esc(smc['m15_bias'])}</b> ({esc(smc['pd_zone'])}) | {esc(smc['ltf_event'])}\n"
        f"• <b>15M OB:</b> Bull {_zone_txt(smc['bull_ob'], dec)} | Bear {_zone_txt(smc['bear_ob'], dec)}\n"
        f"• <b>5M OB:</b> Bull {_zone_txt(smc['bull_ob_5m'], dec)} | Bear {_zone_txt(smc['bear_ob_5m'], dec)} | <b>IDM:</b> {esc(smc['idm_sweep_txt'])}\n\n"
    )
    ict_b = (
        f"🕰️ <b>ICT:</b> {esc(ict['po3_phase'])} | SB: {esc(ict['kz']['silver_bullet'])}\n"
        f"• <b>5M FVG:</b> Bull {_zone_txt(ict['bull_fvg'], dec)} | Bear {_zone_txt(ict['bear_fvg'], dec)}\n"
        f"• <b>Sweep:</b> {esc(ict['sweep_event'])} | <b>SMT:</b> {esc(ict['smt']['status'])}\n"
        f"• <b>VWAP:</b> <code>{fmt(amt['vwap'], dec)}</code> ({esc(amt['state_label'])})"
    )
    if section == "SMC":
        return head + smc_b
    if section == "ICT":
        return head + ict_b
    return head + smc_b + ict_b

def send_analysis_report(pair_key, section="ALL"):
    send_chat_action("upload_photo")
    snap = build_full_master_snapshot(pair_key)
    if snap is None:
        send_tg_message(f"⚠️ {esc(pair_key)} data load nahi hua.")
        return
    send_tg_photo(format_analysis_caption(snap, section=section), generate_master_chart(snap))

def send_why_report():
    sync_broker_account_and_positions()
    avail, r_mode, dyn_cap = get_dynamic_competition_risk()
    daily_limit, _, _, scale = get_dynamic_daily_limits()
    lines = ["🔎 <b>LIVE SCANNER DIAGNOSTIC (/why)</b>"]
    for p_key, p_info in ASSETS.items():
        snap = build_full_master_snapshot(p_key)
        if snap is None:
            lines.append(
                f"\n• <b>{p_info['mt5_name']}</b>\n"
                f"  └ <b>Status:</b> Data fetch pending"
            )
            continue
        pair_open = [t for t in open_trades if t["pair_key"] == p_key]
        if pair_open:
            all_be  = all(t.get("be_locked", False) for t in pair_open)
            layers  = len({t.get("pyramid_layer", 1) for t in pair_open})
            if not all_be:
                reason = f"Open L{layers} ({pair_open[0]['direction']}) — waiting +1.15R BE lock before Pyramid"
            elif layers >= MAX_PYRAMID_LAYERS:
                reason = f"Max {MAX_PYRAMID_LAYERS} Pyramid layers active on {pair_open[0]['direction']}"
            else:
                _, reason = evaluate_master_smc_ict_signal(
                    snap, max(avail, round(BASE_RISK_USD * scale, 2)), dyn_cap,
                    pyramid_layer=layers + 1, forced_dir=pair_open[0]["direction"]
                )
        else:
            _, reason = evaluate_master_smc_ict_signal(
                snap, max(avail, round(BASE_RISK_USD * scale, 2)), dyn_cap
            )
        last_skip_reason[p_key] = reason
        lines.append(
            f"\n• <b>{p_info['mt5_name']}</b> — <code>{fmt(snap['spot'], p_info['decimals'])}</code>\n"
            f"  ├ <b>Bias:</b> 1H <code>{snap['smc']['h1_bias']}</code> | 15M <code>{snap['smc']['m15_bias']}</code> | <b>ADX:</b> <code>{snap['smc']['adx_15m']}</code> | <b>ATR:</b> <code>{fmt(snap['atr_5m'], p_info['decimals'])}</code>\n"
            f"  └ <b>Status:</b> {esc(reason)}"
        )
    lines.append(
        f"\n━━━━━━━━━━━━━━━━━━━━\n"
        f"🛡️ <b>Risk Mode:</b> {esc(r_mode)}\n"
        f"💰 <b>Avail:</b> <code>${avail:,.0f}</code> | <b>5% Limit:</b> <code>${daily_limit:,.0f}</code> | 🕒 {ist_now().strftime('%I:%M %p IST')}"
    )
    send_tg_message("\n".join(lines))

def send_backtest_summary():
    sync_broker_account_and_positions()
    send_chat_action("typing")
    daily_limit, _, _, _ = get_dynamic_daily_limits()
    g_bt = run_walkforward_backtest("XAU/USD")
    b_bt = run_walkforward_backtest("BTC/USD")
    n_bt = run_walkforward_backtest("NDX100")

    def _fmt_bt(name, r):
        if not r:
            return f"• <b>{name}:</b> Insufficient bars"
        return f"• <b>{name} ({r['feed']}):</b> {r['total']} trades | W:{r['wins']} BE:{r['bes']} L:{r['losses']} | WR: <b>{r['wr']}%</b> | PF: <b>{r['pf']}</b> | Net: <b><code>{r['net_r']:+.2f}R</code></b>"

    msg = (
        f"📊 <b>LIVE COMPETITION + 5-DAY WALK-FORWARD BACKTEST</b>\n\n"
        f"💰 <b>Real Match-Trader Equity:</b> <b><code>${broker_equity:,.2f}</code></b> (Net: <code>${total_pnl:+,.2f}</code>)\n"
        f"📅 <b>Daily PnL ({daily_pnl_source}):</b> <code>${daily_pnl:+,.2f}</code> / -${daily_limit:,.0f} | <b>Open Tickets:</b> {len(open_trades)}\n\n"
        f"🧪 <b>Recent 5M Walk-Forward Sim (6R Runner + 4-Stage Trail):</b>\n"
        f"{_fmt_bt('XAUUSD', g_bt)}\n"
        f"{_fmt_bt('BTCUSD', b_bt)}\n"
        f"{_fmt_bt('NDX100', n_bt)}\n"
        f"<i>(Past 5M simulation is illustrative only.)</i>"
    )
    send_tg_message(msg)

def send_status():
    sync_broker_account_and_positions()
    avail_risk, r_mode, dyn_cap = get_dynamic_competition_risk()
    daily_limit, daily_lock, _, scale = get_dynamic_daily_limits()
    eff_scale = max(1.0, dyn_cap / HARD_MAX_RISK_USD)
    acct   = mt_check_account()
    xau_sp = mt_resolve_symbol_spec("XAU/USD", eff_scale)
    btc_sp = mt_resolve_symbol_spec("BTC/USD", eff_scale)
    ndx_sp = mt_resolve_symbol_spec("NDX100", eff_scale)
    xau_q  = mt_get_live_quote(xau_sp["symbol"], ASSETS["XAU/USD"]["spread_cost"])
    btc_q  = mt_get_live_quote(btc_sp["symbol"], ASSETS["BTC/USD"]["spread_cost"])
    ndx_q  = mt_get_live_quote(ndx_sp["symbol"], ASSETS["NDX100"]["spread_cost"])
    xau_qt = f"{xau_q['bid']:,.2f}/{xau_q['ask']:,.2f} (Sp:{xau_q['spread']:.2f})" if xau_q else "❌ N/A"
    btc_qt = f"{btc_q['bid']:,.2f}/{btc_q['ask']:,.2f} (Sp:{btc_q['spread']:.1f})" if btc_q else "❌ N/A"
    ndx_qt = f"{ndx_q['bid']:,.2f}/{ndx_q['ask']:,.2f} (Sp:{ndx_q['spread']:.2f})" if ndx_q else "❌ N/A"
    open_s = ", ".join([f"{t['mt5_name']} L{t.get('pyramid_layer', 1)} {t['direction']} {t['lot']}L (Stg{t.get('trail_stage', 0)})" for t in open_trades]) or "None"

    msg = (
        f"⚡ <b>SNIPER + SNOWBALL BOT STATUS (XAU + BTC + NDX100)</b>\n\n"
        f"🤖 <b>Match-Trader:</b> <b>{esc(acct['status'])}</b>\n"
        f"📡 <b>Live Quotes:</b>\n"
        f"  • XAU (<code>{esc(xau_sp['symbol'])}</code>): <code>{esc(xau_qt)}</code>\n"
        f"  • BTC (<code>{esc(btc_sp['symbol'])}</code>): <code>{esc(btc_qt)}</code>\n"
        f"  • NDX (<code>{esc(ndx_sp['symbol'])}</code>): <code>{esc(ndx_qt)}</code>\n\n"
        f"🎯 <b>Sniper Guards:</b> 1H+15M EMA Stack · ADX &gt;= {MIN_ADX_15M:.0f} · 2-Step Proof · Wall Shield · Spread Cap\n"
        f"❄️ <b>Snowball Engine:</b> Max {MAX_PYRAMID_LAYERS} Pyramid Layers · 35% House-Money · 6R–8R Runner · 23:35 UTC Shield\n"
        f"🛡️ <b>Risk Mode:</b> <b>{esc(r_mode)}</b> (A++: <code>${avail_risk:,.0f}</code> | A: <code>${avail_risk*GRADE_A_RISK_MULT:,.0f}</code>)\n"
        f"💰 <b>Real Equity:</b> <code>${broker_equity:,.2f}</code> (Overall: <code>${total_pnl:+,.2f}</code> / -$10,000)\n"
        f"📉 <b>Daily PnL ({daily_pnl_source}):</b> <code>${daily_pnl:+,.2f}</code> / -${daily_limit:,.0f} (Lock: -${daily_lock:,.0f})\n"
        f"📂 <b>Open Tickets ({len(open_trades)}):</b> {esc(open_s)}\n\n"
        f"⚡ Commands: <code>/gold</code>, <code>/btc</code>, <code>/ndx</code>, <code>/why</code>, <code>/smc</code>, <code>/ict</code>, <code>/backtest</code>, <code>/status</code>"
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
    global last_update_id, trades_today, losses_today, open_trades, closed_trades
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        r = TELEGRAM_SESSION.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates", params={"offset": last_update_id + 1, "timeout": 0}, timeout=2.5).json()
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
            elif txt in ["/why", "why", "/scan", "scan"]:
                send_why_report()
            elif txt in ["/backtest", "backtest", "/report", "report"]:
                send_backtest_summary()
            elif txt in ["/reset", "reset"]:
                trades_today, losses_today, closed_trades = 0, 0, []
                open_trades = []
                for k in ASSETS:
                    last_trade_dir[k] = None
                    opposite_dir_lock_until[k] = datetime.min.replace(tzinfo=timezone.utc)
                sync_broker_account_and_positions(startup=True)
                send_tg_message(f"✅ <b>Re-synced cleanly with Match-Trader (Equity: ${broker_equity:,.2f}, Open: {len(open_trades)}).</b>")
            elif txt in ["/all", "all"]:
                for p_key in ASSETS:
                    send_analysis_report(p_key, "ALL")
            elif txt in ["/smc", "smc"]:
                for p_key in ASSETS:
                    send_analysis_report(p_key, "SMC")
            elif txt in ["/ict", "ict"]:
                for p_key in ASSETS:
                    send_analysis_report(p_key, "ICT")
            else:
                for p_key, p_info in ASSETS.items():
                    if txt in p_info["cmd_keys"]:
                        send_analysis_report(p_key, "ALL")
                        break
    except Exception:
        pass

# =====================================================================
# 12. 4-STAGE WIDE RUNNER TRAIL + PRE-ROLLOVER SHIELD + MAIN LOOP
# =====================================================================
def manage_open_trades(pair_key, df_5m, df_15m, spot, dec):
    bar_hi  = max(spot, float(df_5m["High"].iloc[-1]))
    bar_lo  = min(spot, float(df_5m["Low"].iloc[-1]))
    atr_5m  = max(compute_atr(df_5m, 14), 1e-6)
    atr_15m = max(compute_atr(df_15m, 14), atr_5m * 1.4)
    now_u   = utc_now()
    in_rollover_window = (now_u.hour == ROLLOVER_LOCK_UTC_HR and now_u.minute >= ROLLOVER_LOCK_UTC_MIN)

    for tr in list(open_trades):
        if tr["pair_key"] != pair_key:
            continue

        init_r = max(float(tr.get("initial_sl_dist") or tr.get("sl_dist") or 1.0), 1e-6)
        ent    = float(tr["entry"])
        cur_sl = float(tr["sl"])
        stage  = int(tr.get("trail_stage", 0))
        cur_r  = ((bar_hi - ent) / init_r) if tr["direction"] == "BUY" else ((ent - bar_lo) / init_r)
        spot_r = ((spot - ent) / init_r)   if tr["direction"] == "BUY" else ((ent - spot) / init_r)

        new_sl    = None
        new_stage = stage
        stage_lbl = ""

        # PRE-ROLLOVER BREACH SHIELD (23:35-23:58 UTC): Lock ~72% of big floating winners
        if in_rollover_window and spot_r >= 1.20 and not tr.get("rollover_locked"):
            if tr["direction"] == "BUY":
                tight_sl = round(min(ent + (spot - ent) * 0.72, spot - atr_5m * 0.55), dec)
                if tight_sl > cur_sl and tight_sl < spot:
                    new_sl, new_stage, stage_lbl = tight_sl, max(stage, 3), "🌙 PRE-ROLLOVER PROFIT LOCK (72%)"
            else:
                tight_sl = round(max(ent - (ent - spot) * 0.72, spot + atr_5m * 0.55), dec)
                if (cur_sl == 0 or tight_sl < cur_sl) and tight_sl > spot:
                    new_sl, new_stage, stage_lbl = tight_sl, max(stage, 3), "🌙 PRE-ROLLOVER PROFIT LOCK (72%)"
            if new_sl is not None:
                mod_res = mt_modify_sl(tr.get("mt_position_id"), new_sl, dec)
                if mod_res["ok"] or (not AUTO_TRADE_ENABLED):
                    tr["sl"]              = new_sl
                    tr["trail_stage"]     = new_stage
                    tr["be_locked"]       = True
                    tr["rollover_locked"] = True
                    tr["risk_usd"]        = 0.0
                    save_local_state()
                    send_tg_message(
                        f"{stage_lbl} — <b>{esc(tr['mt5_name'])} (L{tr.get('pyramid_layer', 1)} · {tr['lot']:.2f}L)</b>\n"
                        f"🤖 {esc(mod_res['status'])}\n"
                        f"📍 Protected before UTC daily reset: <code>{fmt(new_sl, dec)}</code>"
                    )
                continue

        # STAGE 4 (+4.5R+): Wide 15M swing runner trail (min +3.0R floor)
        if cur_r >= TRAIL_S4_TRIGGER_R:
            if tr["direction"] == "BUY":
                sw15_sl  = float(df_15m.iloc[-4:-1]["Low"].min()) - (atr_15m * 0.30) if len(df_15m) >= 5 else (ent + init_r * TRAIL_S4_FLOOR_R)
                floor_sl = ent + init_r * TRAIL_S4_FLOOR_R
                cand_sl  = round(max(sw15_sl, floor_sl), dec)
                if cand_sl > cur_sl + (init_r * 0.15) and cand_sl < (spot - atr_5m * 0.35):
                    new_sl, new_stage, stage_lbl = cand_sl, 4, "🚀 STAGE 4 WIDE 15M RUNNER TRAIL"
            else:
                sw15_sl  = float(df_15m.iloc[-4:-1]["High"].max()) + (atr_15m * 0.30) if len(df_15m) >= 5 else (ent - init_r * TRAIL_S4_FLOOR_R)
                floor_sl = ent - init_r * TRAIL_S4_FLOOR_R
                cand_sl  = round(min(sw15_sl, floor_sl), dec)
                if (cur_sl == 0 or cand_sl < cur_sl - (init_r * 0.15)) and cand_sl > (spot + atr_5m * 0.35):
                    new_sl, new_stage, stage_lbl = cand_sl, 4, "🚀 STAGE 4 WIDE 15M RUNNER TRAIL"

        # STAGE 3 (+3.2R): Lock +2.0R profit
        elif cur_r >= TRAIL_S3_TRIGGER_R and stage < 3:
            cand_sl = round(ent + init_r * TRAIL_S3_LOCK_R, dec) if tr["direction"] == "BUY" else round(ent - init_r * TRAIL_S3_LOCK_R, dec)
            if (tr["direction"] == "BUY" and cand_sl > cur_sl) or (tr["direction"] == "SELL" and (cur_sl == 0 or cand_sl < cur_sl)):
                new_sl, new_stage, stage_lbl = cand_sl, 3, "💎 STAGE 3 PROFIT LOCK (+2.0R)"

        # STAGE 2 (+2.0R): Lock +1.0R profit
        elif cur_r >= TRAIL_S2_TRIGGER_R and stage < 2:
            cand_sl = round(ent + init_r * TRAIL_S2_LOCK_R, dec) if tr["direction"] == "BUY" else round(ent - init_r * TRAIL_S2_LOCK_R, dec)
            if (tr["direction"] == "BUY" and cand_sl > cur_sl) or (tr["direction"] == "SELL" and (cur_sl == 0 or cand_sl < cur_sl)):
                new_sl, new_stage, stage_lbl = cand_sl, 2, "💰 STAGE 2 PROFIT LOCK (+1.0R)"

        # STAGE 1 (+1.15R): Move SL to Breakeven (+0.10R) -> Unlocks Risk-Free Pyramiding!
        elif cur_r >= TRAIL_S1_TRIGGER_R and stage < 1:
            cand_sl = round(ent + init_r * TRAIL_S1_LOCK_R, dec) if tr["direction"] == "BUY" else round(ent - init_r * TRAIL_S1_LOCK_R, dec)
            if (tr["direction"] == "BUY" and cand_sl > cur_sl) or (tr["direction"] == "SELL" and (cur_sl == 0 or cand_sl < cur_sl)):
                new_sl, new_stage, stage_lbl = cand_sl, 1, "🛡️ STAGE 1 BREAKEVEN LOCK (+1.15R · PYRAMID UNLOCKED)"

        if new_sl is not None:
            mod_res = mt_modify_sl(tr.get("mt_position_id"), new_sl, dec)
            if mod_res["ok"] or (not AUTO_TRADE_ENABLED):
                tr["sl"]          = new_sl
                tr["trail_stage"] = new_stage
                tr["be_locked"]   = True
                tr["risk_usd"]    = 0.0
                save_local_state()
                send_tg_message(
                    f"{stage_lbl} — <b>{esc(tr['mt5_name'])} (L{tr.get('pyramid_layer', 1)} · {tr['lot']:.2f}L)</b>\n"
                    f"🤖 {esc(mod_res['status'])}\n"
                    f"📍 New Protected SL: <code>{fmt(new_sl, dec)}</code> | Runner TP: <code>{fmt(tr['tp2'], dec)}</code>"
                )

def scan_markets():
    global current_day_utc, trades_today, losses_today, day_start_equity

    now_u = utc_now()
    if now_u.date() != current_day_utc:
        current_day_utc  = now_u.date()
        trades_today     = 0
        losses_today     = 0
        day_start_equity = broker_equity if broker_equity > 0 else broker_balance
        for t in open_trades:
            t["rollover_locked"] = False

    sync_broker_account_and_positions()

    for pair_key, info in ASSETS.items():
        check_commands()
        if (not info["is_crypto"]) and (not is_gold_market_open()):
            last_skip_reason[pair_key] = "Weekend Closed"
            continue

        snap = build_full_master_snapshot(pair_key)
        if snap is None:
            last_skip_reason[pair_key] = "Data feed retry"
            continue

        manage_open_trades(pair_key, snap["df_5m"], snap["df_15m"], snap["spot"], info["decimals"])

        avail_risk, risk_mode, dyn_hard_cap = get_dynamic_competition_risk()
        if avail_risk <= 0:
            last_skip_reason[pair_key] = f"Risk Guard Locked ({risk_mode})"
            continue

        if daily_pnl < 0 and any(not t.get("be_locked") for t in open_trades):
            last_skip_reason[pair_key] = "Defense Guard: 1 active risk trade limit while Daily PnL < $0"
            continue

        # CHECK EXISTING POSITIONS & RISK-FREE PYRAMIDING ELIGIBILITY
        pair_open     = [t for t in open_trades if t["pair_key"] == pair_key]
        pyramid_layer = 1
        forced_dir    = None

        if pair_open:
            all_be        = all(t.get("be_locked", False) for t in pair_open)
            active_layers = len({t.get("pyramid_layer", 1) for t in pair_open})
            if not all_be:
                last_skip_reason[pair_key] = f"Open L{active_layers} ({pair_open[0]['direction']}) — waiting +1.15R BE lock"
                continue
            if active_layers >= MAX_PYRAMID_LAYERS:
                last_skip_reason[pair_key] = f"Max {MAX_PYRAMID_LAYERS} Pyramid layers active"
                continue
            if daily_pnl < 0:
                last_skip_reason[pair_key] = "Pyramid OFF while Daily PnL < $0"
                continue

            forced_dir = pair_open[0]["direction"]
            last_tr    = pair_open[-1]
            last_ent   = float(last_tr["entry"])
            last_sl_d  = max(float(last_tr.get("initial_sl_dist") or last_tr.get("sl_dist") or info["min_sl_dist"]), 1e-6)
            adv_dist   = (snap["spot"] - last_ent) if forced_dir == "BUY" else (last_ent - snap["spot"])
            if adv_dist < (last_sl_d * PYRAMID_STEP_MIN_R):
                last_skip_reason[pair_key] = f"Pyramid L{active_layers+1} ready — waiting +{PYRAMID_STEP_MIN_R:.1f}R progress above L{active_layers}"
                continue
            pyramid_layer = active_layers + 1

        if utc_now() < pair_cooldown_until[pair_key]:
            last_skip_reason[pair_key] = "Post-trade cooldown"
            continue

        closed_ts = snap["df_5m"].index[-2]
        if last_signal_candle[pair_key] == closed_ts:
            continue

        sig, reason = evaluate_master_smc_ict_signal(
            snap, avail_risk, dyn_hard_cap,
            pyramid_layer=pyramid_layer, forced_dir=forced_dir
        )
        last_skip_reason[pair_key] = reason
        if sig:
            last_signal_candle[pair_key] = closed_ts

            exec_res = mt_open_market_order(
                pair_key,
                sig["direction"],
                sig["entry"],
                sig["sl_dist"],
                sig["tp_dist"],
                sig["eff_risk_budget"],
                sig["eff_hard_cap"],
                dec=info["decimals"],
                comment=f"{sig['grade']} {sig['setup_source']} L{pyramid_layer}"
            )

            if exec_res["ok"] and exec_res["tickets"]:
                c_size = float(info["contract_size"])
                sig["entry"]      = exec_res["broker_entry"]
                sig["sl"]         = exec_res["sl"]
                sig["tp2"]        = exec_res["tp"]
                sig["sl_dist"]    = round(abs(sig["entry"] - sig["sl"]), info["decimals"])
                sig["tp_dist"]    = round(abs(sig["tp2"] - sig["entry"]), info["decimals"])
                sig["tp1"]        = round(sig["entry"] + sig["sl_dist"] * TRAIL_S1_TRIGGER_R, info["decimals"]) if sig["direction"] == "BUY" else round(sig["entry"] - sig["sl_dist"] * TRAIL_S1_TRIGGER_R, info["decimals"])
                sig["actual_rr"]  = round(sig["tp_dist"] / max(sig["sl_dist"], 1e-9), 2)
                sig["lot"]        = exec_res["total_lot"]
                sig["risk_usd"]   = exec_res["total_risk"]
                sig["reward_usd"] = round(sig["tp_dist"] * sig["lot"] * c_size, 2)

                trades_today += 1
                last_trade_dir[pair_key] = sig["direction"]
                for tk in exec_res["tickets"]:
                    tk_sl_d = round(abs(tk["entry"] - tk["sl"]), info["decimals"])
                    tk_tp_d = round(abs(tk["tp"] - tk["entry"]), info["decimals"])
                    rec = {
                        **sig,
                        "pair_key": pair_key,
                        "mt5_name": info["mt5_name"],
                        "broker_symbol": info["broker_symbol"],
                        "mt_position_id": tk["position_id"],
                        "pyramid_layer": pyramid_layer,
                        "entry": tk["entry"],
                        "sl": tk["sl"],
                        "tp2": tk["tp"],
                        "sl_dist": tk_sl_d,
                        "initial_sl_dist": max(tk_sl_d, info["min_sl_dist"]),
                        "tp_dist": tk_tp_d,
                        "lot": tk["lot"],
                        "risk_usd": tk["risk_usd"],
                        "reward_usd": round(tk_tp_d * tk["lot"] * c_size, 2),
                        "trail_stage": 0,
                        "be_locked": False,
                        "rollover_locked": False
                    }
                    open_trades.append(rec)
                    log_trade_csv(rec, "OPENED", 0.0, 0.0)
                save_local_state()
            else:
                pair_cooldown_until[pair_key] = utc_now() + timedelta(minutes=2)

            buf = generate_master_chart(snap, signal=sig)
            send_tg_photo(format_signal_caption(snap, sig, exec_res, risk_mode), buf)

if __name__ == "__main__":
    print("Starting Sniper + Snowball Competition Engine (XAU + BTC + NDX100)...", flush=True)
    flush_old_updates()
    load_local_state()
    sync_broker_account_and_positions(startup=True)

    acct_check = mt_check_account()
    avail_r, r_mode, dyn_cap = get_dynamic_competition_risk()
    daily_limit, daily_lock, _, scale = get_dynamic_daily_limits()
    eff_scale = max(1.0, dyn_cap / HARD_MAX_RISK_USD)

    xau_sp = mt_resolve_symbol_spec("XAU/USD", eff_scale)
    btc_sp = mt_resolve_symbol_spec("BTC/USD", eff_scale)
    ndx_sp = mt_resolve_symbol_spec("NDX100", eff_scale)
    xau_q  = mt_get_live_quote(xau_sp["symbol"], ASSETS["XAU/USD"]["spread_cost"])
    btc_q  = mt_get_live_quote(btc_sp["symbol"], ASSETS["BTC/USD"]["spread_cost"])
    ndx_q  = mt_get_live_quote(ndx_sp["symbol"], ASSETS["NDX100"]["spread_cost"])
    xau_qt = f"{xau_q['bid']:,.2f}/{xau_q['ask']:,.2f} (Sp:{xau_q['spread']:.2f})" if xau_q else "❌ N/A"
    btc_qt = f"{btc_q['bid']:,.2f}/{btc_q['ask']:,.2f} (Sp:{btc_q['spread']:.1f})" if btc_q else "❌ N/A"
    ndx_qt = f"{ndx_q['bid']:,.2f}/{ndx_q['ask']:,.2f} (Sp:{ndx_q['spread']:.2f})" if ndx_q else "❌ N/A"

    send_tg_message(
        "⚡ <b>SNIPER + SNOWBALL BOT ACTIVE (XAUUSD + BTCUSD + NDX100)</b>\n"
        f"• <b>Match-Trader:</b> {esc(acct_check['status'])}\n"
        f"• <b>Live Quotes:</b>\n"
        f"  ├ XAU (<code>{esc(xau_sp['symbol'])}</code>): <code>{esc(xau_qt)}</code>\n"
        f"  ├ BTC (<code>{esc(btc_sp['symbol'])}</code>): <code>{esc(btc_qt)}</code>\n"
        f"  └ NDX (<code>{esc(ndx_sp['symbol'])}</code>): <code>{esc(ndx_qt)}</code>\n"
        f"• <b>Sniper Entry:</b> 1H+15M EMA Stack · ADX &gt;= {MIN_ADX_15M:.0f} · 2-Step Proof · Wall Shield · Spread Guard\n"
        f"• <b>Snowball Engine:</b> Max {MAX_PYRAMID_LAYERS} Pyramid Layers · 35% House-Money · 6R–8R Runner · 23:35 UTC Shield\n"
        f"• <b>5% Scaling ({scale:.2f}x):</b> Limit <code>-${daily_limit:,.0f}</code> | Lock <code>-${daily_lock:,.0f}</code> | A++ <code>${avail_r:,.0f}</code>\n"
        f"• <b>Synced Open:</b> {len(open_trades)} | <b>Daily PnL ({daily_pnl_source}):</b> <code>${daily_pnl:+,.2f}</code>\n"
        "• <b>Commands:</b> <code>/status</code>, <code>/why</code>, <code>/backtest</code>, <code>/gold</code>, <code>/btc</code>, <code>/ndx</code>"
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
