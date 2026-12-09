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
# 1. CONFIGURATION (2-PHASE FUNDED CHALLENGE SAFE + HIGH-ACCURACY)
# =====================================================================
BOT_TOKEN          = os.getenv("BOT_TOKEN") or "YOUR_TELEGRAM_BOT_TOKEN"
CHAT_ID            = os.getenv("CHAT_ID") or "5610520408"
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY") or ""  # Optional free key

# Match-Trader (FundingPips) Official REST API
AUTO_TRADE_ENABLED    = os.getenv("AUTO_TRADE_ENABLED", "true").lower() == "true"
MATCH_TRADER_BASE_URL = (os.getenv("MATCH_TRADER_BASE_URL") or "https://trader-api.match-trader.com").rstrip("/")
MATCH_TRADER_TOKEN    = os.getenv("MATCH_TRADER_TOKEN") or "YOUR_MATCH_TRADER_TOKEN"

# 2-Phase Prop Firm Drawdown & Risk Rules (Base at $100k; scales via STARTING_CAPITAL_USD)
STARTING_CAPITAL_USD    = float(os.getenv("STARTING_CAPITAL_USD") or 100000.0)
DAILY_LOSS_PCT_OF_START = 0.05     # Daily loss limit = 5% of start-of-day equity/balance
OVERALL_LOSS_PCT        = 0.10     # Max overall drawdown = 10% of starting capital

_CAP_SCALE              = STARTING_CAPITAL_USD / 100000.0
BASE_RISK_USD           = round(750.0 * _CAP_SCALE, 2)    # 0.75% base risk (survives 4-loss streak safely)
DEFENSE_RISK_USD        = round(450.0 * _CAP_SCALE, 2)    # 0.45% risk after a daily loss or drawdown
BOOST_RISK_TIER1_USD    = round(1000.0 * _CAP_SCALE, 2)   # 1.00% when Total PnL >= +2.5% and clean day
BOOST_RISK_TIER2_USD    = round(1200.0 * _CAP_SCALE, 2)   # 1.20% when Total PnL >= +5.5% and clean day
HARD_MAX_RISK_USD       = round(1250.0 * _CAP_SCALE, 2)   # 1.25% hard cap per setup
MAX_CONCURRENT_RISK_USD = round(1350.0 * _CAP_SCALE, 2)   # Combined open un-locked risk cap across pairs
DAILY_STOP_LOSS_USD     = round(STARTING_CAPITAL_USD * DAILY_LOSS_PCT_OF_START, 2)
DAILY_HARD_LOCK_USD     = round(DAILY_STOP_LOSS_USD * 0.60, 2)   # Lock at 60% of 5% limit (-$3,000 on $100k)
OVERALL_MAX_LOSS_USD    = round(STARTING_CAPITAL_USD * OVERALL_LOSS_PCT, 2)
OVERALL_HARD_LOCK       = round(OVERALL_MAX_LOSS_USD * 0.78, 2)  # Lock at -$7,800 on $100k
MAX_LOSSES_PER_DAY      = 2        # Daily circuit breaker: stop after 2 losses in a UTC day
MAX_TRADES_PER_DAY      = 4        # Prevent choppy-day overtrading
MAX_SPLIT_TICKETS       = 3        # Initial fill + up to 2 top-up tickets if per-ticket cap hit
FREE_MARGIN_BUF_PCT     = 0.18     # Keep at least 18% of equity free after top-ups

# Asymmetric Reward & Non-Choking 3-Stage Runner Trailing
MIN_RR_RATIO         = 1.80
TARGET_RR_RATIO      = 2.30        # Higher hit-rate target for 2-phase funded challenges
MAX_RR_CAP           = 3.50
TRAIL_BE_TRIGGER_R   = 1.35        # Wait for +1.35R before moving to BE (avoids +1R retest chokes)
TRAIL_BE_LOCK_R      = 0.12        # Covers commission/spread + tiny lock
TRAIL_MID_TRIGGER_R  = 1.85
TRAIL_MID_LOCK_R     = 0.95
TRAIL_RUN_TRIGGER_R  = 2.25
TRAIL_RUN_FLOOR_R    = 1.50

JOURNAL_CSV_PATH     = "master_trading_journal.csv"
STATE_JSON_PATH      = "bot_runtime_state.json"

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
        "decimals": 2,
        "contract_size": 100.0,      # HARD-LOCKED: 1.00 XAUUSD lot = $100 per $1.00 move
        "spread_cost": 0.35,
        "slip_cushion": 0.45,
        "comm_per_lot": 3.00,
        "min_sl_dist": 4.50,
        "max_sl_dist": 18.00,        # Room for NY volatility (dollar risk stays fixed via lot sizing)
        "min_sl_atr_mult": 1.50,
        "sl_atr_buf": 0.45,
        "min_tp_dist": 9.00,
        "max_reachable_tp": 48.00,
        "min_lot": 0.01,
        "max_lot": 3.80,
        "is_crypto": False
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
        "decimals": 2,
        "contract_size": 1.0,        # HARD-LOCKED: 1.00 BTCUSD lot = $1 per $1.00 move
        "spread_cost": 25.00,
        "slip_cushion": 35.00,
        "comm_per_lot": 3.00,
        "min_sl_dist": 400.00,
        "max_sl_dist": 1800.00,      # Realistic structural room for BTC volatility
        "min_sl_atr_mult": 2.00,
        "sl_atr_buf": 0.50,
        "min_tp_dist": 800.00,
        "max_reachable_tp": 4500.00,
        "min_lot": 0.01,
        "max_lot": 3.00,
        "is_crypto": True
    }
}

# Caches & Runtime State
ohlc_cache           = {}
h1_cache             = {}
smt_cache            = {}
mt_symbol_cache      = {"ts": 0.0, "items": []}
mt_route_cache       = {"quote_idx": None, "candle_idx": None, "closed_idx": None, "closed_fail_ts": 0.0}
macro_cache          = {"ts": 0.0, "data": {"tnx_chg": 0.0, "dxy_chg": 0.0, "jpy_chg": 0.0, "efp_basis": 0.0, "score": 0, "label": "⚪ Syncing"}}
btc_micro_cache      = {"ts": 0.0, "data": {"cb_premium_usd": 0.0, "funding_pct": 0.0, "oi_change_pct": 0.0, "oi_matrix": "⚪ Syncing", "score": 0}}
news_cache           = {"ts": 0.0, "events": []}
last_signal_candle   = {k: None for k in ASSETS}
last_skip_reason     = {k: "Initializing scanner..." for k in ASSETS}
pair_cooldown_until  = {k: datetime.min.replace(tzinfo=timezone.utc) for k in ASSETS}
last_update_id       = 0

broker_equity        = STARTING_CAPITAL_USD
broker_balance       = STARTING_CAPITAL_USD
broker_free_margin   = STARTING_CAPITAL_USD
day_start_equity     = STARTING_CAPITAL_USD
daily_pnl_source     = "EST"
trades_today         = 0
losses_today         = 0
daily_pnl            = 0.0
total_pnl            = 0.0
open_trades          = []
closed_trades        = []

current_day_utc      = datetime.now(timezone.utc).date()

def get_dynamic_daily_limits():
    """
    Calculates today's 5% dynamic daily loss limit from start-of-day equity/balance,
    and scales the daily hard lock, max risk per trade, and lot cap proportionally.
    """
    base_eq      = max(STARTING_CAPITAL_USD * 0.90, float(day_start_equity or STARTING_CAPITAL_USD))
    daily_limit  = round(base_eq * DAILY_LOSS_PCT_OF_START, 2)
    scale_factor = daily_limit / max(DAILY_STOP_LOSS_USD, 1.0)
    daily_lock   = round(DAILY_HARD_LOCK_USD * scale_factor, 2)
    hard_cap_tr  = round(HARD_MAX_RISK_USD * scale_factor, 2)
    return daily_limit, daily_lock, hard_cap_tr, scale_factor

# =====================================================================
# 2. MATCH-TRADER OFFICIAL REST API BRIDGE (STRUCTURAL SL + AUTO SPLIT)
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
    """Returns a list if recognized, or None if payload structure didn't match."""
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

def mt_resolve_symbol_spec(pair_key):
    info = ASSETS[pair_key]
    _, _, _, scale = get_dynamic_daily_limits()
    dyn_max_lot = round(info["max_lot"] * max(1.0, scale), 2)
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
        "contract_size": info["contract_size"],  # ALWAYS LOCKED (100.0 Gold, 1.0 BTC)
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

def mt_fetch_candles(broker_symbol, interval="M5", days_back=6, min_bars=180):
    if not _is_mt_token_ready():
        return None
    now_u  = utc_now()
    t_to   = now_u.strftime("%Y-%m-%dT%H:%M:%SZ")
    t_from = (now_u - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tf_map = {"M5": "5m", "M1": "1m", "H1": "1h"}
    tf_alt = tf_map.get(interval, interval.lower())

    routes = [
        (f"{MATCH_TRADER_BASE_URL}/v1/candles", {"symbol": broker_symbol, "interval": interval, "from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/candles", {"symbol": broker_symbol, "timeframe": interval, "from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/candles/{broker_symbol}", {"interval": interval, "from": t_from, "to": t_to}),
        (f"{MATCH_TRADER_BASE_URL}/v1/candles", {"symbol": broker_symbol, "interval": tf_alt, "limit": 800}),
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

def mt_get_closed_positions_today(force=False):
    """
    Robust Match-Trader closed-positions reader using UTC day boundary.
    Strictly skips items without a valid today closeTime so historical trades never pollute daily PnL.
    """
    if not _is_mt_token_ready():
        return None
    if (not force) and mt_route_cache["closed_idx"] is None and (time.time() - mt_route_cache["closed_fail_ts"]) < 120:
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
            today_pnl   = 0.0
            today_items = {}
            setup_groups = {}

            for p in items:
                if not isinstance(p, dict):
                    continue
                ct = p.get("closeTime") or p.get("closedAt") or p.get("closeDate") or p.get("time") or p.get("updatedAt") or p.get("timestamp")
                if ct is None:
                    continue
                try:
                    if isinstance(ct, (int, float)):
                        cdt = pd.to_datetime(ct, unit="ms" if ct > 1e11 else "s", utc=True)
                    else:
                        cdt = pd.to_datetime(str(ct), utc=True)
                    if cdt < day_start:
                        continue
                except Exception:
                    continue

                net_p = p.get("netProfit")
                if net_p is not None:
                    net = float(net_p)
                else:
                    prof = float(p.get("profit") or p.get("realizedProfit") or p.get("pnl") or 0.0)
                    comm = float(p.get("commission") or 0.0)
                    swap = float(p.get("swap") or 0.0)
                    net  = prof + comm + swap

                today_pnl += net
                pid = str(p.get("id") or p.get("positionId") or "")
                if pid:
                    today_items[pid] = {"net_pnl": round(net, 2), "close_price": p.get("closePrice")}

                # Group split tickets belonging to the same setup (same symbol, side, and open/close minute)
                sym_n  = _norm_sym(p.get("symbol") or "")
                side_n = str(p.get("side") or p.get("type") or "").upper()
                ot     = p.get("openTime") or p.get("createdAt")
                grp_ts = cdt
                if ot is not None:
                    try:
                        grp_ts = pd.to_datetime(ot, unit="ms" if isinstance(ot, (int, float)) and ot > 1e11 else ("s" if isinstance(ot, (int, float)) else None), utc=True)
                    except Exception:
                        grp_ts = cdt
                grp_key = (sym_n, side_n, grp_ts.strftime("%Y-%m-%d %H:%M"))
                setup_groups[grp_key] = setup_groups.get(grp_key, 0.0) + net

            today_cnt    = len(setup_groups)
            today_losses = sum(1 for g_net in setup_groups.values() if g_net < -50.0)
            return {"realized_pnl": round(today_pnl, 2), "count": today_cnt, "losses": today_losses, "items": today_items}
        except Exception:
            continue

    mt_route_cache["closed_fail_ts"] = time.time()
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

def _submit_single_mt_order(
    broker_symbol, direction, try_vol, final_sl, final_tp, p_dec, c_size,
    comm_per_lot, min_sl_dist, hard_cap_usd, post_fill_cap, broker_entry, comment, existing_ids=None
):
    """
    Submits one market order, verifies actual fill against pre-existing IDs,
    and avoids compressing SL below safe structural minimum on minor slippage.
    """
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
            known_ids = existing_ids or set()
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
                same_sym = [
                    p for p in live_positions
                    if isinstance(p, dict)
                    and _norm_sym(p.get("symbol") or "") == tn
                    and str(p.get("id") or p.get("positionId") or "") not in known_ids
                ]
                if same_sym:
                    matched_p = same_sym[-1]
            if matched_p:
                pos_id = str(pos_id or matched_p.get("id") or matched_p.get("positionId") or "")
                op_v   = matched_p.get("openPrice") or matched_p.get("entryPrice")
                if op_v is not None and float(op_v) > 0:
                    real_fill = round(float(op_v), p_dec)
                vv = matched_p.get("volume")
                if vv is not None and float(vv) > 0:
                    exec_vol = float(vv)

        actual_sl_dist   = abs(real_fill - final_sl)
        actual_fill_risk = round((actual_sl_dist * exec_vol * c_size) + (exec_vol * comm_per_lot), 2)
        sl_cap_note      = ""

        # Never squeeze SL below 85% of min_sl_dist (prevents instant spread stop-outs)
        if actual_fill_risk > post_fill_cap and pos_id:
            safe_dist = (hard_cap_usd - (exec_vol * comm_per_lot)) / max(exec_vol * c_size, 1e-9)
            if safe_dist >= (min_sl_dist * 0.85):
                capped_sl = round(real_fill - safe_dist, p_dec) if direction.upper() == "BUY" else round(real_fill + safe_dist, p_dec)
                mod_res   = mt_modify_sl(pos_id, capped_sl, p_dec)
                if mod_res["ok"]:
                    final_sl         = capped_sl
                    actual_sl_dist   = abs(real_fill - final_sl)
                    actual_fill_risk = round((actual_sl_dist * exec_vol * c_size) + (exec_vol * comm_per_lot), 2)
                    sl_cap_note      = " [SL Auto-Capped]"
            elif actual_fill_risk > max(hard_cap_usd * 1.18, hard_cap_usd + 150.0):
                closed_ok = mt_emergency_close_position(pos_id)
                if closed_ok:
                    return {"ok": False, "code": 499, "err": f"Emergency Closed: Slip Risk ${actual_fill_risk:,.0f}"}
                sl_cap_note = f" ⚠️ HIGH SLIP ${actual_fill_risk:,.0f}"

        return {
            "ok": True,
            "code": r.status_code,
            "position_id": pos_id or None,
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

def mt_open_market_order(
    pair_key, direction, signal_entry, sl_dist, tp_dist, risk_budget_usd,
    dec=2, comment="MasterBot", structural_sl=None, structural_tp=None
):
    """
    STRUCTURAL SL/TP EXECUTION + MARGIN-AWARE AUTO SPLIT:
    Keeps structural SL behind OB/swing intact (instead of pulling SL into structure on spread/slip).
    Computes exact floor lot against true_sl_dist so risk stays strictly capped.
    """
    info = ASSETS[pair_key]
    empty_res = {"ok": False, "status": "", "tickets": [], "total_lot": 0.0, "total_risk": 0.0, "broker_entry": None, "sl": None, "tp": None, "exec_note": ""}
    if not AUTO_TRADE_ENABLED:
        return {**empty_res, "status": "⏸️ Auto-Trade OFF (Signal Only)"}
    if not _is_mt_token_ready():
        return {**empty_res, "status": "⚠️ MATCH_TRADER_TOKEN Missing (Signal Only)"}

    _, _, dyn_hard_cap, scale = get_dynamic_daily_limits()
    spec          = mt_resolve_symbol_spec(pair_key)
    broker_symbol = spec["symbol"]
    vmin          = spec["min_lot"]
    vmax          = min(spec["max_lot"], round(info["max_lot"] * max(1.0, scale), 2))
    vstep         = spec["step"]
    p_dec         = spec["digits"]
    c_size        = float(info["contract_size"])
    comm_per_lot  = float(info["comm_per_lot"])
    slip_cushion  = float(info["slip_cushion"])

    live_q = mt_get_live_quote(broker_symbol, fallback_spread=info["spread_cost"])
    if not live_q:
        return {**empty_res, "status": "❌ Blocked: Match-Trader Live Quote Unavailable"}

    broker_entry = round(live_q["ask"] if direction.upper() == "BUY" else live_q["bid"], p_dec)
    live_spread  = max(float(live_q.get("spread", 0.0)), info["spread_cost"])

    adverse_move = (broker_entry - signal_entry) if direction.upper() == "BUY" else (signal_entry - broker_entry)
    if adverse_move > (sl_dist * 0.25):
        return {**empty_res, "broker_entry": broker_entry, "status": f"❌ Blocked: Price Slipped {adverse_move:.2f} pts Against Entry"}

    # Preserve structural SL & TP prices so SL remains safely behind structure
    if structural_sl is not None and structural_tp is not None:
        final_sl = round(float(structural_sl), p_dec)
        final_tp = round(float(structural_tp), p_dec)
    elif direction.upper() == "BUY":
        final_sl = round(signal_entry - sl_dist, p_dec)
        final_tp = round(signal_entry + tp_dist, p_dec)
    else:
        final_sl = round(signal_entry + sl_dist, p_dec)
        final_tp = round(signal_entry - tp_dist, p_dec)

    if direction.upper() == "BUY" and (final_sl >= broker_entry or final_tp <= broker_entry):
        return {**empty_res, "broker_entry": broker_entry, "status": "❌ Blocked: Price Crossed Planned SL/TP Before Fill"}
    if direction.upper() == "SELL" and (final_sl <= broker_entry or final_tp >= broker_entry):
        return {**empty_res, "broker_entry": broker_entry, "status": "❌ Blocked: Price Crossed Planned SL/TP Before Fill"}

    true_sl_dist = abs(broker_entry - final_sl)
    true_tp_dist = abs(final_tp - broker_entry)
    if (true_tp_dist / max(true_sl_dist, 1e-9)) < (MIN_RR_RATIO - 0.15):
        return {**empty_res, "broker_entry": broker_entry, "status": "❌ Blocked: Live Spread Reduced R:R Below Minimum"}

    hard_cap_usd = min(float(risk_budget_usd), dyn_hard_cap)
    loss_per_lot = ((true_sl_dist + live_spread + slip_cushion) * c_size) + comm_per_lot
    start_vol    = mt_floor_volume(hard_cap_usd / max(loss_per_lot, 1e-9), vmin, vmax, vstep)

    if start_vol is None:
        return {**empty_res, "broker_entry": broker_entry, "sl": final_sl, "tp": final_tp, "status": f"❌ Blocked: Min lot {vmin} risks > ${hard_cap_usd:,.0f}"}

    while start_vol > vmin and ((start_vol * ((true_sl_dist + live_spread) * c_size + comm_per_lot)) > hard_cap_usd):
        next_v = mt_floor_volume(start_vol - vstep, vmin, vmax, vstep)
        if next_v is None or next_v >= start_vol:
            break
        start_vol = next_v

    acct_pre   = mt_check_account()
    fm_before  = acct_pre.get("free_margin")
    eq_pre     = acct_pre.get("equity") or broker_equity
    pre_live   = mt_get_open_positions() or []
    known_ids  = {str(p.get("id") or p.get("positionId") or "") for p in pre_live if isinstance(p, dict)}

    multipliers      = [1.0, 0.80, 0.64, 0.50, 0.40, 0.30, 0.22, 0.15, 0.08, 0.0]
    tried_vols       = []
    first_reject_msg = ""
    last_err         = ""
    last_code        = 0
    fatal_kw         = ["market closed", "trading disabled", "not authorized", "forbidden", "symbol not found", "unknown symbol", "account disabled"]

    ticket_1      = None
    step_idx_hit  = 0
    post_fill_cap = round(hard_cap_usd * 1.05, 2)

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
            p_dec, c_size, comm_per_lot, info["min_sl_dist"], hard_cap_usd, post_fill_cap,
            broker_entry, comment, existing_ids=known_ids
        )
        if res["ok"]:
            ticket_1     = res
            step_idx_hit = idx
            if res.get("position_id"):
                known_ids.add(str(res["position_id"]))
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
                    min_free_reserve = max(eq_now * FREE_MARGIN_BUF_PCT, eq_now * 0.12)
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
                if adv_mv > (true_sl_dist * 0.20):
                    exec_notes.append("Split skipped: price moved")
                    break

                top_ok = None
                for tv_m in (1.0, 0.65):
                    tv = mt_floor_volume(topup_vol * tv_m, vmin, vmax, vstep)
                    if tv is None:
                        continue
                    r_top = _submit_single_mt_order(
                        broker_symbol, direction, tv, ticket_1["sl"], ticket_1["tp"],
                        p_dec, c_size, comm_per_lot, info["min_sl_dist"],
                        rem_risk_budget, rem_risk_budget * 1.05, cur_ent, f"{comment} #{split_n}",
                        existing_ids=known_ids
                    )
                    if r_top["ok"]:
                        top_ok = r_top
                        if r_top.get("position_id"):
                            known_ids.add(str(r_top["position_id"]))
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
# 3. REAL BROKER STATE SYNC (PERSISTENT + ACCURATE CLOSE LOGGING)
# =====================================================================
def save_local_state():
    try:
        payload = {
            "day_utc": str(current_day_utc),
            "day_start_equity": day_start_equity,
            "trades_today": trades_today,
            "losses_today": losses_today,
            "open_trades": open_trades,
            "cooldowns": {k: v.isoformat() for k, v in pair_cooldown_until.items()}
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
        cds = st.get("cooldowns")
        if isinstance(cds, dict):
            for k, iso_v in cds.items():
                if k in pair_cooldown_until:
                    pair_cooldown_until[k] = datetime.fromisoformat(iso_v).astimezone(timezone.utc)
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
    global total_pnl, daily_pnl, daily_pnl_source, trades_today, losses_today, open_trades

    if not _is_mt_token_ready():
        return

    prev_balance = broker_balance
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
    hist_today   = mt_get_closed_positions_today(force=startup)

    if hist_today is not None:
        daily_pnl        = round(hist_today["realized_pnl"] + floating_pnl, 2)
        daily_pnl_source = "MT_HIST"
        trades_today     = max(trades_today, hist_today["count"])
        losses_today     = max(losses_today, hist_today["losses"])
        calc_start       = round(broker_balance - hist_today["realized_pnl"], 2)
        if calc_start > 0:
            day_start_equity = calc_start
    elif acct.get("daily_native") is not None:
        daily_pnl        = round(float(acct["daily_native"]) + floating_pnl, 2)
        daily_pnl_source = "MT_SUMMARY"
    else:
        # Pure start-of-day equity delta (never pull prior days' total_pnl into today)
        daily_pnl        = round(broker_equity - day_start_equity, 2)
        daily_pnl_source = "SESSION_EST"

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

    closed_map = (hist_today or {}).get("items", {})
    bal_delta  = round(broker_balance - prev_balance, 2)
    closed_trs = [tr for tr in list(open_trades) if str(tr.get("mt_position_id") or "") and str(tr.get("mt_position_id") or "") not in live_by_id]
    unmatched_lot_sum = sum(float(t.get("lot") or 0.0) for t in closed_trs if str(t.get("mt_position_id") or "") not in closed_map)
    closed_any = False
    lost_groups_this_sync = set()

    for tr in closed_trs:
        pid = str(tr.get("mt_position_id") or "")
        open_trades.remove(tr)
        closed_any = True

        # Determine realized PnL & R outcome cleanly (split pro-rata if multiple tickets closed together without MT_HIST)
        if pid in closed_map:
            real_net = float(closed_map[pid]["net_pnl"])
        elif abs(bal_delta) > 1.0 and unmatched_lot_sum > 0:
            real_net = round(bal_delta * (float(tr.get("lot") or 0.0) / unmatched_lot_sum), 2)
        else:
            real_net = 0.0

        init_risk_usd = max(float(tr.get("orig_risk_usd") or tr.get("risk_usd") or BASE_RISK_USD), 1.0)
        r_mult        = round(real_net / init_risk_usd, 2)
        if real_net < -50.0:
            res_lbl = "LOSS"
            grp_id  = (tr["pair_key"], tr["direction"], str(tr.get("opened_at_utc") or "")[:16])
            if hist_today is None and grp_id not in lost_groups_this_sync:
                losses_today += 1
                lost_groups_this_sync.add(grp_id)
            pair_cooldown_until[tr["pair_key"]] = utc_now() + timedelta(minutes=12)
        elif real_net > 50.0:
            res_lbl = "WIN"
            pair_cooldown_until[tr["pair_key"]] = utc_now() + timedelta(minutes=5)
        else:
            res_lbl = "BE"
            pair_cooldown_until[tr["pair_key"]] = utc_now() + timedelta(minutes=6)

        log_trade_csv(tr, res_lbl, real_net, r_mult)
        send_tg_message(
            f"📌 <b>POSITION CLOSED ({res_lbl}) — {esc(tr['mt5_name'])} ({tr['lot']:.2f}L)</b>\n"
            f"💵 <b>Est. Result:</b> <code>${real_net:+,.2f}</code> (<code>{r_mult:+.2f}R</code>)\n"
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

        be_already = (dir_s == "BUY" and sl_px >= entry) or (dir_s == "SELL" and sl_px > 0 and sl_px <= entry)
        tp_dist    = abs(tp_px - entry) if tp_px > 0 else round(info["min_sl_dist"] * TARGET_RR_RATIO, dec)
        if be_already:
            # Recover initial risk distance from TP distance instead of trailed BE stop!
            init_sl_dist = round(min(max(tp_dist / TARGET_RR_RATIO, info["min_sl_dist"]), info["max_sl_dist"]), dec)
            sl_dist      = abs(entry - sl_px)
        else:
            sl_dist      = abs(entry - sl_px) if sl_px > 0 else info["min_sl_dist"]
            init_sl_dist = max(sl_dist, info["min_sl_dist"])

        c_size  = float(info["contract_size"])
        orig_ru = round((init_sl_dist * vol * c_size) + (vol * info["comm_per_lot"]), 2)
        ot_raw  = p.get("openTime") or p.get("createdAt") or p.get("time")
        try:
            opened_iso = pd.to_datetime(ot_raw, unit="ms" if isinstance(ot_raw, (int, float)) and ot_raw > 1e11 else ("s" if isinstance(ot_raw, (int, float)) else None), utc=True).isoformat() if ot_raw else utc_now().isoformat()
        except Exception:
            opened_iso = utc_now().isoformat()

        open_trades.append({
            "pair_key": pk,
            "mt5_name": info["mt5_name"],
            "broker_symbol": str(p.get("symbol") or info["broker_symbol"]),
            "mt_position_id": pid,
            "direction": dir_s,
            "setup_source": "SYNCED",
            "entry": entry,
            "sl": sl_px,
            "initial_sl_dist": init_sl_dist,
            "sl_dist": sl_dist,
            "tp2": tp_px if tp_px > 0 else (entry + tp_dist if dir_s == "BUY" else entry - tp_dist),
            "tp_dist": tp_dist,
            "tp_reason": "Broker-Synced Target",
            "actual_rr": round(tp_dist / max(init_sl_dist, 1e-6), 2),
            "lot": vol,
            "orig_risk_usd": orig_ru,
            "risk_usd": 0.0 if be_already else orig_ru,
            "reward_usd": round(tp_dist * vol * c_size, 2),
            "trail_stage": 1 if be_already else 0,
            "be_locked": be_already,
            "best_px": entry,
            "opened_at_utc": opened_iso
        })
        closed_any = True
        print(f"Synced Live Broker Position: {pk} {dir_s} {vol}L @ {entry} (ID: {pid})", flush=True)

    if closed_any or startup:
        save_local_state()

# =====================================================================
# 4. TIMEZONE, LONDON + NY SESSIONS & NEWS FILTER
# =====================================================================
def utc_now():
    return datetime.now(timezone.utc)

def ist_now():
    return utc_now() + timedelta(hours=5, minutes=30)

def _us_eastern_offset(dt_utc):
    """Exact fallback US Eastern UTC offset (-4h EDT / -5h EST) if tzdata is missing."""
    yr = dt_utc.year
    # 2nd Sunday of March (07:00 UTC) to 1st Sunday of November (06:00 UTC)
    mar1 = datetime(yr, 3, 1, 7, 0, tzinfo=timezone.utc)
    dst_start = mar1 + timedelta(days=((6 - mar1.weekday()) % 7) + 7)
    nov1 = datetime(yr, 11, 1, 6, 0, tzinfo=timezone.utc)
    dst_end = nov1 + timedelta(days=((6 - nov1.weekday()) % 7))
    return timedelta(hours=-4) if dst_start <= dt_utc < dst_end else timedelta(hours=-5)

def to_ny(dt_utc):
    try:
        return dt_utc.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return dt_utc.astimezone(timezone(_us_eastern_offset(dt_utc)))

def is_gold_market_open():
    # Gold spot/CFD follows NY session: closes Friday 17:00 NY, opens Sunday 18:00 NY
    ny = to_ny(utc_now())
    wd = ny.weekday()  # Mon=0 .. Sun=6
    hr = ny.hour + ny.minute / 60.0
    if wd == 4 and hr >= 17.0:
        return False
    if wd == 5:
        return False
    if wd == 6 and hr < 18.0:
        return False
    if 17.0 <= hr < 18.0:  # Daily rollover hour
        return False
    return True

def get_ict_killzone_and_macro(is_crypto=False, at_utc=None):
    now_utc = at_utc or utc_now()
    ny_dt   = to_ny(now_utc)
    ny_hr   = ny_dt.hour + ny_dt.minute / 60.0
    ny_min  = ny_dt.minute

    if (not is_crypto) and (at_utc is None) and (not is_gold_market_open()):
        return {"active": False, "killzone": "Market Closed / Rollover", "silver_bullet": "Inactive", "macro": "Standby", "inst_window": "Closed"}

    if 2.0 <= ny_hr < 6.0:
        kz, kz_active = "🔥 London Session (02:00–06:00 NY)", True
    elif 7.5 <= ny_hr < 12.0:
        kz, kz_active = "🔥 NY AM Session (07:30–12:00 NY)", True
    elif 13.5 <= ny_hr < 16.0:
        kz, kz_active = "🟢 NY PM Session (13:30–16:00 NY)", True
    elif 12.0 <= ny_hr < 13.5:
        kz, kz_active = "⏸️ NY Lunch (No Trade)", False
    elif 20.0 <= ny_hr or ny_hr < 2.0:
        kz, kz_active = "🚫 Asian Session (Disabled)", False
    else:
        kz, kz_active = "⏸️ Off-Session (Waiting London/NY)", False

    if 3.0 <= ny_hr < 4.0:
        sb = "🎯 London Silver Bullet"
    elif 10.0 <= ny_hr < 11.0:
        sb = "🎯 NY AM Silver Bullet"
    elif 14.0 <= ny_hr < 15.0:
        sb = "🎯 NY PM Silver Bullet"
    else:
        sb = "Inactive"

    in_macro  = (ny_min >= 50 or ny_min <= 10) and (2.0 <= ny_hr <= 5.5 or 8.0 <= ny_hr <= 11.5 or 13.5 <= ny_hr <= 15.5)
    macro_txt = "⚡ ACTIVE ICT MACRO" if in_macro else "Standby"
    inst_w    = "London/NY Liquidity" if not is_crypto else "US Spot / Crypto Flow"

    return {"active": kz_active, "killzone": kz, "silver_bullet": sb, "macro": macro_txt, "inst_window": inst_w}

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
        "Direction": tr["direction"],
        "SL_Reason": tr.get("sl_reason", "Protected Structure"),
        "Target_Reason": tr.get("tp_reason", "Runner Target"),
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
# 6. CLEAN ZERO-BASIS-SHIFT OHLC ENGINE (M5 + TRUE 1H MACRO HISTORY)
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

def fetch_twelvedata_tf(symbol="XAU/USD", interval="5min", limit=600, min_bars=40):
    if not TWELVEDATA_API_KEY:
        return None
    try:
        r = HTTP_SESSION.get(
            "https://api.twelvedata.com/time_series",
            params={"symbol": symbol, "interval": interval, "outputsize": limit, "timezone": "UTC", "apikey": TWELVEDATA_API_KEY},
            timeout=4.5
        ).json()
        vals = r.get("values")
        if isinstance(vals, list) and len(vals) >= min_bars:
            df = pd.DataFrame(vals)
            df["Date"] = pd.to_datetime(df["datetime"], utc=True)
            df.set_index("Date", inplace=True)
            df.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close"}, inplace=True)
            df["Volume"] = 0.0
            return sanitize_df(df, min_bars=min_bars)
    except Exception:
        pass
    return None

def fetch_crypto_ohlc(cb_product="BTC-USD", binance_sym="BTCUSDT", gran=300, bin_iv="5m", limit=600, min_bars=40):
    try:
        r = HTTP_SESSION.get(f"https://api.exchange.coinbase.com/products/{cb_product}/candles", params={"granularity": gran}, timeout=3.5)
        if r.status_code == 200 and isinstance(r.json(), list):
            df = pd.DataFrame(r.json(), columns=["t", "Low", "High", "Open", "Close", "Volume"])
            df["Date"] = pd.to_datetime(df["t"], unit="s", utc=True)
            df.set_index("Date", inplace=True)
            res = sanitize_df(df.iloc[-limit:], min_bars=min_bars)
            if res is not None:
                return res
    except Exception:
        pass

    for base in ["https://data-api.binance.vision/api/v3/klines", "https://api.binance.com/api/v3/klines"]:
        try:
            r = HTTP_SESSION.get(base, params={"symbol": binance_sym, "interval": bin_iv, "limit": limit}, timeout=3.5).json()
            if isinstance(r, list) and len(r) >= min_bars:
                df = pd.DataFrame(r, columns=["t", "Open", "High", "Low", "Close", "Volume", "ct", "qv", "tr", "tbb", "tbq", "ig"])
                df["Date"] = pd.to_datetime(df["t"], unit="ms", utc=True)
                df.set_index("Date", inplace=True)
                res = sanitize_df(df, min_bars=min_bars)
                if res is not None:
                    return res
        except Exception:
            continue
    return None

def _fetch_real_1h_history(pair_key, df_5m_fallback, basis=0.0):
    info   = ASSETS[pair_key]
    cached = h1_cache.get(pair_key)
    if cached and (time.time() - cached["ts"]) < 600:
        return cached["df_1h"].copy()

    spec  = mt_resolve_symbol_spec(pair_key)
    df_1h = mt_fetch_candles(spec["symbol"], interval="H1", days_back=14, min_bars=80)
    if df_1h is None:
        if info["is_crypto"]:
            df_1h = fetch_crypto_ohlc("BTC-USD", "BTCUSDT", gran=3600, bin_iv="1h", limit=240, min_bars=80)
        else:
            df_1h = fetch_twelvedata_tf("XAU/USD", "1h", limit=240, min_bars=80)
            if df_1h is None:
                try:
                    raw = yf.Ticker(info["yf_symbol"]).history(period="1mo", interval="1h", auto_adjust=False)
                    df_1h = sanitize_df(raw, min_bars=80)
                except Exception:
                    df_1h = None
        if df_1h is not None and abs(basis) > 0:
            for c in ["Open", "High", "Low", "Close"]:
                df_1h[c] = df_1h[c] + basis

    if df_1h is not None:
        h1_cache[pair_key] = {"ts": time.time(), "df_1h": df_1h.copy()}
        return df_1h

    return df_5m_fallback.resample("1h").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna()

def get_synced_ohlc(pair_key):
    info      = ASSETS[pair_key]
    now       = utc_now()
    bucket_5m = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
    prev_5m   = pd.Timestamp(bucket_5m - timedelta(minutes=5))
    cached    = ohlc_cache.get(pair_key)

    spec      = mt_resolve_symbol_spec(pair_key)
    mt_future = EXECUTOR.submit(mt_get_live_quote, spec["symbol"], info["spread_cost"])

    df_5m    = None
    feed_src = cached["feed_src"] if cached else "UNKNOWN"
    basis    = cached.get("basis", 0.0) if cached else 0.0

    # Only use cached bucket if the previous 5M closed candle was actually confirmed inside it!
    cache_ttl = 290 if (cached and cached.get("has_prev_closed")) else 10
    if cached and cached["bucket_5m"] == bucket_5m and (time.time() - cached["ts"]) < cache_ttl:
        df_5m = cached["df_5m"].copy()
    else:
        df_mt = mt_fetch_candles(spec["symbol"], interval="M5", days_back=7, min_bars=180)
        if df_mt is not None:
            df_5m    = df_mt.tail(750).copy()
            feed_src = "MT_NATIVE"
            basis    = 0.0
        else:
            if info["is_crypto"]:
                df_5m    = fetch_crypto_ohlc("BTC-USD", "BTCUSDT", gran=300, bin_iv="5m", limit=750)
                feed_src = "CRYPTO_ANCHORED"
            else:
                df_5m    = fetch_twelvedata_tf("XAU/USD", "5min", limit=750)
                feed_src = "TWELVEDATA_ANCHORED"
                if df_5m is None:
                    try:
                        raw      = yf.Ticker(info["yf_symbol"]).history(period="7d", interval="5m", auto_adjust=False)
                        df_5m    = sanitize_df(raw)
                        feed_src = "YF_ANCHORED"
                    except Exception:
                        df_5m = None

            mt_q_init = mt_future.result()
            if df_5m is not None and mt_q_init and mt_q_init["mid"] > 0:
                last_bar_age_m = (now - df_5m.index[-1].to_pydatetime()).total_seconds() / 60.0
                if last_bar_age_m <= 12.0:
                    raw_cl = float(df_5m["Close"].iloc[-1])
                    cand_b = mt_q_init["mid"] - raw_cl
                    if abs(cand_b) < mt_q_init["mid"] * 0.04 and abs(cand_b) > 0:
                        basis = cand_b
                        for c in ["Open", "High", "Low", "Close"]:
                            df_5m[c] = df_5m[c] + basis

        if df_5m is not None:
            has_prev = bool(df_5m.index[-1] >= prev_5m)
            ohlc_cache[pair_key] = {
                "ts": time.time(), "bucket_5m": bucket_5m, "df_5m": df_5m.copy(),
                "feed_src": feed_src, "basis": basis, "has_prev_closed": has_prev
            }

    if df_5m is None:
        return None, None, None, None, "ERR", None

    # Check if underlying candle data is dangerously stale (> 25 min behind)
    last_candle_ts = df_5m.index[-1].to_pydatetime()
    data_stale_min = (now - last_candle_ts).total_seconds() / 60.0
    if data_stale_min > 25.0:
        return None, None, None, None, f"STALE ({data_stale_min:.0f}m)", None

    mt_quote = mt_future.result()
    spot     = mt_quote["mid"] if (mt_quote and mt_quote["mid"] > 0) else float(df_5m["Close"].iloc[-1])

    ts = pd.Timestamp(bucket_5m)
    if ts in df_5m.index:
        df_5m.loc[ts, "High"]  = max(float(df_5m.loc[ts, "High"]), spot)
        df_5m.loc[ts, "Low"]   = min(float(df_5m.loc[ts, "Low"]), spot)
        df_5m.loc[ts, "Close"] = spot
    elif ts > df_5m.index[-1]:
        prev_cl = float(df_5m["Close"].iloc[-1])
        row = pd.DataFrame(
            [{"Open": prev_cl, "High": max(prev_cl, spot), "Low": min(prev_cl, spot), "Close": spot, "Volume": 0.0}],
            index=pd.DatetimeIndex([ts])
        )
        df_5m = pd.concat([df_5m, row]).sort_index()

    if pair_key in ohlc_cache:
        ohlc_cache[pair_key]["df_5m"] = df_5m.copy()

    df_15m = df_5m.resample("15min").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna()
    df_1h  = _fetch_real_1h_history(pair_key, df_5m, basis=basis)
    return df_5m, df_15m, df_1h, spot, feed_src, mt_quote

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
# 7. BUG-FIXED SMC + ICT + STRUCTURAL SMT ENGINES
# =====================================================================
def compute_master_smc(df_5m, df_15m, df_1h, spot, dec=2):
    atr_15m = max(compute_atr(df_15m, 14), 1e-6)
    atr_5m  = max(compute_atr(df_5m, 14), 1e-6)

    sub_1h = df_1h.iloc[:-1] if len(df_1h) > 15 else df_1h
    sw1h_h, sw1h_l = detect_swings(sub_1h, left=2, right=2)

    dr_window = sub_1h.tail(48)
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

    # True Directional Intraday OTE (verify impulse direction via High/Low chronological order!)
    intra_win = df_15m.iloc[-25:-1] if len(df_15m) >= 26 else df_15m.iloc[:-1]
    i_hi = float(intra_win["High"].max())
    i_lo = float(intra_win["Low"].min())
    idx_hi = int(np.argmax(intra_win["High"].values))
    idx_lo = int(np.argmin(intra_win["Low"].values))
    i_rng = max(i_hi - i_lo, 1e-6)
    in_intra_bull_ote = bool(idx_lo < idx_hi and (i_hi - i_rng * 0.786) <= spot <= (i_hi - i_rng * 0.50))
    in_intra_bear_ote = bool(idx_hi < idx_lo and (i_lo + i_rng * 0.50) <= spot <= (i_lo + i_rng * 0.786))

    ema20_1h = float(sub_1h["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
    ema50_1h = float(sub_1h["Close"].ewm(span=50, adjust=False).mean().iloc[-1])
    c1h      = float(sub_1h["Close"].iloc[-1])

    # Structure takes priority over lagging EMAs when clear HH/HL or LH/LL exists
    if len(sw1h_h) >= 2 and len(sw1h_l) >= 2:
        hh = sw1h_h[-1]["price"] > sw1h_h[-2]["price"]
        hl = sw1h_l[-1]["price"] > sw1h_l[-2]["price"]
        lh = sw1h_h[-1]["price"] < sw1h_h[-2]["price"]
        ll = sw1h_l[-1]["price"] < sw1h_l[-2]["price"]
        if hh and hl:
            h1_bias = "BULLISH"
        elif lh and ll:
            h1_bias = "BEARISH"
        elif c1h > ema20_1h and ema20_1h > ema50_1h:
            h1_bias = "BULLISH"
        elif c1h < ema20_1h and ema20_1h < ema50_1h:
            h1_bias = "BEARISH"
        else:
            h1_bias = "RANGING"
    else:
        h1_bias = "BULLISH" if c1h >= ema20_1h else "BEARISH"

    in_bull_ote = ((bull_ote_lo <= spot <= bull_ote_hi) and h1_bias == "BULLISH") or in_intra_bull_ote
    in_bear_ote = ((bear_ote_lo <= spot <= bear_ote_hi) and h1_bias == "BEARISH") or in_intra_bear_ote
    ote_status  = "🎯 Inside Bullish OTE" if in_bull_ote else ("🎯 Inside Bearish OTE" if in_bear_ote else "Outside OTE")

    sub_5m = df_5m.iloc[-65:-1]
    sw5_h, sw5_l = detect_swings(sub_5m, left=2, right=2)
    c0_close = float(sub_5m["Close"].iloc[-1])

    ltf_event, ltf_bias = "⚪ Internal Consolidation", "NEUTRAL"
    ltf_broke_up, ltf_broke_down = False, False
    idm_sweep_bull, idm_sweep_bear, idm_sweep_txt = False, False, "None"

    if sw5_h and sw5_l and len(sub_5m) >= 5:
        prev_sw_h = [x["price"] for x in sw5_h if x["idx"] <= len(sub_5m) - 4]
        prev_sw_l = [x["price"] for x in sw5_l if x["idx"] <= len(sub_5m) - 4]
        last_sh = prev_sw_h[-1] if prev_sw_h else sw5_h[-1]["price"]
        last_sl = prev_sw_l[-1] if prev_sw_l else sw5_l[-1]["price"]

        # True fresh break: c0 is above last_sh AND at least one of the 2 preceding bars was <= last_sh
        c_prev2 = float(sub_5m["Close"].iloc[-3])
        c_prev3 = float(sub_5m["Close"].iloc[-4])
        ltf_broke_up   = bool((c0_close > last_sh) and (c_prev2 <= last_sh or c_prev3 <= last_sh))
        ltf_broke_down = bool((c0_close < last_sl) and (c_prev2 >= last_sl or c_prev3 >= last_sl))

        rec3_lo = float(sub_5m["Low"].iloc[-3:].min())
        rec3_hi = float(sub_5m["High"].iloc[-3:].max())
        if rec3_lo < last_sl and c0_close > last_sl:
            idm_sweep_bull = True
            idm_sweep_txt  = f"🟢 5M Bullish IDM Sweep ({fmt(last_sl, dec)})"
        if rec3_hi > last_sh and c0_close < last_sh:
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

    # 15M Order Blocks & Breakers (require displacement + max 2 prior touches + no self-tap)
    sub_15 = df_15m.iloc[-60:-1]
    bull_obs, bear_obs, bull_breakers, bear_breakers = [], [], [], []
    for i in range(2, len(sub_15) - 2):
        o, h, l, c = float(sub_15["Open"].iloc[i]), float(sub_15["High"].iloc[i]), float(sub_15["Low"].iloc[i]), float(sub_15["Close"].iloc[i])
        nxt_body    = float(sub_15["Close"].iloc[i + 1] - sub_15["Open"].iloc[i + 1])
        future_bars = sub_15.iloc[i + 2:]
        if future_bars.empty:
            continue

        if c < o and nxt_body > (atr_15m * 0.65):
            broken  = any(future_bars["Close"] < l)
            touches = int((future_bars["Low"] <= h).sum())
            if (not broken) and touches <= 3 and spot >= l:
                bull_obs.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i], "after_ts": sub_15.index[i + 1]})
            elif broken and spot < l:
                bear_breakers.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i], "after_ts": sub_15.index[i + 1]})

        if c > o and (-nxt_body) > (atr_15m * 0.65):
            broken  = any(future_bars["Close"] > h)
            touches = int((future_bars["High"] >= l).sum())
            if (not broken) and touches <= 3 and spot <= h:
                bear_obs.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i], "after_ts": sub_15.index[i + 1]})
            elif broken and spot > h:
                bull_breakers.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i], "after_ts": sub_15.index[i + 1]})

    # 5M Order Blocks (only consider OBs whose displacement bar already finished before the last 2 bars)
    bull_obs_5m, bear_obs_5m = [], []
    for i in range(2, len(sub_5m) - 3):
        o, h, l, c = float(sub_5m["Open"].iloc[i]), float(sub_5m["High"].iloc[i]), float(sub_5m["Low"].iloc[i]), float(sub_5m["Close"].iloc[i])
        nxt_body    = float(sub_5m["Close"].iloc[i + 1] - sub_5m["Open"].iloc[i + 1])
        future_bars = sub_5m.iloc[i + 2:]
        if future_bars.empty:
            continue
        if c < o and nxt_body > (atr_5m * 0.70) and (not any(future_bars["Close"] < l)) and int((future_bars["Low"] <= h).sum()) <= 3 and spot >= l:
            bull_obs_5m.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_5m.index[i], "disp_idx": i + 1})
        if c > o and (-nxt_body) > (atr_5m * 0.70) and (not any(future_bars["Close"] > h)) and int((future_bars["High"] >= l).sum()) <= 3 and spot <= h:
            bear_obs_5m.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_5m.index[i], "disp_idx": i + 1})

    nearest_bull_ob    = min(bull_obs, key=lambda z: abs(spot - z["top"])) if bull_obs else None
    nearest_bear_ob    = min(bear_obs, key=lambda z: abs(z["bot"] - spot)) if bear_obs else None
    nearest_bull_bb    = min(bull_breakers, key=lambda z: abs(spot - z["top"])) if bull_breakers else None
    nearest_bear_bb    = min(bear_breakers, key=lambda z: abs(z["bot"] - spot)) if bear_breakers else None
    nearest_bull_ob_5m = min(bull_obs_5m, key=lambda z: abs(spot - z["top"])) if bull_obs_5m else None
    nearest_bear_ob_5m = min(bear_obs_5m, key=lambda z: abs(z["bot"] - spot)) if bear_obs_5m else None

    # Strictly check retest on bars AFTER the OB + displacement candle (never the OB candle itself!)
    rec4_5m = sub_5m.iloc[-4:]
    def _post_15m_tapped(zone, is_bull):
        if not zone:
            return False
        post = rec4_5m[rec4_5m.index > zone["after_ts"]]
        if post.empty:
            return False
        if is_bull:
            return bool(float(post["Low"].min()) <= (zone["top"] + atr_5m * 0.30) and c0_close >= zone["bot"])
        return bool(float(post["High"].max()) >= (zone["bot"] - atr_5m * 0.30) and c0_close <= zone["top"])

    def _post_5m_tapped(zone, is_bull):
        if not zone:
            return False
        start_idx = max(zone["disp_idx"] + 1, len(sub_5m) - 4)
        if start_idx >= len(sub_5m):
            return False
        post = sub_5m.iloc[start_idx:]
        if is_bull:
            return bool(float(post["Low"].min()) <= (zone["top"] + atr_5m * 0.25) and c0_close >= zone["bot"])
        return bool(float(post["High"].max()) >= (zone["bot"] - atr_5m * 0.25) and c0_close <= zone["top"])

    tapped_bull_obs    = [z for z in bull_obs if _post_15m_tapped(z, True)]
    tapped_bull_bbs    = [z for z in bull_breakers if _post_15m_tapped(z, True)]
    tapped_bear_obs    = [z for z in bear_obs if _post_15m_tapped(z, False)]
    tapped_bear_bbs    = [z for z in bear_breakers if _post_15m_tapped(z, False)]
    tapped_bull_5m_obs = [z for z in bull_obs_5m if _post_5m_tapped(z, True)]
    tapped_bear_5m_obs = [z for z in bear_obs_5m if _post_5m_tapped(z, False)]

    if tapped_bull_obs:
        nearest_bull_ob = tapped_bull_obs[-1]
    if tapped_bull_bbs:
        nearest_bull_bb = tapped_bull_bbs[-1]
    if tapped_bear_obs:
        nearest_bear_ob = tapped_bear_obs[-1]
    if tapped_bear_bbs:
        nearest_bear_bb = tapped_bear_bbs[-1]
    if tapped_bull_5m_obs:
        nearest_bull_ob_5m = tapped_bull_5m_obs[-1]
    if tapped_bear_5m_obs:
        nearest_bear_ob_5m = tapped_bear_5m_obs[-1]

    tapped_bull_poi   = bool(tapped_bull_obs or tapped_bull_bbs)
    tapped_bear_poi   = bool(tapped_bear_obs or tapped_bear_bbs)
    tapped_bull_5m_ob = bool(tapped_bull_5m_obs)
    tapped_bear_5m_ob = bool(tapped_bear_5m_obs)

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
        "h1_bias": h1_bias, "ltf_bias": ltf_bias, "ltf_event": ltf_event,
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

def fetch_live_smt_divergence(pair_key, df_5m):
    cached = smt_cache.get(pair_key)
    if cached and (time.time() - cached["ts"]) < 120:
        return cached["data"]

    info = ASSETS[pair_key]
    corr_df, corr_label = None, info["smt_pair_name"]
    if info["is_crypto"]:
        corr_df = fetch_crypto_ohlc("ETH-USD", "ETHUSDT", gran=300, bin_iv="5m", limit=120)
    else:
        if TWELVEDATA_API_KEY:
            corr_df = fetch_twelvedata_tf("XAG/USD", "5min", limit=120)
        if corr_df is None:
            try:
                corr_df = sanitize_df(yf.Ticker("SI=F").history(period="2d", interval="5m", auto_adjust=False), min_bars=25)
            except Exception:
                corr_df = None

    res = {"status": f"⚪ No SMT vs {corr_label}", "bias": 0, "pair": corr_label}
    if corr_df is not None and not corr_df.empty:
        # Ensure correlated asset data isn't delayed > 15 min relative to primary asset
        lag_min = abs((df_5m.index[-1].to_pydatetime() - corr_df.index[-1].to_pydatetime()).total_seconds()) / 60.0
        if lag_min <= 15.0:
            joined = df_5m[["High", "Low"]].iloc[:-1].tail(48).join(corr_df[["High", "Low"]].tail(65), how="inner", lsuffix="_a", rsuffix="_b")
            if len(joined) >= 20:
                df_a = pd.DataFrame({"High": joined["High_a"], "Low": joined["Low_a"]}, index=joined.index)
                df_b = pd.DataFrame({"High": joined["High_b"], "Low": joined["Low_b"]}, index=joined.index)
                ah, al = detect_swings(df_a, left=2, right=2)
                bh, bl = detect_swings(df_b, left=2, right=2)
                if len(al) >= 2 and len(bl) >= 2 and abs(al[-1]["idx"] - bl[-1]["idx"]) <= 4:
                    if al[-1]["price"] < al[-2]["price"] and bl[-1]["price"] > bl[-2]["price"]:
                        res = {"status": f"🟢 BULLISH SMT vs {corr_label}", "bias": +1, "pair": corr_label}
                    elif al[-1]["price"] > al[-2]["price"] and bl[-1]["price"] < bl[-2]["price"]:
                        res = {"status": f"🟢 BULLISH SMT ({corr_label} Swept Low)", "bias": +1, "pair": corr_label}
                if res["bias"] == 0 and len(ah) >= 2 and len(bh) >= 2 and abs(ah[-1]["idx"] - bh[-1]["idx"]) <= 4:
                    if ah[-1]["price"] > ah[-2]["price"] and bh[-1]["price"] < bh[-2]["price"]:
                        res = {"status": f"🔴 BEARISH SMT vs {corr_label}", "bias": -1, "pair": corr_label}
                    elif ah[-1]["price"] < ah[-2]["price"] and bh[-1]["price"] > bh[-2]["price"]:
                        res = {"status": f"🔴 BEARISH SMT ({corr_label} Swept High)", "bias": -1, "pair": corr_label}

    smt_cache[pair_key] = {"ts": time.time(), "data": res}
    return res

def compute_master_ict(df_5m, df_15m, spot, dec=2, is_crypto=False, smt_data=None, smc_data=None, at_utc=None):
    atr_5m  = max(compute_atr(df_5m, 14), 1e-6)
    kz_info = get_ict_killzone_and_macro(is_crypto, at_utc=at_utc)

    df_ny = df_5m.copy()
    try:
        ny_idx = df_ny.index.tz_convert(ZoneInfo("America/New_York"))
    except Exception:
        ny_idx = df_ny.index + _us_eastern_offset(df_ny.index[-1].to_pydatetime())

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

    # Full Asian Range: 20:00 NY (prev day) to 02:00 NY (today)
    asian_p1 = prev_bars[prev_bars["ny_hr"] >= 20.0]
    asian_p2 = today_bars[today_bars["ny_hr"] < 2.0]
    asian_bars = pd.concat([asian_p1, asian_p2]) if (not asian_p1.empty or not asian_p2.empty) else pd.DataFrame()
    asia_h = round(float(asian_bars["High"].max()), dec) if not asian_bars.empty else pdh
    asia_l = round(float(asian_bars["Low"].min()), dec)  if not asian_bars.empty else pdl

    lon_bars = today_bars[(today_bars["ny_hr"] >= 2.0) & (today_bars["ny_hr"] < 6.0)]
    if lon_bars.empty:
        lon_bars = prev_bars[(prev_bars["ny_hr"] >= 2.0) & (prev_bars["ny_hr"] < 6.0)]
    lon_h = round(float(lon_bars["High"].max()), dec) if not lon_bars.empty else pdh
    lon_l = round(float(lon_bars["Low"].min()), dec)  if not lon_bars.empty else pdl

    today_hi = float(today_bars["High"].max()) if not today_bars.empty else spot
    today_lo = float(today_bars["Low"].min())  if not today_bars.empty else spot

    if asia_l <= spot <= asia_h and today_hi <= asia_h and today_lo >= asia_l:
        po3_phase = "📦 ACCUMULATION (Asian Range)"
    elif today_lo < asia_l and spot > midnight_open:
        po3_phase = "🎭 BULLISH JUDAS SWEEP ➔ EXPANSION"
    elif today_hi > asia_h and spot < midnight_open:
        po3_phase = "🎭 BEARISH JUDAS SWEEP ➔ EXPANSION"
    elif spot > midnight_open and spot > asia_h:
        po3_phase = "🚀 BULLISH EXPANSION"
    elif spot < midnight_open and spot < asia_l:
        po3_phase = "🚀 BEARISH EXPANSION"
    else:
        po3_phase = "🎭 MANIPULATION ZONE"

    # 5M FVGs + True Post-Creation Retest & Recency-Bounded IFVG
    sub_5   = df_5m.iloc[-55:-1]
    min_gap = atr_5m * 0.22
    bull_fvgs, bear_fvgs, bull_ifvgs, bear_ifvgs = [], [], [], []
    last_sub_idx = len(sub_5) - 1

    for i in range(2, len(sub_5)):
        h_p2, l_p2 = float(sub_5["High"].iloc[i - 2]), float(sub_5["Low"].iloc[i - 2])
        h_c, l_c   = float(sub_5["High"].iloc[i]), float(sub_5["Low"].iloc[i])
        after      = sub_5.iloc[i + 1:]
        bars_ago   = last_sub_idx - i

        if (l_c - h_p2) >= min_gap:
            gb, gt = round(h_p2, dec), round(l_c, dec)
            gce = round((gb + gt) / 2.0, dec)
            inv_mask = (after["Close"].values < gb) if not after.empty else np.array([], dtype=bool)
            if not np.any(inv_mask):
                if spot >= gb:
                    bull_fvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago, "sub_idx": i})
            elif spot <= gt:
                inv_idx = i + 1 + int(np.where(inv_mask)[0][0])
                bear_ifvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago, "inv_bars_ago": last_sub_idx - inv_idx})

        if (l_p2 - h_c) >= min_gap:
            gb, gt = round(h_c, dec), round(l_p2, dec)
            gce = round((gb + gt) / 2.0, dec)
            inv_mask = (after["Close"].values > gt) if not after.empty else np.array([], dtype=bool)
            if not np.any(inv_mask):
                if spot <= gt:
                    bear_fvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago, "sub_idx": i})
            elif spot >= gb:
                inv_idx = i + 1 + int(np.where(inv_mask)[0][0])
                bull_ifvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago, "inv_bars_ago": last_sub_idx - inv_idx})

    near_bull_fvg  = min(bull_fvgs, key=lambda g: abs(spot - g["ce"])) if bull_fvgs else None
    near_bear_fvg  = min(bear_fvgs, key=lambda g: abs(g["ce"] - spot)) if bear_fvgs else None
    near_bull_ifvg = min(bull_ifvgs, key=lambda g: g["inv_bars_ago"]) if bull_ifvgs else None
    near_bear_ifvg = min(bear_ifvgs, key=lambda g: g["inv_bars_ago"]) if bear_ifvgs else None

    bull_fvg_fresh  = bool(any(g["bars_ago"] <= 4 for g in bull_fvgs))
    bear_fvg_fresh  = bool(any(g["bars_ago"] <= 4 for g in bear_fvgs))
    bull_ifvg_fresh = bool(near_bull_ifvg and near_bull_ifvg["inv_bars_ago"] <= 4 and (spot - near_bull_ifvg["top"]) <= atr_5m * 2.2)
    bear_ifvg_fresh = bool(near_bear_ifvg and near_bear_ifvg["inv_bars_ago"] <= 4 and (near_bear_ifvg["bot"] - spot) <= atr_5m * 2.2)

    # CRITICAL FIX: Only detect FVG tap on candles STRICTLY AFTER the FVG creation candle!
    c0_cl = float(sub_5["Close"].iloc[-1])
    tapped_bull_fvg = False
    for g in reversed(bull_fvgs):
        if 1 <= g["bars_ago"] <= 24:
            post_bars = sub_5.iloc[max(g["sub_idx"] + 1, len(sub_5) - 3):]
            if not post_bars.empty and float(post_bars["Low"].min()) <= (g["top"] + atr_5m * 0.20) and c0_cl >= g["bot"]:
                tapped_bull_fvg = True
                near_bull_fvg = g
                break

    tapped_bear_fvg = False
    for g in reversed(bear_fvgs):
        if 1 <= g["bars_ago"] <= 24:
            post_bars = sub_5.iloc[max(g["sub_idx"] + 1, len(sub_5) - 3):]
            if not post_bars.empty and float(post_bars["High"].max()) >= (g["bot"] - atr_5m * 0.20) and c0_cl <= g["top"]:
                tapped_bear_fvg = True
                near_bear_fvg = g
                break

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

    recent_6 = df_5m.iloc[-7:-1]
    rec_hi, rec_lo, rec_cl = float(recent_6["High"].max()), float(recent_6["Low"].min()), float(recent_6["Close"].iloc[-1])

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
    if ASSETS[pair_key]["is_crypto"]:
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
# 8. 2-PHASE FUNDED RISK ENGINE + STRUCTURAL TRADE PLANNER
# =====================================================================
def get_dynamic_competition_risk():
    daily_limit, daily_lock, hard_cap_tr, scale = get_dynamic_daily_limits()

    if daily_pnl <= -daily_lock or total_pnl <= -OVERALL_HARD_LOCK:
        return 0.0, "🔴 DRAWDOWN LOCKED"
    if losses_today >= MAX_LOSSES_PER_DAY:
        return 0.0, f"🛑 DAILY LOSS CAP ({losses_today}/{MAX_LOSSES_PER_DAY} Losses)"
    if trades_today >= MAX_TRADES_PER_DAY:
        return 0.0, f"⏸️ DAILY TRADE CAP ({trades_today}/{MAX_TRADES_PER_DAY})"

    open_risk        = sum(t["risk_usd"] for t in open_trades if not t.get("be_locked"))
    max_conc_scaled  = round(MAX_CONCURRENT_RISK_USD * scale, 2)
    if open_risk >= max_conc_scaled:
        return 0.0, f"🛡️ CONCURRENT RISK CAP (${open_risk:,.0f} open)"

    rem_daily   = daily_lock + daily_pnl - open_risk
    rem_overall = OVERALL_HARD_LOCK + total_pnl - open_risk
    safe_room   = min(rem_daily, rem_overall, max_conc_scaled - open_risk)
    if safe_room < round(250.0 * scale, 2):
        return 0.0, "🔴 OPEN RISK ROOM EXHAUSTED"

    def_trigger = round(1200.0 * scale, 2)
    def_risk    = round(DEFENSE_RISK_USD * scale, 2)
    base_risk   = round(BASE_RISK_USD * scale, 2)
    t1_risk     = round(BOOST_RISK_TIER1_USD * scale, 2)
    t2_risk     = round(BOOST_RISK_TIER2_USD * scale, 2)

    if daily_pnl <= -def_trigger or losses_today >= 1 or total_pnl <= -round(3000.0 * scale, 2):
        target_r, mode = def_risk, f"🛡️ DEFENSE (${def_risk:,.0f})"
    elif total_pnl >= round(5500.0 * scale, 2) and daily_pnl >= 0.0 and losses_today == 0:
        target_r, mode = t2_risk, f"🚀 COMPOUND T2 (${t2_risk:,.0f})"
    elif total_pnl >= round(2500.0 * scale, 2) and daily_pnl >= 0.0 and losses_today == 0:
        target_r, mode = t1_risk, f"🔥 COMPOUND T1 (${t1_risk:,.0f})"
    else:
        target_r, mode = base_risk, f"⚖️ BASE (${base_risk:,.0f})"

    final_r = round(min(target_r, safe_room, hard_cap_tr), 2)
    return final_r, mode

def calc_lot_size_strict(pair_key, sl_dist, risk_budget_usd):
    info = ASSETS[pair_key]
    if risk_budget_usd <= 0 or sl_dist < info["min_sl_dist"] or sl_dist > info["max_sl_dist"]:
        return None, 0.0

    _, _, dyn_hard_cap, scale = get_dynamic_daily_limits()
    spec         = mt_resolve_symbol_spec(pair_key)
    c_size       = float(info["contract_size"])
    vmax         = min(spec["max_lot"], round(info["max_lot"] * max(1.0, scale), 2))
    hard_cap_usd = min(float(risk_budget_usd), dyn_hard_cap)
    loss_per_lot = ((sl_dist + info["spread_cost"] + info["slip_cushion"]) * c_size) + info["comm_per_lot"]
    lot          = mt_floor_volume(hard_cap_usd / max(loss_per_lot, 1e-9), spec["min_lot"], vmax, spec["step"])
    if lot is None:
        return None, 0.0

    est_risk = round((lot * (sl_dist + info["spread_cost"]) * c_size) + (lot * info["comm_per_lot"]), 2)
    return lot, est_risk

def build_competition_trade_plan(snap, direction, entry, risk_budget_usd):
    info   = snap["info"]
    dec    = info["decimals"]
    atr_5m = snap["atr_5m"]
    df_5m  = snap["df_5m"]
    amt    = snap["amt"]
    smc    = snap["smc"]
    ict    = snap["ict"]

    # Do NOT artificially squeeze ATR SL below volatility! Skip if too volatile.
    min_sl_floor = max(info["min_sl_dist"], round(atr_5m * info["min_sl_atr_mult"], dec))
    max_sl_cap   = info["max_sl_dist"]
    if min_sl_floor > max_sl_cap:
        return None, f"High ATR Volatility (Min SL {fmt(min_sl_floor, dec)} > Max {fmt(max_sl_cap, dec)})"

    sl_buffer = max(atr_5m * info["sl_atr_buf"], info["spread_cost"] * 2.0)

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

    # Real structural SLs only (removed noisy 3-candle fallback!)
    if direction == "BUY":
        if smc["bull_ob"] and smc["bull_ob"]["bot"] < entry:
            _add_sl(smc["bull_ob"]["bot"], "Behind 15M Bull OB", 1, max_sl_cap * 0.95)
        if smc["bull_ob_5m"] and smc["bull_ob_5m"]["bot"] < entry:
            _add_sl(smc["bull_ob_5m"]["bot"], "Behind 5M Bull OB", 1, max_sl_cap * 0.95)
        _add_sl(float(df_5m.iloc[-9:-1]["Low"].min()), "Behind 40M Swing Low", 2)
        _add_sl(float(df_5m.iloc[-6:-1]["Low"].min()), "Behind 25M Swing Low", 3)
    else:
        if smc["bear_ob"] and smc["bear_ob"]["top"] > entry:
            _add_sl(smc["bear_ob"]["top"], "Behind 15M Bear OB", 1, max_sl_cap * 0.95)
        if smc["bear_ob_5m"] and smc["bear_ob_5m"]["top"] > entry:
            _add_sl(smc["bear_ob_5m"]["top"], "Behind 5M Bear OB", 1, max_sl_cap * 0.95)
        _add_sl(float(df_5m.iloc[-9:-1]["High"].max()), "Behind 40M Swing High", 2)
        _add_sl(float(df_5m.iloc[-6:-1]["High"].max()), "Behind 25M Swing High", 3)

    if not sl_options:
        return None, f"Structural SL > Max {fmt(max_sl_cap, dec)} pts (Overextended)"

    sl_options.sort(key=lambda x: (x[2], x[0]))

    front_run   = max(atr_5m * 0.25, info["spread_cost"] * 2.0)
    raw_targets = []
    major_walls = []

    if direction == "BUY":
        for name, lvl in ict["bsl_pools"]:
            raw_targets.append((f"Liquidity {name}", lvl))
        raw_targets.append(("1H Range High", smc["dr_high"]))
        raw_targets.append(("AMT VAH", amt["vah"]))
        if smc.get("sw15_above"):
            raw_targets.append(("15M Swing High", smc["sw15_above"]))
        if smc["bear_ob"]:
            raw_targets.append(("Front-Run 15M Bear OB", smc["bear_ob"]["bot"]))
            major_walls.append(("15M Bear OB", smc["bear_ob"]["bot"]))
        if smc["bear_bb"]:
            major_walls.append(("Bear Breaker", smc["bear_bb"]["bot"]))
    else:
        for name, lvl in ict["ssl_pools"]:
            raw_targets.append((f"Liquidity {name}", lvl))
        raw_targets.append(("1H Range Low", smc["dr_low"]))
        raw_targets.append(("AMT VAL", amt["val"]))
        if smc.get("sw15_below"):
            raw_targets.append(("15M Swing Low", smc["sw15_below"]))
        if smc["bull_ob"]:
            raw_targets.append(("Front-Run 15M Bull OB", smc["bull_ob"]["top"]))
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
            last_reject_msg = f"SL ({fmt(cand_sl_dist, dec)}) ke liye 1.8R TP reach cap se bahar hai"
            continue

        wall_block = None
        for w_name, w_lvl in major_walls:
            if w_lvl is None:
                continue
            dist_to_wall = (w_lvl - entry) if direction == "BUY" else (entry - w_lvl)
            if 0 < dist_to_wall < (cand_sl_dist * 1.00):
                wall_block = f"Opposing {w_name} saamne ({fmt(dist_to_wall, dec)} pts)"
                break
        if wall_block:
            last_reject_msg = wall_block
            continue

        valid_targets = []
        for label, lvl in raw_targets:
            if lvl is None:
                continue
            adj_tp = (lvl - front_run) if direction == "BUY" else (lvl + front_run)
            dist   = (adj_tp - entry) if direction == "BUY" else (entry - adj_tp)
            if req_min_tp <= dist <= max_tp_cap:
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
            selected_tp_reason = f"Asymmetric Runner Target ({TARGET_RR_RATIO:.1f}R)"
        break

    if selected_sl_dist is None or selected_tp_dist is None:
        return None, last_reject_msg or "Safe SL + 1.8R+ Target match nahi hua"

    actual_rr = round(selected_tp_dist / max(selected_sl_dist, 1e-9), 2)
    sl_price  = round(entry - selected_sl_dist, dec) if direction == "BUY" else round(entry + selected_sl_dist, dec)
    be_price  = round(entry + selected_sl_dist * TRAIL_BE_TRIGGER_R, dec) if direction == "BUY" else round(entry - selected_sl_dist * TRAIL_BE_TRIGGER_R, dec)

    lot, risk_usd = calc_lot_size_strict(snap["pair_key"], selected_sl_dist, risk_budget_usd)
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
    df_5m, df_15m, df_1h, spot, feed_src, mt_quote = get_synced_ohlc(pair_key)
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
    extra  = btc_micro_cache["data"] if info["is_crypto"] else macro_cache["data"]

    return {
        "pair_key": pair_key, "info": info, "feed_src": feed_src,
        "df_5m": df_5m, "df_15m": df_15m, "df_1h": df_1h,
        "spot": spot, "mt_quote": mt_quote, "atr_5m": atr_5m,
        "amt": amt, "smc": smc, "ict": ict, "extra": extra
    }

def evaluate_master_smc_ict_signal(snap, risk_budget_usd, backtest_mode=False):
    info  = snap["info"]
    dec   = info["decimals"]
    df_5m = snap["df_5m"]
    spot  = snap["spot"]
    atr   = snap["atr_5m"]
    smc   = snap["smc"]
    ict   = snap["ict"]
    amt   = snap["amt"]
    extra = snap["extra"]

    if not ict["kz"]["active"]:
        return None, f"Session OFF ({ict['kz']['killzone']})"
    if not backtest_mode:
        news_ok, news_title = is_usd_news_clear()
        if not news_ok:
            return None, f"High-Impact USD News Guard ({news_title})"

    c0 = df_5m.iloc[-2]
    o0, h0, l0, cl0 = float(c0["Open"]), float(c0["High"]), float(c0["Low"]), float(c0["Close"])
    rng0       = max(h0 - l0, 1e-9)
    body_r     = abs(cl0 - o0) / rng0
    close_pos  = (cl0 - l0) / rng0
    upper_wick = (h0 - max(o0, cl0)) / rng0
    lower_wick = (min(o0, cl0) - l0) / rng0

    if body_r < 0.40:
        return None, f"Weak 5M candle body ({body_r*100:.0f}% < 40%)"
    if rng0 < (atr * 0.35):
        return None, f"Dead micro-candle ({rng0/atr:.2f}x ATR)"
    if rng0 > (atr * 2.50):
        return None, f"Climax spike candle ({rng0/atr:.1f}x ATR — trap avoid)"

    # Anti-chase check in live mode: don't enter if current forming price already ran > 1.2x ATR away from c0 Close
    if not backtest_mode and abs(spot - cl0) > (atr * 1.25):
        return None, f"Late Entry Guard: price already moved {abs(spot - cl0)/atr:.1f}x ATR after close"

    h1_bias        = smc["h1_bias"]
    is_ranging_rev = (h1_bias == "RANGING")
    in_sb_or_macro = (ict["kz"]["silver_bullet"] != "Inactive") or ("ACTIVE" in ict["kz"]["macro"])
    vwap_dist_atr  = (spot - amt["vwap"]) / max(atr, 1e-6)

    smc_triggers, smc_confirms = [], []
    ict_triggers, ict_confirms = [], []
    direction = None

    bull_sweep_or_poi = bool(
        ict["sweep_bias"] == +1 or smc["idm_sweep_bull"]
        or smc["tapped_bull_poi"] or smc["tapped_bull_5m_ob"]
    )
    bear_sweep_or_poi = bool(
        ict["sweep_bias"] == -1 or smc["idm_sweep_bear"]
        or smc["tapped_bear_poi"] or smc["tapped_bear_5m_ob"]
    )

    if cl0 > o0 and close_pos >= 0.58 and (h1_bias == "BULLISH" or (is_ranging_rev and smc["pos_pct"] <= 42.0)):
        if upper_wick > 0.35:
            return None, f"Trap Guard: Heavy upper wick ({upper_wick*100:.0f}%) — BUY skip"
        if smc["pos_pct"] > 82.0 and amt["state"] != "ACCEPT_ABOVE":
            return None, f"Extreme Premium ({smc['pos_pct']:.0f}%) — BUY skip"
        if extra.get("score", 0) <= -2:
            return None, f"Bearish Macro/OI Headwind (score {extra['score']})"

        # Genuine Bullish Triggers (no un-pulled-back FVG/OB overlap)
        if smc["tapped_bull_poi"]:
            smc_triggers.append("SMC: 15M Bullish OB / Breaker Retest")
        if smc["tapped_bull_5m_ob"]:
            smc_triggers.append("SMC: 5M Bullish OB Retest")
        if smc["idm_sweep_bull"]:
            smc_triggers.append(f"SMC: {smc['idm_sweep_txt']}")
        if smc["in_bull_ote"] and smc["pos_pct"] <= 52.0:
            smc_triggers.append("SMC: Directional Bullish OTE Pullback")
        if smc["pos_pct"] <= 45.0 and amt["state"] in ("REJECT_VAL", "ACCEPT_ABOVE"):
            smc_triggers.append(f"SMC: Discount + {amt['state_label']}")

        if smc["ltf_broke_up"]:
            smc_confirms.append(f"SMC: {smc['ltf_event']}")
        if bull_sweep_or_poi and body_r >= 0.48 and close_pos >= 0.65:
            smc_confirms.append("SMC: Displacement Rejection from POI/Sweep")

        if ict["sweep_bias"] == +1:
            ict_triggers.append(f"ICT: {ict['sweep_event']}")
        if ict["smt"]["bias"] == +1:
            ict_triggers.append(f"ICT: {ict['smt']['status']}")
        if ict["tapped_bull_fvg"]:
            ict_triggers.append("ICT: 5M Bullish FVG Pullback Retest")
        if ict["bull_ifvg_fresh"]:
            ict_triggers.append("ICT: Fresh 5M Bullish IFVG Flip")
        if spot > ict["midnight_open"] and "BULLISH" in ict["po3_phase"] and (in_sb_or_macro or (0.0 <= vwap_dist_atr <= 2.4)):
            ict_triggers.append("ICT: Bullish PO3 + Macro/VWAP Aligned")

        # Fresh FVG confirms ONLY when preceded by Sweep / OB tap / FVG retest (2022 model, not blind spike!)
        if ict["bull_fvg_fresh"] and (bull_sweep_or_poi or ict["tapped_bull_fvg"] or ict["smt"]["bias"] == +1):
            ict_confirms.append("ICT: Post-Sweep/POI Bullish FVG (BISI)")
        if ict["bull_ifvg_fresh"] and (in_sb_or_macro or smc["ltf_broke_up"] or amt["state"] == "ACCEPT_ABOVE"):
            ict_confirms.append("ICT: Inverse FVG Confirmation")
        if (ict["sweep_bias"] == +1 or ict["tapped_bull_fvg"]) and body_r >= 0.48 and close_pos >= 0.65:
            ict_confirms.append("ICT: Bullish Displacement Close")
        if (ict["tapped_bull_fvg"] or smc["tapped_bull_poi"] or smc["in_bull_ote"]) and (in_sb_or_macro or amt["state"] in ("REJECT_VAL", "ACCEPT_ABOVE")):
            ict_confirms.append("ICT: Killzone Macro / Value Area Alignment")
        direction = "BUY"

    elif cl0 < o0 and close_pos <= 0.42 and (h1_bias == "BEARISH" or (is_ranging_rev and smc["pos_pct"] >= 58.0)):
        if lower_wick > 0.35:
            return None, f"Trap Guard: Heavy lower wick ({lower_wick*100:.0f}%) — SELL skip"
        if smc["pos_pct"] < 18.0 and amt["state"] != "ACCEPT_BELOW":
            return None, f"Extreme Discount ({smc['pos_pct']:.0f}%) — SELL skip"
        if extra.get("score", 0) >= 2:
            return None, f"Bullish Macro/OI Tailwind (score {extra['score']})"

        if smc["tapped_bear_poi"]:
            smc_triggers.append("SMC: 15M Bearish OB / Breaker Retest")
        if smc["tapped_bear_5m_ob"]:
            smc_triggers.append("SMC: 5M Bearish OB Retest")
        if smc["idm_sweep_bear"]:
            smc_triggers.append(f"SMC: {smc['idm_sweep_txt']}")
        if smc["in_bear_ote"] and smc["pos_pct"] >= 48.0:
            smc_triggers.append("SMC: Directional Bearish OTE Pullback")
        if smc["pos_pct"] >= 55.0 and amt["state"] in ("REJECT_VAH", "ACCEPT_BELOW"):
            smc_triggers.append(f"SMC: Premium + {amt['state_label']}")

        if smc["ltf_broke_down"]:
            smc_confirms.append(f"SMC: {smc['ltf_event']}")
        if bear_sweep_or_poi and body_r >= 0.48 and close_pos <= 0.35:
            smc_confirms.append("SMC: Displacement Rejection from POI/Sweep")

        if ict["sweep_bias"] == -1:
            ict_triggers.append(f"ICT: {ict['sweep_event']}")
        if ict["smt"]["bias"] == -1:
            ict_triggers.append(f"ICT: {ict['smt']['status']}")
        if ict["tapped_bear_fvg"]:
            ict_triggers.append("ICT: 5M Bearish FVG Pullback Retest")
        if ict["bear_ifvg_fresh"]:
            ict_triggers.append("ICT: Fresh 5M Bearish IFVG Flip")
        if spot < ict["midnight_open"] and "BEARISH" in ict["po3_phase"] and (in_sb_or_macro or (-2.4 <= vwap_dist_atr <= 0.0)):
            ict_triggers.append("ICT: Bearish PO3 + Macro/VWAP Aligned")

        if ict["bear_fvg_fresh"] and (bear_sweep_or_poi or ict["tapped_bear_fvg"] or ict["smt"]["bias"] == -1):
            ict_confirms.append("ICT: Post-Sweep/POI Bearish FVG (SIBI)")
        if ict["bear_ifvg_fresh"] and (in_sb_or_macro or smc["ltf_broke_down"] or amt["state"] == "ACCEPT_BELOW"):
            ict_confirms.append("ICT: Inverse FVG Confirmation")
        if (ict["sweep_bias"] == -1 or ict["tapped_bear_fvg"]) and body_r >= 0.48 and close_pos <= 0.35:
            ict_confirms.append("ICT: Bearish Displacement Close")
        if (ict["tapped_bear_fvg"] or smc["tapped_bear_poi"] or smc["in_bear_ote"]) and (in_sb_or_macro or amt["state"] in ("REJECT_VAH", "ACCEPT_BELOW")):
            ict_confirms.append("ICT: Killzone Macro / Value Area Alignment")
        direction = "SELL"

    if not direction:
        return None, f"Waiting clean candle aligned with 1H {h1_bias} (Pos: {smc['pos_pct']:.0f}%)"

    smc_full    = bool(smc_triggers and smc_confirms)
    ict_full    = bool(ict_triggers and ict_confirms)
    cross_combo = bool((smc_triggers and ict_confirms) or (ict_triggers and smc_confirms))

    if smc_full and ict_full:
        setup_source, setup_badge = "SMC + ICT", "🔥 SMC + ICT A++ CONFLUENCE"
        reasons = smc_triggers[:1] + ict_triggers[:1] + smc_confirms[:1] + ict_confirms[:1]
    elif smc_full:
        setup_source, setup_badge = "SMC", "🏛️ SMC MASTER SETUP"
        reasons = smc_triggers[:2] + smc_confirms[:1]
    elif ict_full:
        setup_source, setup_badge = "ICT", "🕰️ ICT MASTER SETUP"
        reasons = ict_triggers[:2] + ict_confirms[:1]
    elif cross_combo:
        setup_source, setup_badge = "SMC + ICT", "⚡ SMC + ICT HYBRID"
        reasons = (smc_triggers[:1] + ict_triggers[:1]) + (smc_confirms[:1] + ict_confirms[:1])
    else:
        return None, f"{direction} candle OK, waiting Trigger ({len(smc_triggers)+len(ict_triggers)}) + Confirm ({len(smc_confirms)+len(ict_confirms)})"

    if direction == "BUY" and vwap_dist_atr > 3.0 and amt["state"] != "ACCEPT_ABOVE":
        return None, f"Trap Guard: Overextended +{vwap_dist_atr:.1f}x ATR above VWAP"
    if direction == "SELL" and vwap_dist_atr < -3.0 and amt["state"] != "ACCEPT_BELOW":
        return None, f"Trap Guard: Overextended {vwap_dist_atr:.1f}x ATR below VWAP"

    if is_ranging_rev:
        has_extreme_rev = (ict["sweep_bias"] != 0) or smc["tapped_bull_poi"] or smc["tapped_bear_poi"] or smc["idm_sweep_bull"] or smc["idm_sweep_bear"]
        if not has_extreme_rev:
            return None, "1H RANGING — waiting Sweep or 15M OB reversal at extreme"

    entry = round(spot, dec)
    plan, plan_reason = build_competition_trade_plan(snap, direction, entry, risk_budget_usd)
    if plan is None:
        return None, f"{setup_source} {direction} mila par SL/TP Guard ne roka: {plan_reason}"

    sb_tag = " · SILVER BULLET" if ict["kz"]["silver_bullet"] != "Inactive" else ""
    return {
        "direction": direction,
        "action": "BUY (LONG) 🟢" if direction == "BUY" else "SELL (SHORT) 🔴",
        "setup_source": setup_source,
        "setup_badge": setup_badge,
        "setup_title": f"{setup_badge}{sb_tag}",
        "entry": entry,
        **plan,
        "reasons": reasons[:4]
    }, f"✅ EXECUTED {setup_source} {direction}"

# =====================================================================
# 9. REALISTIC WALK-FORWARD BACKTEST (MATCHES LIVE SMC+ICT RULES + COSTS)
# =====================================================================
def run_walkforward_backtest(pair_key):
    df_5m, df_15m, df_1h, _, feed_src, _ = get_synced_ohlc(pair_key)
    if df_5m is None or len(df_5m) < 160:
        return None

    info    = ASSETS[pair_key]
    dec     = info["decimals"]
    c_size  = float(info["contract_size"])
    df      = df_5m.iloc[:-1].copy()  # closed historical bars only
    hl      = df["High"] - df["Low"]
    hc      = np.abs(df["High"] - df["Close"].shift())
    lc      = np.abs(df["Low"] - df["Close"].shift())
    df["ATR"] = pd.concat([hl, hc, lc], axis=1).max(axis=1).rolling(14).mean().bfill()

    trades_r = []
    i = 90
    n = len(df) - 3

    while i < n:
        c = df.iloc[i]
        bar_ts = df.index[i].to_pydatetime()
        kz_chk = get_ict_killzone_and_macro(info["is_crypto"], at_utc=bar_ts)
        if not kz_chk["active"]:
            i += 1
            continue

        o, h, l, cl = float(c["Open"]), float(c["High"]), float(c["Low"]), float(c["Close"])
        atr = max(float(c["ATR"]), info["min_sl_dist"] * 0.20)
        rng = max(h - l, 1e-9)
        body_r = abs(cl - o) / rng
        if body_r < 0.40 or rng < (atr * 0.35) or rng > (atr * 2.50):
            i += 1
            continue

        # Construct causal slice ending at bar i (placed as iloc[-2] with dummy current forming bar at i+1)
        sub_5  = df.iloc[max(0, i - 144):i + 2].copy()
        sub_5.iloc[-1, sub_5.columns.get_loc("Open")]  = cl
        sub_5.iloc[-1, sub_5.columns.get_loc("High")]  = cl
        sub_5.iloc[-1, sub_5.columns.get_loc("Low")]   = cl
        sub_5.iloc[-1, sub_5.columns.get_loc("Close")] = cl

        sub_15 = df_15m[df_15m.index <= df.index[i]]
        sub_1h = df_1h[df_1h.index <= df.index[i]]
        if len(sub_15) < 25 or len(sub_1h) < 12:
            i += 1
            continue

        amt  = compute_amt_value_area(sub_5, dec)
        smc  = compute_master_smc(sub_5, sub_15, sub_1h, cl, dec)
        ict  = compute_master_ict(sub_5, sub_15, cl, dec, info["is_crypto"], None, smc, at_utc=bar_ts)
        snap = {
            "pair_key": pair_key, "info": info, "feed_src": feed_src,
            "df_5m": sub_5, "df_15m": sub_15, "df_1h": sub_1h,
            "spot": cl, "atr_5m": atr, "amt": amt, "smc": smc, "ict": ict, "extra": {"score": 0}
        }

        sig, _ = evaluate_master_smc_ict_signal(snap, BASE_RISK_USD, backtest_mode=True)
        if not sig:
            i += 1
            continue

        direction = sig["direction"]
        sl_d      = float(sig["initial_sl_dist"])
        # Realistic entry includes half-spread + slippage penalty
        cost_pts  = (info["spread_cost"] + info["slip_cushion"] * 0.5)
        entry     = cl + (cost_pts if direction == "BUY" else -cost_pts)
        sl_px     = sig["sl"]
        tp_px     = sig["tp2"]
        comm_r    = (sig["lot"] * info["comm_per_lot"]) / max(sl_d * sig["lot"] * c_size, 1e-9)

        stage  = 0
        exit_r = None
        last_j = i + 1
        for j in range(i + 1, min(i + 72, len(df))):
            last_j = j
            bj = df.iloc[j]
            bh, bl = float(bj["High"]), float(bj["Low"])
            if direction == "BUY":
                if bl <= sl_px:
                    exit_r = round(((sl_px - entry) / sl_d) - comm_r, 2)
                    break
                if bh >= tp_px:
                    exit_r = round(((tp_px - entry) / sl_d) - comm_r, 2)
                    break
                cur_r = (bh - entry) / sl_d
                if cur_r >= TRAIL_RUN_TRIGGER_R and stage < 3:
                    sw_sl    = float(df.iloc[max(i + 1, j - 4):j]["Low"].min()) if j > i + 1 else entry
                    cand_sl  = max(sw_sl, entry + sl_d * TRAIL_RUN_FLOOR_R)
                    if cand_sl <= bh - sl_d * 0.25:
                        sl_px = max(sl_px, cand_sl); stage = 3
                elif cur_r >= TRAIL_MID_TRIGGER_R and stage < 2:
                    sl_px = max(sl_px, entry + sl_d * TRAIL_MID_LOCK_R); stage = 2
                elif cur_r >= TRAIL_BE_TRIGGER_R and stage < 1:
                    sl_px = max(sl_px, entry + sl_d * TRAIL_BE_LOCK_R); stage = 1
            else:
                if bh >= sl_px:
                    exit_r = round(((entry - sl_px) / sl_d) - comm_r, 2)
                    break
                if bl <= tp_px:
                    exit_r = round(((entry - tp_px) / sl_d) - comm_r, 2)
                    break
                cur_r = (entry - bl) / sl_d
                if cur_r >= TRAIL_RUN_TRIGGER_R and stage < 3:
                    sw_sl    = float(df.iloc[max(i + 1, j - 4):j]["High"].max()) if j > i + 1 else entry
                    cand_sl  = min(sw_sl, entry - sl_d * TRAIL_RUN_FLOOR_R)
                    if cand_sl >= bl + sl_d * 0.25:
                        sl_px = min(sl_px, cand_sl); stage = 3
                elif cur_r >= TRAIL_MID_TRIGGER_R and stage < 2:
                    sl_px = min(sl_px, entry - sl_d * TRAIL_MID_LOCK_R); stage = 2
                elif cur_r >= TRAIL_BE_TRIGGER_R and stage < 1:
                    sl_px = min(sl_px, entry - sl_d * TRAIL_BE_LOCK_R); stage = 1

        if exit_r is not None:
            trades_r.append(exit_r)
        i = last_j + 2

    wins   = sum(1 for r in trades_r if r > 0.25)
    bes    = sum(1 for r in trades_r if -0.15 <= r <= 0.25)
    losses = sum(1 for r in trades_r if r < -0.15)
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
            y_lo = min(y_lo, signal["sl"], signal["tp2"])
            y_hi = max(y_hi, signal["sl"], signal["tp2"])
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
            ax.add_patch(mpatches.Rectangle((x0, min(ent, sl)),  w, abs(ent - sl),  facecolor="#f23645", alpha=0.18, edgecolor="#f23645", linewidth=0.9, zorder=5))
            ax.add_patch(mpatches.Rectangle((x0, min(ent, tp2)), w, abs(tp2 - ent), facecolor="#089981", alpha=0.18, edgecolor="#089981", linewidth=0.9, zorder=5))
            ax.plot([x0 - 2, right_x], [ent, ent], color="#2563eb", linestyle="--", linewidth=1.3, zorder=7)
            ax.plot([x0, x0 + w], [tp1, tp1], color="#f59e0b", linestyle="--", linewidth=1.0, zorder=6)
            ax.plot([x0, x0 + w], [tp2, tp2], color="#089981", linewidth=1.4, zorder=6)
            ax.plot([x0, x0 + w], [sl, sl],   color="#f23645", linewidth=1.4, zorder=6)

            for y_lvl, lbl, bg in [
                (tp2, f" TP {fmt(tp2, dec)} (1:{signal['actual_rr']:.1f}) ", "#089981"),
                (tp1, f" 1.35R BE {fmt(tp1, dec)} ",                          "#d97706"),
                (ent, f" ENTRY {fmt(ent, dec)} ",                             "#2563eb"),
                (sl,  f" SL {fmt(sl, dec)} ",                                 "#f23645")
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

        mode_hdr = f"{signal['setup_source']} RUNNER ({signal['direction']} · 1:{signal['actual_rr']:.2f} RR)" if signal else f"LIVE ANALYSIS (5M · {snap['feed_src']})"
        fig.text(0.02, 0.945, f"{info['mt5_name']} • {mode_hdr}", fontsize=10.0, fontweight="bold", color="#0f172a")
        fig.text(0.02, 0.908, f"1H: {smc['h1_bias']} ({smc['pd_zone']}) | {ict['kz']['killzone']}", fontsize=8.2, fontweight="bold", color="#334155")
        sub_foot = f"SL: {fmt(signal['sl_dist'], dec)} pts | Total Lot: {signal['lot']:.2f} | Risk: ${signal['risk_usd']:,.0f}" if signal else f"PO3: {ict['po3_phase']} | Feed: {snap['feed_src']}"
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
        f"🚨 <b>FUNDED CHALLENGE RUNNER — {esc(info['mt5_name'])}</b> 🚨\n"
        f"🤖 <b>Match-Trader:</b> <b>{esc(exec_res['status'])}</b>{note_line}\n"
        f"🏷️ <b>Engine:</b> <b>{esc(sig['setup_title'])}</b> | {esc(risk_mode)}\n\n"
        f"📢 <b>Action:</b> <b>{esc(sig['action'])}</b> | 🕒 {esc(ict['kz']['killzone'])}\n"
        f"🎯 <b>FILLED ENTRY:</b> <b><code>{fmt(sig['entry'], dec)}</code></b> | 💼 <b>Total Lot:</b> <b><code>{sig['lot']:.2f}</code></b>\n"
        f"🚀 <b>Runner TP (1:{sig['actual_rr']:.2f} · {fmt(sig['tp_dist'], dec)} pts):</b> <b><code>{fmt(sig['tp2'], dec)}</code></b> (<code>+${sig['reward_usd']:,.2f}</code>)\n"
        f"📌 <b>Target:</b> <i>{esc(sig['tp_reason'])}</i>\n"
        f"🛡️ <b>3-Stage Trail:</b> +1.35R BE (<code>{fmt(sig['tp1'], dec)}</code>) ➔ +1.85R Lock ➔ +2.25R Swing Trail\n"
        f"🛑 <b>Protected SL ({fmt(sig['sl_dist'], dec)} pts):</b> <code>{fmt(sig['sl'], dec)}</code> (Risk: <code>${sig['risk_usd']:,.2f}</code>)\n\n"
        f"🔍 <b>Confirmations:</b>\n{checklist}\n\n"
        f"💰 <b>Equity:</b> <code>${broker_equity:,.2f}</code> | Daily ({daily_pnl_source}): <code>${daily_pnl:+,.2f}</code> / -${daily_limit:,.0f}"
    )

def format_analysis_caption(snap, section="ALL"):
    info, dec, amt, smc, ict = snap["info"], snap["info"]["decimals"], snap["amt"], snap["smc"], snap["ict"]
    head = f"🧠 <b>{esc(info['mt5_name'])} • {esc(snap['feed_src'])}</b>\n📍 <b>Spot:</b> <code>{fmt(snap['spot'], dec)}</code> | 🕒 {esc(ict['kz']['killzone'])}\n\n"
    smc_b = (
        f"🏛️ <b>SMC:</b> 1H <b>{esc(smc['h1_bias'])}</b> ({esc(smc['pd_zone'])}) | {esc(smc['ltf_event'])}\n"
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
    avail, r_mode = get_dynamic_competition_risk()
    daily_limit, _, _, scale = get_dynamic_daily_limits()
    lines = ["🔎 <b>LIVE SCANNER DIAGNOSTIC (/why)</b>\n"]
    for p_key, p_info in ASSETS.items():
        snap = build_full_master_snapshot(p_key)
        if snap is None:
            lines.append(f"• <b>{p_info['mt5_name']}:</b> Data fetch pending")
            continue
        _, reason = evaluate_master_smc_ict_signal(snap, max(avail, round(BASE_RISK_USD * scale, 2)))
        last_skip_reason[p_key] = reason
        lines.append(
            f"• <b>{p_info['mt5_name']}</b> (<code>{fmt(snap['spot'], p_info['decimals'])}</code> | {esc(snap['feed_src'])} | ATR: <code>{fmt(snap['atr_5m'], p_info['decimals'])}</code>)\n"
            f"  └ <b>Status:</b> {esc(reason)}"
        )
    lines.append(f"\n🛡️ <b>Risk Mode:</b> {esc(r_mode)} (Avail: <code>${avail:,.0f}</code> | Losses Today: {losses_today}/{MAX_LOSSES_PER_DAY} | 5% Limit: <code>${daily_limit:,.0f}</code>) | 🕒 {ist_now().strftime('%I:%M %p IST')}")
    send_tg_message("\n".join(lines))

def send_backtest_summary():
    sync_broker_account_and_positions()
    send_chat_action("typing")
    daily_limit, _, _, _ = get_dynamic_daily_limits()
    g_bt = run_walkforward_backtest("XAU/USD")
    b_bt = run_walkforward_backtest("BTC/USD")

    def _fmt_bt(name, r):
        if not r:
            return f"• <b>{name}:</b> Insufficient bars"
        return f"• <b>{name} ({r['feed']}):</b> {r['total']} trades | W:{r['wins']} BE:{r['bes']} L:{r['losses']} | WR: <b>{r['wr']}%</b> | PF: <b>{r['pf']}</b> | Net: <b><code>{r['net_r']:+.2f}R</code></b>"

    msg = (
        f"📊 <b>LIVE FUNDED + WALK-FORWARD BACKTEST (WITH SPREAD & COMM)</b>\n\n"
        f"💰 <b>Real Match-Trader Equity:</b> <b><code>${broker_equity:,.2f}</code></b> (Net: <code>${total_pnl:+,.2f}</code>)\n"
        f"📅 <b>Daily PnL ({daily_pnl_source}):</b> <code>${daily_pnl:+,.2f}</code> / -${daily_limit:,.0f} | <b>Losses:</b> {losses_today}/{MAX_LOSSES_PER_DAY} | <b>Open:</b> {len(open_trades)}\n\n"
        f"🧪 <b>Exact Live-Rule Sim (2.3R Target + 3-Stage Trail):</b>\n"
        f"{_fmt_bt('XAUUSD', g_bt)}\n"
        f"{_fmt_bt('BTCUSD', b_bt)}\n"
        f"<i>(Includes spread, slippage & commission.)</i>"
    )
    send_tg_message(msg)

def send_status():
    sync_broker_account_and_positions()
    avail_risk, r_mode = get_dynamic_competition_risk()
    daily_limit, daily_lock, _, scale = get_dynamic_daily_limits()
    acct   = mt_check_account()
    xau_sp = mt_resolve_symbol_spec("XAU/USD")
    btc_sp = mt_resolve_symbol_spec("BTC/USD")
    xau_q  = mt_get_live_quote(xau_sp["symbol"], ASSETS["XAU/USD"]["spread_cost"])
    btc_q  = mt_get_live_quote(btc_sp["symbol"], ASSETS["BTC/USD"]["spread_cost"])
    xau_qt = f"{xau_q['bid']:,.2f}/{xau_q['ask']:,.2f} ({xau_q['source']})" if xau_q else "❌ N/A"
    btc_qt = f"{btc_q['bid']:,.2f}/{btc_q['ask']:,.2f} ({btc_q['source']})" if btc_q else "❌ N/A"
    open_s = ", ".join([f"{t['mt5_name']} {t['direction']} {t['lot']}L (Risk ${t.get('risk_usd', 0):,.0f})" for t in open_trades]) or "None"

    msg = (
        f"⚡ <b>2-PHASE FUNDED CHALLENGE BOT STATUS</b>\n\n"
        f"🤖 <b>Match-Trader:</b> <b>{esc(acct['status'])}</b>\n"
        f"📡 <b>Live Quotes:</b> XAU <code>{esc(xau_qt)}</code> | BTC <code>{esc(btc_qt)}</code>\n"
        f"🔒 <b>Scaled Max Lots ({scale:.2f}x):</b> XAU <code>{xau_sp['max_lot']:.2f}L</code> | BTC <code>{btc_sp['max_lot']:.2f}L</code>\n"
        f"🛡️ <b>Risk Engine:</b> <b>{esc(r_mode)}</b> (Next Cap: <code>${avail_risk:,.0f}</code> | Losses: {losses_today}/{MAX_LOSSES_PER_DAY})\n"
        f"💰 <b>Real Equity:</b> <code>${broker_equity:,.2f}</code> (Overall: <code>${total_pnl:+,.2f}</code> / -${OVERALL_MAX_LOSS_USD:,.0f})\n"
        f"📉 <b>Daily PnL ({daily_pnl_source}):</b> <code>${daily_pnl:+,.2f}</code> / -${daily_limit:,.0f} (Hard Lock: -${daily_lock:,.0f})\n"
        f"📂 <b>Synced Open Tickets ({len(open_trades)}):</b> {esc(open_s)}\n"
        f"🔎 <b>Gold:</b> {esc(last_skip_reason.get('XAU/USD', 'Scanning'))}\n"
        f"🔎 <b>BTC:</b> {esc(last_skip_reason.get('BTC/USD', 'Scanning'))}\n\n"
        f"⚡ Commands: <code>/gold</code>, <code>/btc</code>, <code>/why</code>, <code>/smc</code>, <code>/ict</code>, <code>/backtest</code>, <code>/status</code>"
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
                sync_broker_account_and_positions(startup=True)
                send_tg_message(f"✅ <b>Re-synced cleanly with Match-Trader (Equity: ${broker_equity:,.2f}, Open: {len(open_trades)}).</b>")
            elif txt in ["/all", "all"]:
                send_analysis_report("XAU/USD", "ALL"); send_analysis_report("BTC/USD", "ALL")
            elif txt in ["/smc", "smc"]:
                send_analysis_report("XAU/USD", "SMC"); send_analysis_report("BTC/USD", "SMC")
            elif txt in ["/ict", "ict"]:
                send_analysis_report("XAU/USD", "ICT"); send_analysis_report("BTC/USD", "ICT")
            else:
                for p_key, p_info in ASSETS.items():
                    if txt in p_info["cmd_keys"]:
                        send_analysis_report(p_key, "ALL")
                        break
    except Exception:
        pass

# =====================================================================
# 12. POST-ENTRY ONLY 3-STAGE TRAILING + MAIN SCANNER LOOP
# =====================================================================
def manage_open_trades(pair_key, df_5m, spot, dec, mt_quote=None):
    for tr in list(open_trades):
        if tr["pair_key"] != pair_key:
            continue

        init_r = max(float(tr.get("initial_sl_dist") or tr.get("sl_dist") or 1.0), 1e-6)
        ent    = float(tr["entry"])
        cur_sl = float(tr["sl"])
        stage  = int(tr.get("trail_stage", 0))

        # Use true exit price: Bid for closing BUY, Ask for closing SELL
        if mt_quote:
            live_px = float(mt_quote["bid"] if tr["direction"] == "BUY" else mt_quote["ask"])
        else:
            live_px = float(spot)

        # ONLY read closed 5M candles strictly AFTER the candle bucket when trade opened!
        opened_raw = tr.get("opened_at_utc")
        post_hi, post_lo = live_px, live_px
        if opened_raw:
            try:
                opened_dt = pd.to_datetime(opened_raw, utc=True)
                entry_bucket = opened_dt.replace(minute=(opened_dt.minute // 5) * 5, second=0, microsecond=0)
                closed_post = df_5m.iloc[:-1]
                closed_post = closed_post[closed_post.index > entry_bucket]
                if not closed_post.empty:
                    post_hi = max(live_px, float(closed_post["High"].max()))
                    post_lo = min(live_px, float(closed_post["Low"].min()))
            except Exception:
                pass

        best_prev = float(tr.get("best_px") or ent)
        if tr["direction"] == "BUY":
            best_now = max(best_prev, post_hi)
            cur_r    = (best_now - ent) / init_r
        else:
            best_now = min(best_prev, post_lo)
            cur_r    = (ent - best_now) / init_r
        tr["best_px"] = best_now

        new_sl    = None
        new_stage = stage
        stage_lbl = ""

        if cur_r >= TRAIL_RUN_TRIGGER_R:
            if tr["direction"] == "BUY":
                sw_sl    = float(df_5m.iloc[-5:-1]["Low"].min())
                floor_sl = ent + init_r * TRAIL_RUN_FLOOR_R
                cand_sl  = round(max(sw_sl, floor_sl), dec)
                # Leave at least 0.25R breathing room below live price
                if cand_sl > cur_sl + (init_r * 0.12) and cand_sl <= live_px - (init_r * 0.25):
                    new_sl, new_stage, stage_lbl = cand_sl, 3, "🚀 STAGE 3 RUNNER TRAIL"
            else:
                sw_sl    = float(df_5m.iloc[-5:-1]["High"].max())
                floor_sl = ent - init_r * TRAIL_RUN_FLOOR_R
                cand_sl  = round(min(sw_sl, floor_sl), dec)
                if (cur_sl == 0 or cand_sl < cur_sl - (init_r * 0.12)) and cand_sl >= live_px + (init_r * 0.25):
                    new_sl, new_stage, stage_lbl = cand_sl, 3, "🚀 STAGE 3 RUNNER TRAIL"

        elif cur_r >= TRAIL_MID_TRIGGER_R and stage < 2:
            cand_sl = round(ent + init_r * TRAIL_MID_LOCK_R, dec) if tr["direction"] == "BUY" else round(ent - init_r * TRAIL_MID_LOCK_R, dec)
            if (tr["direction"] == "BUY" and cand_sl > cur_sl and cand_sl < live_px) or (tr["direction"] == "SELL" and (cur_sl == 0 or cand_sl < cur_sl) and cand_sl > live_px):
                new_sl, new_stage, stage_lbl = cand_sl, 2, "💰 STAGE 2 PROFIT LOCK (+0.95R)"

        elif cur_r >= TRAIL_BE_TRIGGER_R and stage < 1:
            cand_sl = round(ent + init_r * TRAIL_BE_LOCK_R, dec) if tr["direction"] == "BUY" else round(ent - init_r * TRAIL_BE_LOCK_R, dec)
            if (tr["direction"] == "BUY" and cand_sl > cur_sl and cand_sl < live_px) or (tr["direction"] == "SELL" and (cur_sl == 0 or cand_sl < cur_sl) and cand_sl > live_px):
                new_sl, new_stage, stage_lbl = cand_sl, 1, "🛡️ STAGE 1 BREAKEVEN LOCK (+1.35R)"

        if new_sl is not None:
            mod_res = mt_modify_sl(tr.get("mt_position_id"), new_sl, dec)
            if mod_res["ok"] or (not AUTO_TRADE_ENABLED):
                tr["sl"]          = new_sl
                tr["trail_stage"] = new_stage
                tr["be_locked"]   = True
                tr["risk_usd"]    = 0.0
                save_local_state()
                send_tg_message(
                    f"{stage_lbl} — <b>{esc(tr['mt5_name'])} ({tr['lot']:.2f}L)</b>\n"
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
        save_local_state()

    sync_broker_account_and_positions()

    for pair_key, info in ASSETS.items():
        check_commands()
        if (not info["is_crypto"]) and (not is_gold_market_open()):
            last_skip_reason[pair_key] = "Market Closed / Rollover"
            continue

        snap = build_full_master_snapshot(pair_key)
        if snap is None:
            last_skip_reason[pair_key] = "Data feed retry / stale"
            continue

        manage_open_trades(pair_key, snap["df_5m"], snap["spot"], info["decimals"], mt_quote=snap.get("mt_quote"))

        avail_risk, risk_mode = get_dynamic_competition_risk()
        if avail_risk <= 0:
            last_skip_reason[pair_key] = f"Risk Guard Locked ({risk_mode})"
            continue

        if daily_pnl < 0 and any(not t.get("be_locked") for t in open_trades):
            last_skip_reason[pair_key] = "Defense Guard: 1 active risk trade limit while Daily PnL < $0"
            continue

        if any(t["pair_key"] == pair_key for t in open_trades):
            last_skip_reason[pair_key] = "Live position already open on Match-Trader"
            continue
        if utc_now() < pair_cooldown_until[pair_key]:
            last_skip_reason[pair_key] = "Post-trade cooldown"
            continue

        closed_ts = snap["df_5m"].index[-2]
        if last_signal_candle[pair_key] == closed_ts:
            continue

        # Only enter within first 3.5 minutes after closed_ts finishes (prevents late stale bar entries)
        mins_since_close = (utc_now() - (closed_ts.to_pydatetime() + timedelta(minutes=5))).total_seconds() / 60.0
        if mins_since_close > 3.5:
            last_skip_reason[pair_key] = f"Waiting fresh 5M bar close (lag {mins_since_close:.1f}m)"
            continue

        sig, reason = evaluate_master_smc_ict_signal(snap, avail_risk)
        last_skip_reason[pair_key] = reason
        if sig:
            last_signal_candle[pair_key] = closed_ts

            exec_res = mt_open_market_order(
                pair_key,
                sig["direction"],
                sig["entry"],
                sig["sl_dist"],
                sig["tp_dist"],
                avail_risk,
                dec=info["decimals"],
                comment=f"{sig['setup_source']} {sig['direction']}",
                structural_sl=sig["sl"],
                structural_tp=sig["tp2"]
            )

            if exec_res["ok"] and exec_res["tickets"]:
                c_size = float(info["contract_size"])
                sig["entry"]      = exec_res["broker_entry"]
                sig["sl"]         = exec_res["sl"]
                sig["tp2"]        = exec_res["tp"]
                sig["sl_dist"]    = round(abs(sig["entry"] - sig["sl"]), info["decimals"])
                sig["tp_dist"]    = round(abs(sig["tp2"] - sig["entry"]), info["decimals"])
                sig["tp1"]        = round(sig["entry"] + sig["sl_dist"] * TRAIL_BE_TRIGGER_R, info["decimals"]) if sig["direction"] == "BUY" else round(sig["entry"] - sig["sl_dist"] * TRAIL_BE_TRIGGER_R, info["decimals"])
                sig["actual_rr"]  = round(sig["tp_dist"] / max(sig["sl_dist"], 1e-9), 2)
                sig["lot"]        = exec_res["total_lot"]
                sig["risk_usd"]   = exec_res["total_risk"]
                sig["reward_usd"] = round(sig["tp_dist"] * sig["lot"] * c_size, 2)

                trades_today += 1
                now_iso = utc_now().isoformat()
                for tk in exec_res["tickets"]:
                    tk_sl_d = round(abs(tk["entry"] - tk["sl"]), info["decimals"])
                    tk_tp_d = round(abs(tk["tp"] - tk["entry"]), info["decimals"])
                    rec = {
                        **sig,
                        "pair_key": pair_key,
                        "mt5_name": info["mt5_name"],
                        "broker_symbol": info["broker_symbol"],
                        "mt_position_id": tk["position_id"],
                        "entry": tk["entry"],
                        "sl": tk["sl"],
                        "tp2": tk["tp"],
                        "sl_dist": tk_sl_d,
                        "initial_sl_dist": max(tk_sl_d, info["min_sl_dist"]),
                        "tp_dist": tk_tp_d,
                        "lot": tk["lot"],
                        "orig_risk_usd": tk["risk_usd"],
                        "risk_usd": tk["risk_usd"],
                        "reward_usd": round(tk_tp_d * tk["lot"] * c_size, 2),
                        "trail_stage": 0,
                        "be_locked": False,
                        "best_px": tk["entry"],
                        "opened_at_utc": now_iso
                    }
                    open_trades.append(rec)
                    log_trade_csv(rec, "OPENED", 0.0, 0.0)
                save_local_state()
            else:
                pair_cooldown_until[pair_key] = utc_now() + timedelta(minutes=2)

            buf = generate_master_chart(snap, signal=sig)
            send_tg_photo(format_signal_caption(snap, sig, exec_res, risk_mode), buf)

if __name__ == "__main__":
    print("Starting 2-Phase Funded Challenge Runner Bot...", flush=True)
    flush_old_updates()
    load_local_state()
    sync_broker_account_and_positions(startup=True)

    acct_check = mt_check_account()
    xau_sp     = mt_resolve_symbol_spec("XAU/USD")
    btc_sp     = mt_resolve_symbol_spec("BTC/USD")
    xau_q      = mt_get_live_quote(xau_sp["symbol"], ASSETS["XAU/USD"]["spread_cost"])
    btc_q      = mt_get_live_quote(btc_sp["symbol"], ASSETS["BTC/USD"]["spread_cost"])
    xau_qt     = f"{xau_q['bid']:,.2f}/{xau_q['ask']:,.2f} ({xau_q['source']})" if xau_q else "❌ N/A"
    btc_qt     = f"{btc_q['bid']:,.2f}/{btc_q['ask']:,.2f} ({btc_q['source']})" if btc_q else "❌ N/A"
    avail_r, r_mode = get_dynamic_competition_risk()
    daily_limit, daily_lock, _, scale = get_dynamic_daily_limits()

    send_tg_message(
        "⚡ <b>2-PHASE FUNDED CHALLENGE BOT ACTIVE</b>\n"
        f"• <b>Match-Trader:</b> {esc(acct_check['status'])}\n"
        f"• <b>Live Quotes:</b> XAU <code>{esc(xau_qt)}</code> | BTC <code>{esc(btc_qt)}</code>\n"
        f"• <b>5% Dynamic Scaling ({scale:.2f}x):</b> Daily Limit <code>-${daily_limit:,.0f}</code> | Lock <code>-${daily_lock:,.0f}</code> | Next Risk <code>${avail_r:,.0f}</code>\n"
        f"• <b>Synced Open:</b> {len(open_trades)} | <b>Daily PnL ({daily_pnl_source}):</b> <code>${daily_pnl:+,.2f}</code> | <b>Mode:</b> {esc(r_mode)}\n"
        "• <b>Commands:</b> <code>/status</code>, <code>/why</code>, <code>/backtest</code>, <code>/gold</code>, <code>/btc</code>"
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
