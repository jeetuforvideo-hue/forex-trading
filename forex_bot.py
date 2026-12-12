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
# 0. AUTO-INSTALL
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
TELEGRAM_SESSION.headers.update({"User-Agent": "Mozilla/5.0", "Connection": "keep-alive"})

EXECUTOR = ThreadPoolExecutor(max_workers=10)

# =====================================================================
# 1. CONFIGURATION
# =====================================================================
BOT_TOKEN          = os.getenv("BOT_TOKEN") or "YOUR_TELEGRAM_BOT_TOKEN"
CHAT_ID            = os.getenv("CHAT_ID") or "5610520408"
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY") or ""

AUTO_TRADE_ENABLED    = os.getenv("AUTO_TRADE_ENABLED", "true").lower() == "true"
MATCH_TRADER_BASE_URL = (os.getenv("MATCH_TRADER_BASE_URL") or "https://trader-api.match-trader.com").rstrip("/")
MATCH_TRADER_TOKEN    = os.getenv("MATCH_TRADER_TOKEN") or "YOUR_MATCH_TRADER_TOKEN"

STARTING_CAPITAL_USD = 100000.0

# --- Risk (fixed: small risk, hard daily brake) ---
RISK_PCT_PER_TRADE   = 0.005      # 0.50% of equity per trade
RISK_USD_DEFENSE     = 250.0      # after -1R on the day
MAX_RISK_USD         = 750.0      # absolute cap per trade
MAX_TRADES_PER_DAY   = 4          # 3-4 quality trades per day
MAX_LOSSES_PER_DAY   = 2          # stop the day after 2 losses
DAILY_STOP_R         = -2.0       # or -2R on the day
DAILY_STOP_USD       = 2500.0     # hard money brake
OVERALL_STOP_USD     = 8000.0
AFTER_LOSS_COOLDOWN_MIN = 45
AFTER_WIN_COOLDOWN_MIN  = 10

# --- Trade plan ---
MIN_RR_RATIO        = 2.0
TARGET_RR_RATIO     = 2.5
MAX_RR_CAP          = 3.5
TRAIL_STAGE1_R      = 1.5         # move SL only after 1.5R
TRAIL_STAGE1_LOCK_R = 0.50
TRAIL_STAGE2_R      = 2.5
TRAIL_STAGE2_ATR    = 0.20
MAX_SPREAD_MULT     = 2.5         # skip if live spread > 2.5x normal
SESSION_OPEN_WAIT_MIN = 5         # no entry in first 5 min of a killzone
SCORE_MIN           = 60          # confluence score gate
BARS_PER_SCAN       = 5

JOURNAL_CSV_PATH = "master_trading_journal.csv"
STATE_JSON_PATH  = "bot_runtime_state.json"

# --- Instruments ---
ASSETS = {
    "XAU/USD": {
        "mt5_name": "XAU/USD", "broker_symbol": "XAUUSD",
        "symbol_aliases": ["XAUUSD", "XAU/USD", "GOLD"],
        "cmd_keys": ["/gold", "gold", "/xauusd"],
        "tv_screener": "cfd", "yf_symbol": "GC=F",
        "smt_pair_name": "Silver (SI=F)", "smt_yf": "SI=F",
        "decimals": 2, "contract_size": 100.0,
        "spread_cost": 0.30, "slip_cushion": 0.30, "comm_per_lot": 3.00,
        "min_sl_dist": 4.00, "max_sl_dist": 14.00,
        "sl_atr_mult": 1.30, "sl_buf_atr": 0.35,
        "min_tp_dist": 8.00, "max_reach_tp": 45.00,
        "min_lot": 0.01, "max_lot": 3.80, "is_crypto": False
    },
    "BTC/USD": {
        "mt5_name": "BTC/USD", "broker_symbol": "BTCUSD",
        "symbol_aliases": ["BTCUSD", "BTC/USD", "BTCUSDT", "BITCOIN"],
        "cmd_keys": ["/btc", "btc", "/btcusd"],
        "tv_screener": "crypto", "yf_symbol": "BTC-USD",
        "smt_pair_name": "Ethereum (ETH)", "smt_yf": "ETH-USD",
        "decimals": 2, "contract_size": 1.0,
        "spread_cost": 20.00, "slip_cushion": 25.00, "comm_per_lot": 3.00,
        "min_sl_dist": 250.00, "max_sl_dist": 1100.00,
        "sl_atr_mult": 1.60, "sl_buf_atr": 0.45,
        "min_tp_dist": 500.00, "max_reach_tp": 3800.00,
        "min_lot": 0.01, "max_lot": 3.00, "is_crypto": True
    },
}

# --- Caches and runtime state ---
ohlc_cache          = {}
smt_cache           = {}
mt_symbol_cache     = {"ts": 0.0, "items": []}
mt_route_cache      = {"quote_idx": None, "candle_idx": None, "closed_idx": None}
macro_cache         = {"ts": 0.0, "data": {"score": 0, "label": "Syncing"}}
news_cache          = {"ts": 0.0, "events": [], "ok": False}
last_signal_candle  = {k: None for k in ASSETS}
last_skip_reason    = {k: "Initializing scanner..." for k in ASSETS}
pair_cooldown_until = {k: datetime.min.replace(tzinfo=timezone.utc) for k in ASSETS}
last_update_id      = 0
paused              = False

broker_equity        = STARTING_CAPITAL_USD
broker_balance       = STARTING_CAPITAL_USD
broker_free_margin   = STARTING_CAPITAL_USD
day_start_equity     = STARTING_CAPITAL_USD
daily_pnl            = 0.0
daily_r              = 0.0
total_pnl            = 0.0
daily_pnl_source     = "EST"
trades_today         = 0
losses_today         = 0
open_trades          = []
closed_trades        = []
sync_fail_count      = 0
current_day_utc      = datetime.now(timezone.utc).date()

# =====================================================================
# 2. MATCH-TRADER REST BRIDGE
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
        r = HTTP_SESSION.get(f"{MATCH_TRADER_BASE_URL}/v1/symbols",
                             headers=_mt_headers(), timeout=6.0)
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
    fallback = {
        "symbol": info["broker_symbol"], "min_lot": info["min_lot"],
        "max_lot": info["max_lot"], "step": 0.01, "digits": info["decimals"],
        "contract_size": info["contract_size"], "matched": False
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
    vmax_broker = float(chosen.get("volumeMax") or chosen.get("maxVolume") or chosen.get("maxOrderVolume") or info["max_lot"])
    vstep       = float(chosen.get("volumeStep") or chosen.get("stepVolume") or chosen.get("volumeIncrement") or 0.01)
    digits      = int(chosen.get("pricePrecision") or chosen.get("digits") or info["decimals"])

    return {
        "symbol": sym_name, "min_lot": max(vmin, 0.01),
        "max_lot": min(vmax_broker, info["max_lot"]),
        "step": max(vstep, 0.01), "digits": digits,
        "contract_size": info["contract_size"], "matched": True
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


def mt_get_live_quote(broker_symbol, fallback_spread=0.3):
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
            r = HTTP_SESSION.get(url, params=params, headers=_mt_headers(), timeout=3.0)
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
        return {"bid": mid - half_sp, "ask": mid + half_sp, "mid": mid,
                "spread": fallback_spread, "source": "MT_CANDLES"}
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
                "Date": ts, "Open": float(o_val), "High": float(h_val),
                "Low": float(l_val), "Close": float(c_val), "Volume": float(v_val or 0.0)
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
            r = HTTP_SESSION.get(url, params=params, headers=_mt_headers(), timeout=4.5)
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
        r = HTTP_SESSION.get(f"{MATCH_TRADER_BASE_URL}/v1/positions",
                             headers=_mt_headers(), timeout=4.5)
        if r.status_code == 200 and r.content:
            items = _extract_list_from_payload(r.json(), ("positions", "content", "data", "items", "result"))
            return items if items is not None else []
    except Exception:
        pass
    return None


def mt_get_closed_positions_today():
    """Closed positions since the UTC day start. None = endpoint unknown (never fake $0)."""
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

    list_keys = ("closedPositions", "positions", "content", "operations", "trades",
                 "history", "data", "items", "records", "result")
    for idx in order:
        url, params = routes[idx]
        try:
            r = HTTP_SESSION.get(url, params=params, headers=_mt_headers(), timeout=4.0)
            if r.status_code != 200 or not r.content:
                continue
            raw = r.json()
            items = _extract_list_from_payload(raw, list_keys)
            if items is None:
                continue
            mt_route_cache["closed_idx"] = idx
            records = []
            for p in items:
                if not isinstance(p, dict):
                    continue
                ct = (p.get("closeTime") or p.get("closedAt") or p.get("closeDate")
                      or p.get("time") or p.get("updatedAt") or p.get("timestamp"))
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
                records.append({
                    "id": str(p.get("id") or p.get("positionId") or ""),
                    "symbol": str(p.get("symbol") or ""),
                    "side": str(p.get("side") or p.get("type") or "").upper(),
                    "volume": float(p.get("volume") or 0.0),
                    "open_price": float(p.get("openPrice") or p.get("entryPrice") or 0.0),
                    "close_price": float(p.get("closePrice") or p.get("price") or 0.0),
                    "net": round(net, 2)
                })
            return {"records": records,
                    "realized_pnl": round(sum(x["net"] for x in records), 2),
                    "count": len(records),
                    "losses": sum(1 for x in records if x["net"] < 0)}
        except Exception:
            continue
    return None


def mt_check_account():
    if not AUTO_TRADE_ENABLED:
        return {"ok": False, "status": "Auto-Trade OFF", "equity": None, "balance": None,
                "free_margin": None, "margin": None, "daily_native": None, "access": "OFF"}
    if not _is_mt_token_ready():
        return {"ok": False, "status": "MATCH_TRADER_TOKEN not set", "equity": None, "balance": None,
                "free_margin": None, "margin": None, "daily_native": None, "access": "NO_TOKEN"}
    try:
        r = HTTP_SESSION.get(f"{MATCH_TRADER_BASE_URL}/v1/account",
                             headers=_mt_headers(), timeout=6.0)
        if r.status_code == 200:
            data   = r.json() if r.content else {}
            access = data.get("accessRight") or "FULL"
            bal    = data.get("balance")
            eq     = data.get("equity")
            fm     = data.get("freeMargin") or data.get("marginFree") or data.get("availableMargin")
            mgn    = data.get("margin") or data.get("usedMargin")
            d_nat  = None
            try:
                rs = HTTP_SESSION.get(f"{MATCH_TRADER_BASE_URL}/v1/account-summary",
                                      headers=_mt_headers(), timeout=4.0)
                if rs.status_code == 200 and rs.content:
                    sd = rs.json()
                    if isinstance(sd, dict):
                        eq  = sd.get("equity") if sd.get("equity") is not None else eq
                        bal = sd.get("balance") if sd.get("balance") is not None else bal
                        fm  = (sd.get("freeMargin") if sd.get("freeMargin") is not None else
                               (sd.get("marginFree") if sd.get("marginFree") is not None else
                                (sd.get("availableMargin") if sd.get("availableMargin") is not None else fm)))
                        mgn = sd.get("margin") if sd.get("margin") is not None else (
                              sd.get("usedMargin") if sd.get("usedMargin") is not None else mgn)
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
            parts = [f"CONNECTED ({access})"]
            if eq_f is not None:
                parts.append(f"Eq: ${eq_f:,.2f}")
            elif bal_f is not None:
                parts.append(f"Bal: ${bal_f:,.2f}")
            if fm_f is not None:
                parts.append(f"FreeMgn: ${fm_f:,.2f}")
            return {"ok": True, "status": " | ".join(parts), "equity": eq_f, "balance": bal_f,
                    "free_margin": fm_f, "margin": mg_f, "daily_native": d_nat, "access": access}
        if r.status_code == 401:
            return {"ok": False, "status": "401 Invalid/Expired Token", "equity": None, "balance": None,
                    "free_margin": None, "margin": None, "daily_native": None, "access": "401"}
        if r.status_code == 403:
            return {"ok": False, "status": "403 Account read scope missing", "equity": None, "balance": None,
                    "free_margin": None, "margin": None, "daily_native": None, "access": "403"}
        return {"ok": False, "status": f"API status {r.status_code}", "equity": None, "balance": None,
                "free_margin": None, "margin": None, "daily_native": None, "access": str(r.status_code)}
    except Exception as e:
        return {"ok": False, "status": f"Connection error: {str(e)[:80]}", "equity": None, "balance": None,
                "free_margin": None, "margin": None, "daily_native": None, "access": "ERR"}


def mt_modify_sl(position_id, new_sl_price, dec=2):
    if not AUTO_TRADE_ENABLED or not _is_mt_token_ready() or not position_id:
        return {"ok": False, "status": "No position id (manual SL update)"}
    url = f"{MATCH_TRADER_BASE_URL}/v1/positions/{position_id}"
    try:
        r = HTTP_SESSION.patch(url, json={"slPrice": round(float(new_sl_price), dec)},
                               headers=_mt_headers(), timeout=8.0)
        if r.status_code in (200, 201, 204):
            return {"ok": True, "status": f"SL -> {round(float(new_sl_price), dec):,.{dec}f}"}
        err_msg = (r.text or "")[:120]
        try:
            err_j = r.json()
            if isinstance(err_j, dict):
                err_msg = f"{err_j.get('title', '')} - {err_j.get('detail', '')}".strip(" -")
        except Exception:
            pass
        return {"ok": False, "status": f"SL reject ({r.status_code}): {err_msg[:100]}"}
    except Exception as e:
        return {"ok": False, "status": f"SL error: {str(e)[:100]}"}


def mt_emergency_close_position(position_id):
    if not AUTO_TRADE_ENABLED or not _is_mt_token_ready() or not position_id:
        return False
    attempts = [
        ("DELETE", f"{MATCH_TRADER_BASE_URL}/v1/positions/{position_id}", None),
        ("POST",   f"{MATCH_TRADER_BASE_URL}/v1/positions/{position_id}/close", {}),
    ]
    for method, url, body in attempts:
        try:
            r = HTTP_SESSION.request(method, url, json=body,
                                     headers=_mt_headers(with_idempotency=(method == "POST")),
                                     timeout=8.0)
            if r.status_code in (200, 201, 204):
                return True
        except Exception:
            continue
    return False


def _submit_single_mt_order(broker_symbol, direction, try_vol, final_sl, final_tp, p_dec, c_size, comm_per_lot, hard_cap_usd, broker_entry, comment):
    """Send one market order. SL is NEVER tightened after the fill."""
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

    if r.status_code not in (200, 201):
        err_msg = (r.text or "")[:180]
        try:
            err_j = r.json()
            if isinstance(err_j, dict):
                err_msg = f"{err_j.get('title', '')} - {err_j.get('detail', err_j.get('type', ''))}".strip(" -")
        except Exception:
            pass
        return {"ok": False, "code": r.status_code, "err": err_msg}

    pos_id, real_fill, exec_vol = None, broker_entry, try_vol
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
            same_sym = [p for p in live_positions
                        if isinstance(p, dict) and _norm_sym(p.get("symbol") or "") == tn]
            if same_sym:
                matched_p = same_sym[-1]
        if matched_p:
            pos_id = pos_id or matched_p.get("id") or matched_p.get("positionId")
            op_v = matched_p.get("openPrice") or matched_p.get("entryPrice")
            if op_v is not None and float(op_v) > 0:
                real_fill = round(float(op_v), p_dec)
            vv = matched_p.get("volume")
            if vv is not None and float(vv) > 0:
                exec_vol = float(vv)

    actual_sl_dist   = abs(real_fill - final_sl)
    actual_fill_risk = round((actual_sl_dist * exec_vol * c_size) + (exec_vol * comm_per_lot), 2)
    note = ""

    # Fail-safe: if slippage pushed risk far past the cap, close. Do not move SL into noise.
    if actual_fill_risk > hard_cap_usd * 1.35 and pos_id:
        if mt_emergency_close_position(pos_id):
            return {"ok": False, "code": 499,
                    "err": f"Emergency closed: slip risk ${actual_fill_risk:,.0f}"}
        note = " HIGH SLIP"

    return {
        "ok": True, "code": r.status_code, "position_id": pos_id, "lot": exec_vol,
        "entry": real_fill, "sl": round(float(final_sl), p_dec),
        "tp": round(float(final_tp), p_dec), "risk_usd": actual_fill_risk, "note": note
    }


def mt_open_market_order(pair_key, direction, signal_entry, sl_dist, tp_dist, risk_budget_usd, dec=2, comment="MasterBot"):
    """Single market order with spread guard, anti-chase guard and exact lot sizing."""
    info = ASSETS[pair_key]
    empty = {"ok": False, "status": "", "ticket": None, "lot": 0.0, "risk": 0.0,
             "entry": None, "sl": None, "tp": None}
    if not AUTO_TRADE_ENABLED:
        return {**empty, "status": "Auto-Trade OFF (signal only)"}
    if not _is_mt_token_ready():
        return {**empty, "status": "MATCH_TRADER_TOKEN missing (signal only)"}

    spec          = mt_resolve_symbol_spec(pair_key)
    broker_symbol = spec["symbol"]
    vmin, vstep   = spec["min_lot"], spec["step"]
    vmax          = min(spec["max_lot"], info["max_lot"])
    p_dec         = spec["digits"]
    c_size        = float(info["contract_size"])
    comm_per_lot  = float(info["comm_per_lot"])
    slip_cushion  = float(info["slip_cushion"])

    live_q = mt_get_live_quote(broker_symbol, fallback_spread=info["spread_cost"])
    if not live_q:
        return {**empty, "status": "Blocked: no live quote"}

    live_spread  = max(float(live_q.get("spread", 0.0)), info["spread_cost"])
    if live_spread > info["spread_cost"] * MAX_SPREAD_MULT:
        return {**empty, "status": f"Blocked: spread too wide ({live_spread:.5f})"}

    broker_entry = round(live_q["ask"] if direction.upper() == "BUY" else live_q["bid"], p_dec)
    adverse = (broker_entry - signal_entry) if direction.upper() == "BUY" else (signal_entry - broker_entry)
    if adverse > (sl_dist * 0.30):
        return {**empty, "entry": broker_entry,
                "status": f"Blocked: price already ran {adverse:.5f} against entry"}

    final_sl = round(broker_entry - sl_dist, p_dec) if direction.upper() == "BUY" else round(broker_entry + sl_dist, p_dec)
    final_tp = round(broker_entry + tp_dist, p_dec) if direction.upper() == "BUY" else round(broker_entry - tp_dist, p_dec)

    hard_cap_usd = min(float(risk_budget_usd), MAX_RISK_USD)
    loss_per_lot = ((sl_dist + live_spread + slip_cushion) * c_size) + comm_per_lot
    lot = mt_floor_volume(hard_cap_usd / max(loss_per_lot, 1e-9), vmin, vmax, vstep)
    if lot is None:
        return {**empty, "entry": broker_entry, "sl": final_sl, "tp": final_tp,
                "status": f"Blocked: min lot {vmin} risks more than ${hard_cap_usd:,.0f}"}

    res = _submit_single_mt_order(broker_symbol, direction, lot, final_sl, final_tp,
                                  p_dec, c_size, comm_per_lot, hard_cap_usd,
                                  broker_entry, comment)
    if not res["ok"]:
        return {**empty, "entry": broker_entry, "sl": final_sl, "tp": final_tp,
                "status": f"Reject ({res['code']}): {str(res['err'])[:110]}"}

    return {
        "ok": True, "status": f"FILLED ID {res['position_id']}{res.get('note', '')}",
        "ticket": res, "lot": res["lot"], "risk": res["risk_usd"],
        "entry": res["entry"], "sl": res["sl"], "tp": res["tp"]
    }


# =====================================================================
# 3. BROKER SYNC + TRADE RESULT LOGGING
# =====================================================================
def save_local_state():
    try:
        payload = {
            "day_utc": str(current_day_utc),
            "day_start_equity": day_start_equity,
            "trades_today": trades_today,
            "losses_today": losses_today,
            "daily_r": daily_r,
            "open_trades": open_trades
        }
        with open(STATE_JSON_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass


def load_local_state():
    global day_start_equity, trades_today, losses_today, open_trades, daily_r
    if not os.path.isfile(STATE_JSON_PATH):
        return
    try:
        with open(STATE_JSON_PATH, "r", encoding="utf-8") as f:
            st = json.load(f)
        if st.get("day_utc") == str(current_day_utc):
            day_start_equity = float(st.get("day_start_equity", STARTING_CAPITAL_USD))
            trades_today     = int(st.get("trades_today", 0))
            losses_today     = int(st.get("losses_today", 0))
            daily_r          = float(st.get("daily_r", 0.0))
        if isinstance(st.get("open_trades"), list):
            open_trades = st["open_trades"]
    except Exception:
        pass


def _match_pair_key_from_broker_sym(sym_str):
    sn = _norm_sym(sym_str)
    for pk, info in ASSETS.items():
        aliases = [_norm_sym(a) for a in info.get("symbol_aliases", [info["broker_symbol"]])]
        if sn in aliases or any(sn.startswith(a) for a in aliases):
            return pk
    return None


def _close_trade_record(tr, pnl_usd):
    """Write one closed-trade row. This is what makes /stats possible."""
    r_mult = round(pnl_usd / max(float(tr.get("risk_usd") or tr.get("planned_risk") or 1.0), 1.0), 2)
    row = {
        "Time_IST": ist_now().strftime("%Y-%m-%d %I:%M %p"),
        "Asset": tr.get("mt5_name", ""),
        "Engine": tr.get("setup_source", ""),
        "Direction": tr.get("direction", ""),
        "Setup_Score": tr.get("score", ""),
        "Entry": tr.get("entry", ""),
        "SL": tr.get("sl", ""),
        "TP2": tr.get("tp2", ""),
        "Lot": tr.get("lot", ""),
        "Risk_USD": tr.get("planned_risk", tr.get("risk_usd", "")),
        "MT_Pos_ID": tr.get("mt_position_id") or "",
        "Result": "WIN" if pnl_usd > 0 else ("LOSS" if pnl_usd < 0 else "BE"),
        "R": f"{r_mult:+.2f}",
        "PnL_USD": f"{pnl_usd:+.2f}"
    }
    try:
        exists = os.path.isfile(JOURNAL_CSV_PATH)
        with open(JOURNAL_CSV_PATH, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(row.keys()))
            if not exists:
                w.writeheader()
            w.writerow(row)
    except Exception:
        pass
    closed_trades.append({**tr, "pnl_usd": pnl_usd, "r": r_mult})
    return r_mult


def sync_broker_account_and_positions(startup=False):
    global broker_equity, broker_balance, broker_free_margin, day_start_equity
    global total_pnl, daily_pnl, daily_pnl_source, trades_today, losses_today
    global open_trades, daily_r, sync_fail_count

    if not _is_mt_token_ready():
        return False

    acct = mt_check_account()
    if acct["ok"]:
        sync_fail_count = 0
        if acct["equity"] is not None:
            broker_equity = float(acct["equity"])
        if acct["balance"] is not None:
            broker_balance = float(acct["balance"])
        if acct["free_margin"] is not None:
            broker_free_margin = float(acct["free_margin"])
        total_pnl = round(broker_equity - STARTING_CAPITAL_USD, 2)
        if startup and not os.path.isfile(STATE_JSON_PATH):
            day_start_equity = broker_balance
    else:
        sync_fail_count += 1

    floating_pnl = round(broker_equity - broker_balance, 2)
    hist_today   = mt_get_closed_positions_today()

    if hist_today is not None:
        daily_pnl        = round(hist_today["realized_pnl"] + floating_pnl, 2)
        daily_pnl_source = "MT_HIST"
        trades_today     = max(trades_today, hist_today["count"])
        losses_today     = max(losses_today, hist_today["losses"])
    elif acct.get("daily_native") is not None:
        daily_pnl        = round(float(acct["daily_native"]) + floating_pnl, 2)
        daily_pnl_source = "MT_SUMMARY"
    else:
        daily_pnl        = round(broker_equity - day_start_equity, 2)
        daily_pnl_source = "SESSION_EST"

    live_pos = mt_get_open_positions()
    if live_pos is None:
        sync_fail_count += 1
        return False

    live_by_id = {}
    for p in live_pos:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("positionId") or "")
        if pid:
            live_by_id[pid] = p

    # Closed trades: log the real result, set cooldown, update R.
    hist_by_id = {}
    if hist_today is not None:
        for rec in hist_today["records"]:
            if rec["id"]:
                hist_by_id[rec["id"]] = rec

    for tr in list(open_trades):
        pid = str(tr.get("mt_position_id") or "")
        if pid and pid not in live_by_id:
            rec = hist_by_id.get(pid)
            pnl = rec["net"] if rec else 0.0
            r_mult = _close_trade_record(tr, pnl)
            daily_r = round(daily_r + r_mult, 2)
            open_trades.remove(tr)
            cool = AFTER_WIN_COOLDOWN_MIN if pnl >= 0 else AFTER_LOSS_COOLDOWN_MIN
            pair_cooldown_until[tr["pair_key"]] = utc_now() + timedelta(minutes=cool)
            trades_today += 1
            if pnl < 0:
                losses_today += 1
            send_tg_message(
                f"<b>CLOSED: {esc(tr['mt5_name'])} {esc(tr['direction'])} {tr['lot']:.2f}L</b>\n"
                f"Result: <b>{'WIN' if pnl > 0 else ('LOSS' if pnl < 0 else 'BE')}</b> | "
                f"PnL: <code>${pnl:+,.2f}</code> | R: <code>{r_mult:+.2f}</code>\n"
                f"Today: {trades_today} trades | {losses_today} losses | "
                f"<code>{daily_r:+.2f}R</code> | ${daily_pnl:+,.2f}"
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
        sl_dist = abs(entry - sl_px) if sl_px > 0 else info["min_sl_dist"]
        tp_dist = abs(tp_px - entry) if tp_px > 0 else round(sl_dist * TARGET_RR_RATIO, dec)
        c_size  = float(info["contract_size"])
        risk_u  = round((sl_dist * vol * c_size) + (vol * info["comm_per_lot"]), 2)
        be_done = (dir_s == "BUY" and sl_px >= entry) or (dir_s == "SELL" and 0 < sl_px <= entry)
        open_trades.append({
            "pair_key": pk, "mt5_name": info["mt5_name"],
            "broker_symbol": str(p.get("symbol") or info["broker_symbol"]),
            "mt_position_id": pid, "direction": dir_s, "setup_source": "SYNCED",
            "entry": entry, "sl": sl_px, "initial_sl_dist": max(sl_dist, info["min_sl_dist"]),
            "sl_dist": sl_dist, "tp2": tp_px if tp_px > 0 else (
                entry + tp_dist if dir_s == "BUY" else entry - tp_dist),
            "tp_dist": tp_dist, "tp_reason": "Broker target",
            "actual_rr": round(tp_dist / max(sl_dist, 1e-6), 2),
            "lot": vol, "risk_usd": risk_u, "planned_risk": risk_u,
            "trail_stage": 1 if be_done else 0, "be_locked": be_done, "score": 0
        })
        print(f"Synced broker position: {pk} {dir_s} {vol}L @ {entry}", flush=True)

    save_local_state()
    return True
# =====================================================================
# 4. TIME, SESSION, NEWS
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
    """Gold: closed Sat 03:30 IST to Mon 04:30 IST."""
    now = ist_now()
    wd = now.weekday()
    hr = now.hour + now.minute / 60.0
    if wd == 5 and hr >= 4.5:
        return False
    if wd == 6:
        return False
    if wd == 0 and hr < 4.5:
        return False
    return True


def get_session_info(is_crypto=False):
    now_utc = utc_now()
    ny      = to_ny(now_utc)
    ny_hr   = ny.hour + ny.minute / 60.0

    if (not is_crypto) and (not is_gold_market_open()):
        return {"active": False, "name": "Weekend closed", "minutes_in": 999,
                "silver_bullet": "Inactive", "macro": "Standby"}

    start = None
    if 2.0 <= ny_hr < 6.0:
        name, start = "London", 2.0
    elif 8.0 <= ny_hr < 12.0:
        name, start = "New York", 8.0
    elif 13.5 <= ny_hr < 16.0:
        name, start = "New York PM", 13.5
    else:
        return {"active": False, "name": "Outside London/NY", "minutes_in": 999,
                "silver_bullet": "Inactive", "macro": "Standby"}

    minutes_in = (ny_hr - start) * 60.0
    sb = "Inactive"
    if 3.0 <= ny_hr < 4.0:
        sb = "London Silver Bullet"
    elif 10.0 <= ny_hr < 11.0:
        sb = "NY AM Silver Bullet"
    elif 14.0 <= ny_hr < 15.0:
        sb = "NY PM Silver Bullet"

    macro = "Active" if (ny.minute >= 50 or ny.minute <= 10) else "Standby"
    return {"active": True, "name": name, "minutes_in": minutes_in,
            "silver_bullet": sb, "macro": macro}


def is_usd_news_clear():
    """Block +-20 min around high-impact USD news. If the feed never loaded, block."""
    now_ts = time.time()
    if (now_ts - news_cache["ts"]) > 1800 or (not news_cache["events"] and not news_cache["ok"]):
        fetched = False
        try:
            r = HTTP_SESSION.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=4.0)
            if r.status_code == 200:
                evts = []
                for it in r.json():
                    if str(it.get("impact", "")).strip() == "High" and str(it.get("country", "")).upper() == "USD":
                        try:
                            dt = datetime.fromisoformat(str(it.get("date", ""))).astimezone(timezone.utc)
                            evts.append({"title": str(it.get("title", "USD news")), "time": dt})
                        except Exception:
                            pass
                news_cache["events"] = evts
                news_cache["ts"] = now_ts
                news_cache["ok"] = True
                fetched = True
        except Exception:
            pass
        if not fetched:
            news_cache["ts"] = now_ts

    if not news_cache["ok"]:
        return False, "news feed unavailable"

    now_u = utc_now()
    for ev in news_cache["events"]:
        diff_m = (ev["time"] - now_u).total_seconds() / 60.0
        if -20.0 <= diff_m <= 20.0:
            return False, ev["title"]
    return True, "clear"


# =====================================================================
# 5. TELEGRAM + STATS
# =====================================================================
def esc(val):
    return html.escape(str(val), quote=False) if val is not None else ""


def strip_html_tags(text):
    return html.unescape(re.sub(r"<[^>]+>", "", str(text)))


def send_chat_action(action="typing", target_chat_id=CHAT_ID):
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        TELEGRAM_SESSION.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendChatAction",
                              json={"chat_id": target_chat_id, "action": action}, timeout=2.0)
    except Exception:
        pass


def send_tg_message(text, target_chat_id=CHAT_ID):
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        print(f"\n[TG MSG]\n{strip_html_tags(text)}\n", flush=True)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r = TELEGRAM_SESSION.post(url, json={"chat_id": target_chat_id, "text": text,
                                             "parse_mode": "HTML"}, timeout=6)
        if r.status_code == 200 and r.json().get("ok"):
            return
        TELEGRAM_SESSION.post(url, json={"chat_id": target_chat_id, "text": strip_html_tags(text)}, timeout=6)
    except Exception as e:
        print(f"TG message error: {e}", flush=True)


def send_tg_photo(caption_html, img_buf, target_chat_id=CHAT_ID):
    if img_buf is None or not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        send_tg_message(caption_html, target_chat_id)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    photo_bytes = img_buf.getvalue()
    try:
        r = TELEGRAM_SESSION.post(url, data={"chat_id": target_chat_id, "caption": caption_html[:1020],
                                             "parse_mode": "HTML"},
                                 files={"photo": ("signal.png", photo_bytes, "image/png")}, timeout=10)
        if r.status_code == 200 and r.json().get("ok"):
            return
        send_tg_message(caption_html, target_chat_id)
    except Exception as e:
        print(f"TG photo error: {e}", flush=True)
        send_tg_message(caption_html, target_chat_id)


def price_str(val, dec=2):
    return "N/A" if val is None else f"{float(val):,.{dec}f}"


def read_journal_stats():
    """Win rate, profit factor and expectancy from the journal."""
    if not os.path.isfile(JOURNAL_CSV_PATH):
        return None
    rows = []
    try:
        with open(JOURNAL_CSV_PATH, "r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("Result") in ("WIN", "LOSS", "BE"):
                    try:
                        rows.append({"r": float(row["R"]), "pnl": float(row["PnL_USD"]),
                                     "engine": row.get("Engine", ""), "asset": row.get("Asset", "")})
                    except Exception:
                        continue
    except Exception:
        return None
    if not rows:
        return None
    wins   = [x for x in rows if x["pnl"] > 0]
    losses = [x for x in rows if x["pnl"] < 0]
    gw = sum(x["r"] for x in wins)
    gl = abs(sum(x["r"] for x in losses))
    return {
        "trades": len(rows),
        "wins": len(wins),
        "losses": len(losses),
        "wr": round(len(wins) / max(len(rows), 1) * 100.0, 1),
        "pf": round(gw / gl, 2) if gl > 0 else 0.0,
        "avg_r": round(sum(x["r"] for x in rows) / len(rows), 2),
        "net_r": round(sum(x["r"] for x in rows), 2),
        "net_usd": round(sum(x["pnl"] for x in rows), 2)
    }


# =====================================================================
# 6. DATA ENGINE (CLOSED BARS ONLY - NO REPAINT)
# =====================================================================
def sanitize_df(df, min_bars=40):
    if df is None or df.empty:
        return None
    df = df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]
    if not isinstance(df.index, pd.DatetimeIndex):
        return None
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


def fetch_yf_5m(yf_symbol, period="5d"):
    try:
        raw = yf.Ticker(yf_symbol).history(period=period, interval="5m", auto_adjust=False)
        return sanitize_df(raw)
    except Exception:
        return None


def fetch_twelvedata_5m(symbol="XAU/USD", limit=450):
    if not TWELVEDATA_API_KEY:
        return None
    try:
        r = HTTP_SESSION.get("https://api.twelvedata.com/time_series",
                             params={"symbol": symbol, "interval": "5min", "outputsize": limit,
                                     "timezone": "UTC", "apikey": TWELVEDATA_API_KEY}, timeout=4.5).json()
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


def fetch_crypto_5m(cb_product="BTC-USD", binance_sym="BTCUSDT", limit=450):
    try:
        r = HTTP_SESSION.get(f"https://api.exchange.coinbase.com/products/{cb_product}/candles",
                             params={"granularity": 300}, timeout=3.5)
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
                df = pd.DataFrame(r, columns=["t", "Open", "High", "Low", "Close", "Volume",
                                              "ct", "qv", "tr", "tbb", "tbq", "ig"])
                df["Date"] = pd.to_datetime(df["t"], unit="ms", utc=True)
                df.set_index("Date", inplace=True)
                return sanitize_df(df)
        except Exception:
            continue
    return None


def _drop_unfinished_last_bar(df, minutes):
    """Remove the last bar if its bucket is still open."""
    if df is None or df.empty:
        return df
    now = utc_now()
    bucket = now.replace(minute=(now.minute // minutes) * minutes, second=0, microsecond=0)
    while len(df) > 1 and df.index[-1] >= pd.Timestamp(bucket):
        df = df.iloc[:-1]
    return df


def get_market_data(pair_key):
    """Return df_5m (closed bars), df_15m, df_1h (closed bars), spot, feed_src."""
    info = ASSETS[pair_key]
    now  = utc_now()
    bucket = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
    cached = ohlc_cache.get(pair_key)

    spec = mt_resolve_symbol_spec(pair_key)
    mt_future = EXECUTOR.submit(mt_get_live_quote, spec["symbol"], info["spread_cost"])

    df_5m, feed_src = None, cached["feed_src"] if cached else "UNKNOWN"

    if cached and cached["bucket"] == bucket and (time.time() - cached["ts"]) < 280:
        df_5m = cached["df_5m"].copy()
    else:
        df_mt = mt_fetch_candles(spec["symbol"], interval="M5", days_back=10, min_bars=500)
        if df_mt is not None:
            df_5m, feed_src = df_mt.tail(1500).copy(), "MT"
        else:
            if info["is_crypto"]:
                df_5m, feed_src = fetch_crypto_5m("BTC-USD", "BTCUSDT", 450), "COINBASE"
            else:
                df_5m = fetch_twelvedata_5m("XAU/USD", 450) if pair_key == "XAU/USD" else None
                feed_src = "TWELVEDATA"
                if df_5m is None:
                    df_5m, feed_src = fetch_yf_5m(info["yf_symbol"]), "YFINANCE"

            q0 = mt_future.result()
            if df_5m is not None and q0 and q0["mid"] > 0:
                basis = q0["mid"] - float(df_5m["Close"].iloc[-1])
                # align only a small basis; a big gap means a different contract
                if 0 < abs(basis) < q0["mid"] * 0.002:
                    for c in ["Open", "High", "Low", "Close"]:
                        df_5m[c] = df_5m[c] + basis

        if df_5m is not None:
            df_5m = _drop_unfinished_last_bar(df_5m, 5)
            ohlc_cache[pair_key] = {"ts": time.time(), "bucket": bucket,
                                    "df_5m": df_5m.copy(), "feed_src": feed_src}

    if df_5m is None or df_5m.empty:
        return None, None, None, None, "ERR"

    mt_quote = mt_future.result()
    spot = mt_quote["mid"] if (mt_quote and mt_quote["mid"] > 0) else float(df_5m["Close"].iloc[-1])

    df_15m = df_5m.resample("15min").agg({"Open": "first", "High": "max", "Low": "min",
                                         "Close": "last", "Volume": "sum"}).dropna()
    df_1h  = df_5m.resample("1h").agg({"Open": "first", "High": "max", "Low": "min",
                                       "Close": "last", "Volume": "sum"}).dropna()
    df_15m = _drop_unfinished_last_bar(df_15m, 15)
    df_1h  = _drop_unfinished_last_bar(df_1h, 60)

    return df_5m, df_15m, df_1h, spot, feed_src


def compute_atr(df, period=14):
    if df is None or len(df) < period + 1:
        return 0.0
    hl = df["High"] - df["Low"]
    hc = np.abs(df["High"] - df["Close"].shift())
    lc = np.abs(df["Low"] - df["Close"].shift())
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    return float(tr.rolling(period).mean().iloc[-1])


def detect_swings(df, left=2, right=2):
    highs = df["High"].values.astype(float)
    lows  = df["Low"].values.astype(float)
    sw_h, sw_l = [], []
    n = len(df)
    for i in range(left, n - right):
        if highs[i] >= np.max(highs[i - left:i]) and highs[i] > np.max(highs[i + 1:i + right + 1]):
            sw_h.append({"idx": i, "price": float(highs[i])})
        if lows[i] <= np.min(lows[i - left:i]) and lows[i] < np.min(lows[i + 1:i + right + 1]):
            sw_l.append({"idx": i, "price": float(lows[i])})
    return sw_h, sw_l


def compute_vwap_va(df_5m, dec=2):
    win = df_5m.tail(144).copy()
    tp  = (win["High"] + win["Low"] + win["Close"]) / 3.0
    if win["Volume"].sum() > 0:
        weights = win["Volume"].replace(0, win["Volume"].mean() * 0.1).values.astype(float)
    else:
        weights = np.maximum((win["High"] - win["Low"]).values.astype(float), 1e-9)
    vwap = round(float(np.sum(tp.values * weights) / max(np.sum(weights), 1e-9)), dec)
    lo_p, hi_p = float(win["Low"].min()), float(win["High"].max())
    if hi_p <= lo_p:
        return {"vwap": vwap, "vah": vwap, "val": vwap}
    edges   = np.linspace(lo_p, hi_p, 33)
    centers = (edges[:-1] + edges[1:]) / 2.0
    hist, _ = np.histogram(tp.values, bins=edges, weights=weights)
    poc_idx = int(np.argmax(hist))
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
    return {"vwap": vwap, "vah": round(float(centers[ri]), dec), "val": round(float(centers[li]), dec)}


# =====================================================================
# 7. STRATEGY: H1 BIAS + ZONE + SWEEP + DISPLACEMENT (SCORED)
# =====================================================================
def h1_bias(df_1h):
    if df_1h is None or len(df_1h) < 30:
        return "NEUTRAL", 0.0
    ema20 = float(df_1h["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
    ema50 = float(df_1h["Close"].ewm(span=50, adjust=False).mean().iloc[-1])
    close = float(df_1h["Close"].iloc[-1])
    sw_h, sw_l = detect_swings(df_1h, 2, 2)
    structure = "NEUTRAL"
    if len(sw_h) >= 2 and len(sw_l) >= 2:
        if sw_h[-1]["price"] > sw_h[-2]["price"] and sw_l[-1]["price"] > sw_l[-2]["price"]:
            structure = "BULL"
        elif sw_h[-1]["price"] < sw_h[-2]["price"] and sw_l[-1]["price"] < sw_l[-2]["price"]:
            structure = "BEAR"

    trend = 0.0
    if close > ema20 > ema50:
        trend = 1.0
    elif close < ema20 < ema50:
        trend = -1.0

    if structure == "BULL" and trend >= 0:
        return "BULL", 1.0
    if structure == "BEAR" and trend <= 0:
        return "BEAR", -1.0
    if trend > 0:
        return "BULL", 0.5
    if trend < 0:
        return "BEAR", 0.5
    return "NEUTRAL", 0.0


def find_order_blocks(df_15m, atr15, dec=2):
    """Last unmitigated 15M order blocks, closed bars only."""
    bull, bear = [], []
    if df_15m is None or len(df_15m) < 20:
        return bull, bear
    d = df_15m.tail(60).reset_index(drop=True)
    for i in range(2, len(d) - 2):
        o, h, l, c = (float(d["Open"].iloc[i]), float(d["High"].iloc[i]),
                      float(d["Low"].iloc[i]), float(d["Close"].iloc[i]))
        nxt_body = float(d["Close"].iloc[i + 1] - d["Open"].iloc[i + 1])
        after = d.iloc[i + 2:]
        if c < o and nxt_body > atr15 * 0.65 and not any(after["Close"] < l):
            bull.append({"top": round(h, dec), "bot": round(l, dec), "i": i})
        if c > o and (-nxt_body) > atr15 * 0.65 and not any(after["Close"] > h):
            bear.append({"top": round(h, dec), "bot": round(l, dec), "i": i})
    return bull[-4:], bear[-4:]


def find_fvgs(df_5m, atr5, dec=2):
    bull, bear = [], []
    d = df_5m.tail(55).reset_index(drop=True)
    gap = atr5 * 0.16
    for i in range(2, len(d) - 1):
        h2, l2 = float(d["High"].iloc[i - 2]), float(d["Low"].iloc[i - 2])
        hc, lc = float(d["High"].iloc[i]), float(d["Low"].iloc[i])
        after = d.iloc[i + 1:]
        if (lc - h2) >= gap and not any(after["Close"] < h2):
            bull.append({"bot": round(h2, dec), "top": round(lc, dec), "i": i})
        if (l2 - hc) >= gap and not any(after["Close"] > l2):
            bear.append({"bot": round(hc, dec), "top": round(l2, dec), "i": i})
    return bull[-4:], bear[-4:]


def build_signal(pair_key, df_5m, df_15m, df_1h, spot):
    """Return (signal_dict or None, reason). Uses closed bars only."""
    info = ASSETS[pair_key]
    dec  = info["decimals"]
    if df_5m is None or len(df_5m) < 60 or df_15m is None or len(df_15m) < 25 or df_1h is None or len(df_1h) < 25:
        return None, "Not enough closed bars"

    atr5  = compute_atr(df_5m, 14)
    atr15 = compute_atr(df_15m, 14)
    if atr5 <= 0 or atr15 <= 0:
        return None, "ATR unavailable"

    bias, bias_w = h1_bias(df_1h)
    if bias == "NEUTRAL":
        return None, "1H neutral - no trade"

    c0  = df_5m.iloc[-1]
    o0, h0, l0, cl0 = float(c0["Open"]), float(c0["High"]), float(c0["Low"]), float(c0["Close"])
    rng0 = max(h0 - l0, 1e-12)
    body = abs(cl0 - o0) / rng0
    close_pos = (cl0 - l0) / rng0
    prev_close = float(df_5m["Close"].iloc[-2])

    if rng0 > atr5 * 3.0:
        return None, "Climax bar - skip"

    bull_obs, bear_obs = find_order_blocks(df_15m, atr15, dec)
    bull_fvg, bear_fvg = find_fvgs(df_5m, atr5, dec)
    va = compute_vwap_va(df_5m, dec)

    direction = "BUY" if bias == "BULL" else "SELL"
    score = 0
    reasons = []

    # 1) HTF bias (25)
    score += 25 if bias_w >= 1.0 else 15
    reasons.append(f"1H {bias}")

    # 2) Displacement candle (20)
    disp = False
    if direction == "BUY" and cl0 > o0 and body >= 0.45 and rng0 >= atr5 * 0.75 and close_pos >= 0.58:
        disp = True
    if direction == "SELL" and cl0 < o0 and body >= 0.45 and rng0 >= atr5 * 0.75 and close_pos <= 0.42:
        disp = True
    if disp:
        score += 20
        reasons.append("5M displacement")

    # 3) Liquidity sweep in the last 3 closed bars (20)
    rec = df_5m.iloc[-4:]
    swept = False
    if direction == "BUY":
        sw_h, sw_l = detect_swings(df_5m.iloc[-40:-4], 2, 2)
        if sw_l:
            lvl = sw_l[-1]["price"]
            if float(rec["Low"].min()) < lvl and cl0 > lvl:
                swept = True
    else:
        sw_h, sw_l = detect_swings(df_5m.iloc[-40:-4], 2, 2)
        if sw_h:
            lvl = sw_h[-1]["price"]
            if float(rec["High"].max()) > lvl and cl0 < lvl:
                swept = True
    if swept:
        score += 20
        reasons.append("Liquidity sweep")

    # 4) Price at a fresh zone (20)
    zone = None
    tol = atr5 * 0.55
    if direction == "BUY":
        cands = [z for z in bull_obs if spot >= z["bot"] - tol and spot <= z["top"] + tol]
        if cands:
            zone = min(cands, key=lambda z: abs(spot - z["top"]))
        if zone is None:
            fz = [g for g in bull_fvg if spot >= g["bot"] - tol and spot <= g["top"] + tol]
            if fz:
                zone = min(fz, key=lambda g: abs(spot - g["top"]))
    else:
        cands = [z for z in bear_obs if spot >= z["bot"] - tol and spot <= z["top"] + tol]
        if cands:
            zone = min(cands, key=lambda z: abs(spot - z["bot"]))
        if zone is None:
            fz = [g for g in bear_fvg if spot >= g["bot"] - tol and spot <= g["top"] + tol]
            if fz:
                zone = min(fz, key=lambda g: abs(spot - g["bot"]))
    if zone:
        score += 20
        reasons.append("At OB/FVG zone")

    # 5) VWAP position (5)
    if (direction == "BUY" and spot <= va["vwap"]) or (direction == "SELL" and spot >= va["vwap"]):
        score += 5
        reasons.append("VWAP discount/premium")

    # 6) Context (10)
    extra = macro_cache["data"]
    if direction == "BUY" and extra.get("score", 0) >= 0:
        score += 10
    elif direction == "SELL" and extra.get("score", 0) <= 0:
        score += 10

    if score < SCORE_MIN:
        return None, (f"{direction} setups {score}/100 - below {SCORE_MIN} "
                      f"(disp={'Y' if disp else 'N'}, sweep={'Y' if swept else 'N'}, "
                      f"zone={'Y' if zone else 'N'})")

    if not disp:
        return None, f"{direction} no displacement on the signal bar"

    if not zone and not swept:
        return None, f"{direction} needs a zone or a sweep"

    # Opposing 15M zone too close in front = skip
    risk_probe = max(atr5 * info["sl_atr_mult"], info["min_sl_dist"])
    if direction == "BUY":
        walls = [z["bot"] for z in bear_obs if z["bot"] > spot]
        if walls and (min(walls) - spot) < risk_probe * 0.8:
            return None, "Opposing 15M supply right in front"
    else:
        walls = [z["top"] for z in bull_obs if z["top"] < spot]
        if walls and (spot - max(walls)) < risk_probe * 0.8:
            return None, "Opposing 15M demand right in front"

    mean12 = float(df_5m["Close"].iloc[-12:].mean())
    if direction == "BUY" and spot > mean12 + atr5 * 3.0:
        return None, "Overextended above the 1H mean"
    if direction == "SELL" and spot < mean12 - atr5 * 3.0:
        return None, "Overextended below the 1H mean"

    if not zone and not swept:
        return None, f"{direction} needs a zone or a sweep"

    plan, why = build_trade_plan(info, direction, spot, df_5m, atr5, zone)
    if plan is None:
        return None, why

    plan.update({
        "pair_key": pair_key, "direction": direction, "score": int(score),
        "reasons": reasons, "setup_source": "H1+bias+zone+sweep",
        "atr5": atr5
    })
    return plan, f"OK {direction} score {score}"


def build_trade_plan(info, direction, entry, df_5m, atr5, zone):
    dec = info["decimals"]

    if direction == "BUY":
        struct_low = min(float(df_5m["Low"].iloc[-4:].min()),
                         zone["bot"] if zone else float(df_5m["Low"].iloc[-4:].min()))
        raw_sl = struct_low - atr5 * info["sl_buf_atr"]
        sl_dist = entry - raw_sl
    else:
        struct_high = max(float(df_5m["High"].iloc[-4:].max()),
                          zone["top"] if zone else float(df_5m["High"].iloc[-4:].max()))
        raw_sl = struct_high + atr5 * info["sl_buf_atr"]
        sl_dist = raw_sl - entry

    sl_dist = max(sl_dist, atr5 * info["sl_atr_mult"], info["min_sl_dist"])
    sl_dist = min(sl_dist, info["max_sl_dist"])
    sl_dist = round(sl_dist, dec)

    tp_dist = round(sl_dist * TARGET_RR_RATIO, dec)
    tp_dist = min(tp_dist, info["max_reach_tp"])
    if tp_dist < info["min_tp_dist"] or tp_dist < sl_dist * MIN_RR_RATIO:
        return None, f"TP too small ({tp_dist:.5f}) for SL {sl_dist:.5f}"

    sl_price = round(entry - sl_dist, dec) if direction == "BUY" else round(entry + sl_dist, dec)
    tp_price = round(entry + tp_dist, dec) if direction == "BUY" else round(entry - tp_dist, dec)

    return {
        "entry": round(entry, dec), "sl": sl_price, "tp2": tp_price,
        "sl_dist": sl_dist, "tp_dist": tp_dist, "init_sl_dist": sl_dist,
        "actual_rr": round(tp_dist / max(sl_dist, 1e-9), 2),
        "sl_reason": "Structure + ATR buffer", "tp_reason": f"{TARGET_RR_RATIO:.1f}R target"
    }, "READY"
# =====================================================================
# 8. RISK ENGINE
# =====================================================================
def get_risk_budget():
    """Return (usd, label). 0 = do not trade."""
    if total_pnl <= -OVERALL_STOP_USD:
        return 0.0, "OVERALL STOP"
    if daily_pnl <= -DAILY_STOP_USD:
        return 0.0, "DAILY MONEY STOP"
    if daily_r <= DAILY_STOP_R:
        return 0.0, f"DAILY {DAILY_STOP_R:+.0f}R STOP"
    if losses_today >= MAX_LOSSES_PER_DAY:
        return 0.0, f"{MAX_LOSSES_PER_DAY} LOSSES - DAY OVER"
    if trades_today >= MAX_TRADES_PER_DAY:
        return 0.0, f"{MAX_TRADES_PER_DAY} TRADES DONE"

    open_risk = sum(float(t.get("risk_usd") or 0.0) for t in open_trades if not t.get("be_locked"))
    if len(open_trades) >= 1 and open_risk > 0:
        return 0.0, "Position already open"

    budget = broker_equity * RISK_PCT_PER_TRADE
    if daily_r <= -1.0:
        budget = min(budget, RISK_USD_DEFENSE)
    budget = min(budget, MAX_RISK_USD, max(broker_free_margin * 0.10, 0.0))
    if budget < 25.0:
        return 0.0, "Risk budget too small / low margin"
    return round(budget, 2), "NORMAL"


# =====================================================================
# 9. TRADE MANAGEMENT (CLOSED BARS ONLY)
# =====================================================================
def manage_open_trades(pair_key, df_5m, spot, dec):
    if df_5m is None or len(df_5m) < 6:
        return
    bar_hi = float(df_5m["High"].iloc[-1])
    bar_lo = float(df_5m["Low"].iloc[-1])

    for tr in list(open_trades):
        if tr["pair_key"] != pair_key:
            continue
        init_r = max(float(tr.get("initial_sl_dist") or tr.get("sl_dist") or 1.0), 1e-12)
        ent    = float(tr["entry"])
        cur_sl = float(tr["sl"])
        stage  = int(tr.get("trail_stage", 0))

        r_now = ((bar_hi - ent) / init_r) if tr["direction"] == "BUY" else ((ent - bar_lo) / init_r)
        new_sl, new_stage, label = None, stage, ""

        if r_now >= TRAIL_STAGE2_R and stage < 3:
            atr = compute_atr(df_5m, 14)
            if tr["direction"] == "BUY":
                cand = round(float(df_5m["Low"].iloc[-4:].min()) - atr * TRAIL_STAGE2_ATR, dec)
                if cand > cur_sl + init_r * 0.10 and cand < spot:
                    new_sl, new_stage, label = cand, 3, "STAGE 3 SWING TRAIL"
            else:
                cand = round(float(df_5m["High"].iloc[-4:].max()) + atr * TRAIL_STAGE2_ATR, dec)
                if (cur_sl == 0 or cand < cur_sl - init_r * 0.10) and cand > spot:
                    new_sl, new_stage, label = cand, 3, "STAGE 3 SWING TRAIL"

        elif r_now >= TRAIL_STAGE1_R and stage < 1:
            lock = round(ent + init_r * TRAIL_STAGE1_LOCK_R, dec) if tr["direction"] == "BUY" \
                   else round(ent - init_r * TRAIL_STAGE1_LOCK_R, dec)
            if (tr["direction"] == "BUY" and lock > cur_sl) or \
               (tr["direction"] == "SELL" and (cur_sl == 0 or lock < cur_sl)):
                new_sl, new_stage, label = lock, 1, f"STAGE 1 LOCK (+{TRAIL_STAGE1_LOCK_R:.1f}R)"

        if new_sl is not None:
            mod = mt_modify_sl(tr.get("mt_position_id"), new_sl, dec)
            if mod["ok"] or not AUTO_TRADE_ENABLED:
                tr["sl"] = new_sl
                tr["trail_stage"] = new_stage
                tr["be_locked"] = True
                save_local_state()
                send_tg_message(
                    f"<b>{label} - {esc(tr['mt5_name'])} {tr['lot']:.2f}L</b>\n"
                    f"SL -> <code>{price_str(new_sl, dec)}</code> | {esc(mod['status'])}"
                )


# =====================================================================
# 10. BACKTEST (SAME RULES, WITH COSTS)
# =====================================================================
def run_backtest(pair_key, days_back=20):
    info = ASSETS[pair_key]
    dec  = info["decimals"]
    spec = mt_resolve_symbol_spec(pair_key)

    df = mt_fetch_candles(spec["symbol"], interval="M5", days_back=days_back, min_bars=500)
    feed = "MT"
    if df is None:
        if info["is_crypto"]:
            df, feed = fetch_crypto_5m("BTC-USD", "BTCUSDT", 1000), "COINBASE"
        else:
            df, feed = fetch_yf_5m(info["yf_symbol"], period="1mo"), "YFINANCE"
    if df is None or len(df) < 300:
        return None
    df = _drop_unfinished_last_bar(df, 5)

    trades = []
    spread = info["spread_cost"]
    comm   = info["comm_per_lot"]
    risk_usd = 500.0
    n = len(df) - 2
    i = max(70, n - 1200)
    while i < n:
        win = df.iloc[:i + 1]
        d15 = win.resample("15min").agg({"Open": "first", "High": "max", "Low": "min",
                                         "Close": "last", "Volume": "sum"}).dropna()
        d1h = win.resample("1h").agg({"Open": "first", "High": "max", "Low": "min",
                                      "Close": "last", "Volume": "sum"}).dropna()
        if len(d15) < 25 or len(d1h) < 30:
            i += 1
            continue

        atr5 = compute_atr(win, 14)
        c0 = win.iloc[-1]
        o0, h0, l0, cl0 = float(c0["Open"]), float(c0["High"]), float(c0["Low"]), float(c0["Close"])
        rng0 = max(h0 - l0, 1e-12)
        if atr5 <= 0 or rng0 > atr5 * 2.8:
            i += 1
            continue

        bias, bias_w = h1_bias(d1h)
        if bias == "NEUTRAL":
            i += 1
            continue
        direction = "BUY" if bias == "BULL" else "SELL"
        body = abs(cl0 - o0) / rng0
        cpos = (cl0 - l0) / rng0

        disp = (cl0 > o0 and body >= 0.50 and rng0 >= atr5 * 0.85 and cpos >= 0.62) if direction == "BUY" \
               else (cl0 < o0 and body >= 0.50 and rng0 >= atr5 * 0.85 and cpos <= 0.38)
        if not disp:
            i += 1
            continue

        sw_h, sw_l = detect_swings(win.iloc[-40:-4], 2, 2)
        rec = win.iloc[-4:]
        swept = False
        if direction == "BUY" and sw_l:
            lvl = sw_l[-1]["price"]
            swept = float(rec["Low"].min()) < lvl and cl0 > lvl
        elif direction == "SELL" and sw_h:
            lvl = sw_h[-1]["price"]
            swept = float(rec["High"].max()) > lvl and cl0 < lvl

        entry = cl0 + (spread if direction == "BUY" else 0.0)
        sl_ref = float(win["Low"].iloc[-4:].min()) if direction == "BUY" else float(win["High"].iloc[-4:].max())
        sl_dist = entry - sl_ref if direction == "BUY" else sl_ref - entry
        sl_dist = max(sl_dist, atr5 * info["sl_atr_mult"], info["min_sl_dist"])
        sl_dist = min(sl_dist, info["max_sl_dist"])
        if sl_dist <= 0:
            i += 1
            continue
        tp_dist = sl_dist * TARGET_RR_RATIO

        sl_px = entry - sl_dist if direction == "BUY" else entry + sl_dist
        tp_px = entry + tp_dist if direction == "BUY" else entry - tp_dist
        stage, exit_r = 0, None

        for j in range(i + 1, min(i + 96, len(df))):
            bh, bl = float(df["High"].iloc[j]), float(df["Low"].iloc[j])
            if direction == "BUY":
                if bl <= sl_px:
                    exit_r = (sl_px - entry) / sl_dist
                    break
                if bh >= tp_px:
                    exit_r = tp_dist / sl_dist
                    break
                cur = (bh - entry) / sl_dist
                if cur >= TRAIL_STAGE1_R and stage < 1:
                    sl_px = max(sl_px, entry + sl_dist * TRAIL_STAGE1_LOCK_R); stage = 1
            else:
                if bh >= sl_px:
                    exit_r = (entry - sl_px) / sl_dist
                    break
                if bl <= tp_px:
                    exit_r = tp_dist / sl_dist
                    break
                cur = (entry - bl) / sl_dist
                if cur >= TRAIL_STAGE1_R and stage < 1:
                    sl_px = min(sl_px, entry - sl_dist * TRAIL_STAGE1_LOCK_R); stage = 1
            i = j

        if exit_r is not None:
            # costs: spread + commission per trade, in R
            cost_r = (spread / max(sl_dist, 1e-9)) + (comm / max(risk_usd, 1.0))
            trades.append(exit_r - cost_r)
        i += 3

    if not trades:
        return {"trades": 0, "feed": feed}
    wins   = [r for r in trades if r > 0]
    losses = [r for r in trades if r <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    return {
        "trades": len(trades), "wins": len(wins), "losses": len(losses),
        "wr": round(len(wins) / len(trades) * 100.0, 1),
        "pf": round(gw / gl, 2) if gl > 0 else 99.0,
        "avg_r": round(sum(trades) / len(trades), 2),
        "net_r": round(sum(trades), 2), "feed": feed
    }


# =====================================================================
# 11. CHART
# =====================================================================
def generate_chart(pair_key, df_5m, spot, sig=None):
    try:
        info = ASSETS[pair_key]
        dec  = info["decimals"]
        d = df_5m.tail(70)
        n = len(d)
        x = np.arange(n)
        o, h, l, c = (d["Open"].values.astype(float), d["High"].values.astype(float),
                      d["Low"].values.astype(float), d["Close"].values.astype(float))
        y_lo, y_hi = float(l.min()), float(h.max())
        if sig:
            y_lo = min(y_lo, sig["sl"], sig["tp2"])
            y_hi = max(y_hi, sig["sl"], sig["tp2"])
        span = max(y_hi - y_lo, 1e-9)

        fig = plt.figure(figsize=(10, 5.6), dpi=110, facecolor="#ffffff")
        ax = fig.add_axes([0.02, 0.08, 0.86, 0.82], facecolor="#ffffff")
        bull, bear = c >= o, c < o
        min_h = span * 0.004
        ax.vlines(x[bull], l[bull], h[bull], color="#089981", linewidth=1.0)
        ax.vlines(x[bear], l[bear], h[bear], color="#f23645", linewidth=1.0)
        ax.bar(x[bull], np.maximum(np.abs(c[bull] - o[bull]), min_h), bottom=np.minimum(o[bull], c[bull]),
               width=0.65, color="#089981")
        ax.bar(x[bear], np.maximum(np.abs(c[bear] - o[bear]), min_h), bottom=np.minimum(o[bear], c[bear]),
               width=0.65, color="#f23645")

        if sig:
            w = 12
            ax.add_patch(mpatches.Rectangle((n - 1, min(sig["entry"], sig["sl"])), w,
                                            abs(sig["entry"] - sig["sl"]), facecolor="#f23645", alpha=0.18))
            ax.add_patch(mpatches.Rectangle((n - 1, min(sig["entry"], sig["tp2"])), w,
                                            abs(sig["tp2"] - sig["entry"]), facecolor="#089981", alpha=0.18))
            for lvl, col in [(sig["entry"], "#2563eb"), (sig["sl"], "#f23645"), (sig["tp2"], "#089981")]:
                ax.plot([n - 2, n + 1], [lvl, lvl], color=col, linewidth=1.2)
            ax.set_xlim(-1, n + 1)
        else:
            ax.set_xlim(-1, n + 1)

        ax.axhline(spot, color="#0f172a", linestyle=":", linewidth=0.8, alpha=0.6)
        ax.set_ylim(y_lo - span * 0.10, y_hi + span * 0.10)
        ax.yaxis.tick_right()
        ax.grid(True, linestyle="-", linewidth=0.4, color="#f0f3fa")
        for sp in ["top", "left"]:
            ax.spines[sp].set_visible(False)
        tick_pos = [2, int(n * 0.4), n - 1]
        ax.set_xticks(tick_pos)
        ax.set_xticklabels([(d.index[i] + timedelta(hours=5, minutes=30)).strftime("%d %b %H:%M")
                            for i in tick_pos], fontsize=8)
        fig.text(0.02, 0.94, f"{info['mt5_name']} - {price_str(spot, dec)}", fontsize=11, fontweight="bold")
        if sig:
            fig.text(0.02, 0.02,
                     f"Score {sig['score']}/100 | SL {price_str(sig['sl_dist'], dec)} | "
                     f"1:{sig['actual_rr']:.1f}", fontsize=8.5, color="#475569")
        buf = io.BytesIO()
        plt.savefig(buf, format="png", dpi=110, facecolor="#ffffff")
        plt.close(fig)
        buf.seek(0)
        return buf
    except Exception as e:
        print(f"Chart error: {e}", flush=True)
        return None


# =====================================================================
# 12. REPORTS + COMMANDS
# =====================================================================
def format_signal_caption(pair_key, df_5m, spot, sig, ex, risk_label):
    info = ASSETS[pair_key]
    dec  = info["decimals"]
    sess = get_session_info(info["is_crypto"])
    reasons = "\n".join([f"+ {esc(r)}" for r in sig["reasons"]])
    return (
        f"<b>SETUP - {esc(info['mt5_name'])} {esc(sig['direction'])}</b>\n"
        f"Broker: <b>{esc(ex['status'])}</b>\n"
        f"Score: <b>{sig['score']}/100</b> | {esc(risk_label)} | {esc(sess['name'])}\n\n"
        f"Entry: <code>{price_str(ex['entry'], dec)}</code> | Lot: <b>{ex['lot']:.2f}</b>\n"
        f"SL: <code>{price_str(ex['sl'], dec)}</code> ({price_str(sig['sl_dist'], dec)})\n"
        f"TP: <code>{price_str(ex['tp'], dec)}</code> (1:{sig['actual_rr']:.2f})\n"
        f"Risk: <code>${ex['risk']:,.0f}</code> | Reward: <code>${sig['tp_dist'] * ex['lot'] * info['contract_size']:,.0f}</code>\n\n"
        f"<b>Confirmations:</b>\n{reasons}\n\n"
        f"Trail: +{TRAIL_STAGE1_R:.1f}R lock, +{TRAIL_STAGE2_R:.1f}R swing trail\n"
        f"Equity: <code>${broker_equity:,.0f}</code> | Today: <code>{daily_r:+.2f}R</code> "
        f"| ${daily_pnl:+,.0f}"
    )


def send_status():
    sync_broker_account_and_positions()
    avail, mode = get_risk_budget()
    acct = mt_check_account()
    open_s = ", ".join([f"{t['mt5_name']} {t['direction']} {t['lot']:.2f}L" for t in open_trades]) or "none"
    stats = read_journal_stats()
    st_txt = (f"{stats['trades']} trades | WR {stats['wr']}% | PF {stats['pf']} | {stats['net_r']:+.2f}R"
              if stats else "no closed trades yet")
    lines = [
        f"<b>BOT STATUS</b>",
        f"Broker: {esc(acct['status'])}",
        f"Equity: <code>${broker_equity:,.2f}</code> | Free margin: <code>${broker_free_margin:,.0f}</code>",
        f"Today: <b>{trades_today}/{MAX_TRADES_PER_DAY}</b> trades | "
        f"<b>{losses_today}/{MAX_LOSSES_PER_DAY}</b> losses | <code>{daily_r:+.2f}R</code> | "
        f"${daily_pnl:+,.0f} ({daily_pnl_source})",
        f"Risk budget: <code>${avail:,.0f}</code> ({esc(mode)})",
        f"Open: {esc(open_s)}",
        f"Journal: {esc(st_txt)}"
    ]
    for pk in ASSETS:
        lines.append(f"{esc(ASSETS[pk]['mt5_name'])}: {esc(last_skip_reason.get(pk, '-'))}")
    send_tg_message("\n".join(lines))


def send_stats():
    stats = read_journal_stats()
    if not stats:
        send_tg_message("No closed trades in the journal yet.")
        return
    send_tg_message(
        f"<b>JOURNAL STATS</b>\n"
        f"Trades: <b>{stats['trades']}</b> | Wins: {stats['wins']} | Losses: {stats['losses']}\n"
        f"Win rate: <b>{stats['wr']}%</b> | Profit factor: <b>{stats['pf']}</b>\n"
        f"Average: <b>{stats['avg_r']:+.2f}R</b> | Net: <b>{stats['net_r']:+.2f}R</b>\n"
        f"Net PnL: <code>${stats['net_usd']:+,.2f}</code>"
    )


def send_backtest():
    send_chat_action("typing")
    lines = ["<b>BACKTEST (same rules, with spread + commission)</b>"]
    for pk in ASSETS:
        r = run_backtest(pk, days_back=10)
        if not r or not r.get("trades"):
            lines.append(f"{esc(ASSETS[pk]['mt5_name'])}: no trades / no data")
            continue
        lines.append(
            f"{esc(ASSETS[pk]['mt5_name'])} ({r['feed']}): {r['trades']} trades | "
            f"WR {r['wr']}% | PF {r['pf']} | avg {r['avg_r']:+.2f}R | net {r['net_r']:+.2f}R"
        )
    lines.append("<i>Past results do not promise future results.</i>")
    send_tg_message("\n".join(lines))


def send_why():
    sync_broker_account_and_positions()
    avail, mode = get_risk_budget()
    lines = ["<b>SCANNER DIAGNOSTIC</b>"]
    for pk, info in ASSETS.items():
        df5, d15, d1h, spot, feed = get_market_data(pk)
        if df5 is None:
            lines.append(f"{esc(info['mt5_name'])}: data error")
            continue
        sig, reason = build_signal(pk, df5, d15, d1h, spot)
        lines.append(f"<b>{esc(info['mt5_name'])}</b> <code>{price_str(spot, info['decimals'])}</code> "
                     f"({esc(feed)}) - {esc(reason)}")
    lines.append(f"Risk: {esc(mode)} | <code>${avail:,.0f}</code>")
    send_tg_message("\n".join(lines))


def flush_old_updates():
    global last_update_id
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        r = TELEGRAM_SESSION.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                                 params={"timeout": 0}, timeout=2.5).json()
        if r.get("ok") and r.get("result"):
            last_update_id = r["result"][-1]["update_id"]
    except Exception:
        pass


def send_help():
    send_tg_message(
        "<b>COMMANDS</b>\n"
        "/status - equity, trades today, risk, scan state\n"
        "/why - why each pair is not trading\n"
        "/stats - win rate, profit factor, average R\n"
        "/backtest - rules test with costs\n"
        "/gold - gold chart + live signal\n"
        "/btc - BTC chart + live signal\n"
        "/pause - stop new entries\n"
        "/resume - start new entries\n"
        "/closeall - close every open position\n"
        "/reset - re-sync with the broker"
    )


def close_all_positions():
    total = len(open_trades)
    closed = 0
    for tr in list(open_trades):
        if mt_emergency_close_position(tr.get("mt_position_id")):
            closed += 1
    send_tg_message(f"Closed <b>{closed}/{total}</b> positions.")


def check_commands():
    global last_update_id, paused
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return
    try:
        r = TELEGRAM_SESSION.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                                 params={"offset": last_update_id + 1, "timeout": 0}, timeout=2.5).json()
        if not r.get("ok"):
            return
        for upd in r.get("result", []):
            last_update_id = upd["update_id"]
            msg = upd.get("message", {})
            if str(msg.get("chat", {}).get("id", "")) != str(CHAT_ID):
                continue
            txt = msg.get("text", "").strip().lower()
            if txt in ("/status", "status", "/start", "start"):
                send_status()
            elif txt in ("/why", "why", "/scan", "scan"):
                send_why()
            elif txt in ("/stats", "stats"):
                send_stats()
            elif txt in ("/backtest", "backtest"):
                send_backtest()
            elif txt in ("/reset", "reset"):
                sync_broker_account_and_positions(startup=True)
                send_tg_message(f"Re-synced. Equity ${broker_equity:,.0f} | Open {len(open_trades)}")
            elif txt in ("/help", "help", "/commands"):
                send_help()
            elif txt in ("/pause", "pause"):
                paused = True
                send_tg_message("PAUSED. No new entries. Open trades still managed. Use /resume.")
            elif txt in ("/resume", "resume"):
                paused = False
                send_tg_message("RESUMED. New entries are on.")
            elif txt in ("/closeall", "closeall", "/close"):
                close_all_positions()
            else:
                for pk, info in ASSETS.items():
                    if txt in info["cmd_keys"]:
                        df5, d15, d1h, spot, feed = get_market_data(pk)
                        if df5 is None:
                            send_tg_message("Data error")
                            break
                        sig, reason = build_signal(pk, df5, d15, d1h, spot)
                        send_tg_photo(
                            f"<b>{esc(info['mt5_name'])}</b> {price_str(spot, info['decimals'])}\n"
                            f"{esc(reason)}", generate_chart(pk, df5, spot, sig))
                        break
    except Exception:
        pass


# =====================================================================
# 13. MAIN SCAN LOOP
# =====================================================================
def scan_markets():
    global current_day_utc, trades_today, losses_today, day_start_equity, daily_r

    now_u = utc_now()
    if now_u.date() != current_day_utc:
        current_day_utc  = now_u.date()
        trades_today     = 0
        losses_today     = 0
        daily_r          = 0.0
        day_start_equity = broker_balance

    ok = sync_broker_account_and_positions()
    if paused:
        for pk in ASSETS:
            last_skip_reason[pk] = "PAUSED (/resume to start)"
        return
    if sync_fail_count >= 3:
        for pk in ASSETS:
            last_skip_reason[pk] = "Account sync failed 3x - trading paused"
        return
    if not ok:
        return

    news_ok, news_reason = is_usd_news_clear()

    for pair_key, info in ASSETS.items():
        check_commands()

        sess = get_session_info(info["is_crypto"])
        if not sess["active"]:
            last_skip_reason[pair_key] = sess["name"]
            continue
        if sess["minutes_in"] < SESSION_OPEN_WAIT_MIN:
            last_skip_reason[pair_key] = "Wait: first 5 min of session"
            continue

        df5, d15, d1h, spot, feed = get_market_data(pair_key)
        if df5 is None:
            last_skip_reason[pair_key] = "Data feed error"
            continue

        manage_open_trades(pair_key, df5, spot, info["decimals"])

        if not news_ok:
            last_skip_reason[pair_key] = f"News block: {news_reason}"
            continue

        avail, risk_label = get_risk_budget()
        if avail <= 0:
            last_skip_reason[pair_key] = risk_label
            continue

        if any(t["pair_key"] == pair_key for t in open_trades):
            last_skip_reason[pair_key] = "Position already open"
            continue
        if utc_now() < pair_cooldown_until[pair_key]:
            mins = int((pair_cooldown_until[pair_key] - utc_now()).total_seconds() // 60)
            last_skip_reason[pair_key] = f"Cooldown {mins}m"
            continue

        closed_ts = df5.index[-1]
        if last_signal_candle[pair_key] == closed_ts:
            continue

        sig, reason = build_signal(pair_key, df5, d15, d1h, spot)
        last_skip_reason[pair_key] = reason
        if not sig:
            continue

        last_signal_candle[pair_key] = closed_ts
        ex = mt_open_market_order(pair_key, sig["direction"], sig["entry"],
                                  sig["sl_dist"], sig["tp_dist"], avail,
                                  dec=info["decimals"], comment=f"bot {sig['score']}")
        if not ex["ok"]:
            pair_cooldown_until[pair_key] = utc_now() + timedelta(minutes=5)
            send_tg_message(f"{esc(info['mt5_name'])} setup found but not filled: {esc(ex['status'])}")
            continue

        rec = {
            "pair_key": pair_key, "mt5_name": info["mt5_name"],
            "broker_symbol": info["broker_symbol"],
            "mt_position_id": ex["ticket"]["position_id"],
            "direction": sig["direction"], "setup_source": sig["setup_source"],
            "score": sig["score"],
            "entry": ex["entry"], "sl": ex["sl"], "tp2": ex["tp"],
            "sl_dist": round(abs(ex["entry"] - ex["sl"]), info["decimals"]),
            "initial_sl_dist": round(abs(ex["entry"] - ex["sl"]), info["decimals"]),
            "tp_dist": round(abs(ex["tp"] - ex["entry"]), info["decimals"]),
            "lot": ex["lot"], "risk_usd": ex["risk"], "planned_risk": ex["risk"],
            "reward_usd": round(abs(ex["tp"] - ex["entry"]) * ex["lot"] * info["contract_size"], 2),
            "tp_reason": sig["tp_reason"], "trail_stage": 0, "be_locked": False
        }
        open_trades.append(rec)
        trades_today += 1
        save_local_state()

        send_tg_photo(
            format_signal_caption(pair_key, df5, spot, sig, ex, risk_label),
            generate_chart(pair_key, df5, spot, sig))
        break  # one new trade per scan pass


if __name__ == "__main__":
    print("Starting fixed forex bot...", flush=True)
    flush_old_updates()
    load_local_state()
    sync_broker_account_and_positions(startup=True)

    acct = mt_check_account()
    avail, rmode = get_risk_budget()
    send_tg_message(
        f"<b>BOT STARTED</b>\n"
        f"Broker: {esc(acct['status'])}\n"
        f"Pairs: {', '.join(ASSETS.keys())}\n"
        f"Risk: {RISK_PCT_PER_TRADE*100:.2f}% per trade | max {MAX_TRADES_PER_DAY} trades/day | "
        f"stop after {MAX_LOSSES_PER_DAY} losses\n"
        f"Equity: ${broker_equity:,.0f} | Budget: ${avail:,.0f} ({esc(rmode)})\n"
        f"Commands: /status /why /stats /backtest /gold /btc /pause /resume /closeall /help"
    )

    start_ts  = time.time()
    last_scan = 0.0
    is_ci     = os.getenv("GITHUB_ACTIONS", "").lower() == "true"
    max_run   = 20400 if is_ci else 999999999

    while time.time() - start_ts < max_run:
        try:
            check_commands()
            if time.time() - last_scan >= 30:
                scan_markets()
                last_scan = time.time()
            time.sleep(0.5)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"Loop error: {e}", flush=True)
            time.sleep(5)

