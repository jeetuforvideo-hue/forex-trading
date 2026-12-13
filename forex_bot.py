"""5K signal scanner and historical replay for XAU/USD and BTC/USD.
Python 3.10+ | python -m pip install numpy pandas requests matplotlib tzdata reportlab
No package installs, service calls or orders on import. See --help.
"""
import argparse, hashlib, base64, zlib, zipfile, textwrap, threading
from collections import Counter
from decimal import Decimal
from pathlib import Path
import os
import io
import re
import csv
import math
import json
import html
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
try:
    import requests
except ImportError:
    requests = None
try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patches as mpatches
except ImportError:
    plt = None
HTTP_SESSION = requests.Session() if requests else None
TELEGRAM_SESSION = requests.Session() if requests else None
EXECUTOR = ThreadPoolExecutor(max_workers=5)
def load_settings():
    # Optional plain KEY=value file next to this script. Never execute file contents.
    path=Path(__file__).with_name("signals.env")
    if not path.is_file():return
    allowed={"BOT_TOKEN","CHAT_ID","TWELVEDATA_API_KEY","FEED","MT5_PATH","MT5_SERVER","MT5_LOGIN","MAX_DAILY_LOSSES","BOT_STATE_PATH",
             "FIRM_DAILY_PCT","FIRM_TZ","FIRM_RESET","SYMBOLS","SIGNAL_PROFILE","TRAIL_MODE",
             "XAUUSD_SYMBOL","BTCUSD_SYMBOL","XAU_FEE_PER_LOT","BTC_FEE_RATE"}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key,sep,value=line.partition("=")
        if sep and key.strip() in allowed and value.strip():
            os.environ.setdefault(key.strip(),value.strip().strip("\"'"))
load_settings()

BOT_TOKEN          = os.getenv("BOT_TOKEN") or "YOUR_TELEGRAM_BOT_TOKEN"
CHAT_ID            = os.getenv("CHAT_ID") or ""
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY") or ""  # Optional free key
# User-defined fixed caps. Never scale these up with profits or an inherited $100k env.
STARTING_CAPITAL_USD = 5000.0
DAILY_STOP_LOSS_USD = 200.0
OVERALL_MAX_LOSS_USD = 500.0
DAILY_HARD_LOCK_USD, OVERALL_HARD_LOCK = 120.0, 400.0
BASE_RISK_USD, DEFENSE_RISK_USD = 20.0, 12.0
HARD_MAX_RISK_USD, MAX_CONCURRENT_RISK_USD = 20.0, 40.0
MAX_TRADES_PER_DAY, MAX_LOSSES_PER_DAY = 4, int(os.getenv("MAX_DAILY_LOSSES","4"))
if MAX_LOSSES_PER_DAY not in (2,4): raise ValueError("Use 2 or 4 for MAX_DAILY_LOSSES")
MIN_RR_RATIO, TARGET_RR_RATIO, MAX_RR_CAP = 1.60, 1.90, 3.50
TRAIL_MODE=os.getenv("TRAIL_MODE","early")
if TRAIL_MODE not in ("early","classic"):raise ValueError("TRAIL_MODE early or classic")
TRAIL_BE_TRIGGER_R, TRAIL_BE_LOCK_R = (1.0,0.25) if TRAIL_MODE=="early" else (1.35,0.12)
TRAIL_MID_TRIGGER_R, TRAIL_MID_LOCK_R = 1.85, 0.95
TRAIL_RUN_TRIGGER_R, TRAIL_RUN_FLOOR_R = 2.25, 1.50
RESET_ZONE = ZoneInfo(os.getenv("FIRM_TZ") or "Europe/Athens")
RESET_CLOCK = datetime.strptime(os.getenv("FIRM_RESET") or "00:00", "%H:%M").time()
# Signal-only. No order, SL modification or account write endpoints.
AUTO_TRADE_ENABLED = False
MODE = "TELEGRAM / PAPER"
DAILY_RULE = float(os.getenv("FIRM_DAILY_PCT","3"))/100
if not 0 < DAILY_RULE <= .05: raise ValueError("Invalid FIRM_DAILY_PCT")
GOLD_FEE = float(os.getenv("XAU_FEE_PER_LOT","5"))
BTC_FEE_RATE = float(os.getenv("BTC_FEE_RATE","0.0004"))
if not (0<=GOLD_FEE<1000 and 0<=BTC_FEE_RATE<.1): raise ValueError("Invalid costs")
FIVE = pd.Timedelta(minutes=5)
DAY = pd.Timedelta(days=1)
MIN_BARS, WINDOW = 240, 720
news_cache = {"ts": 0.0, "events": []}
ohlc_cache = {}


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
        "contract_size": 100.0,      # Model default: 1.00 XAUUSD lot = $100 per $1.00 move
        "spread_cost": 0.35,
        "slip_cushion": 0.45,
        "comm_per_lot": GOLD_FEE,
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
        "contract_size": 1.0,        # Model default: 1.00 BTCUSD lot = $1 per $1.00 move
        "spread_cost": 25.00,
        "slip_cushion": 35.00,
        "comm_per_lot": 0.,  # Recalculated at entry
        "min_sl_dist": 400.00,
        "max_sl_dist": 1800.00,      # Realistic structural room for BTC volatility
        "min_sl_atr_mult": 2.00,
        "sl_atr_buf": 0.50,
        "min_tp_dist": 800.00,
        "max_reachable_tp": 4500.00,
        "min_lot": 0.01,
        "max_lot": 0.01,  # Maximum quantity in the standard one-BTC contract model
        "is_crypto": True
    }
}

def firm_day(dt):
    z = dt.astimezone(RESET_ZONE)
    d = z.date() - timedelta(days=int(z.time() < RESET_CLOCK))
    return datetime.combine(d, RESET_CLOCK, tzinfo=RESET_ZONE).astimezone(timezone.utc)

def daily_limit(anchor):
    return min(DAILY_STOP_LOSS_USD, round(anchor*DAILY_RULE,2))

def daily_stop(anchor):
    return min(DAILY_HARD_LOCK_USD,.8*daily_limit(anchor))

def opening_book():
    return dict(balance=5000., equity=5000., anchor=5000., day="", count=0, losses=0,
                positions={}, cooldown={}, seen={}, pending={}, daily_lock=False, total_lock=False)

def roll_day(b, now):
    day = firm_day(now).isoformat()
    if b["day"] != day:
        b.update(day=day, anchor=max(b["equity"],b["balance"]), losses=0,
                 count=0, daily_lock=False)

def risk_budget(b):
    bal, eq, start = b["balance"], b["equity"], b["anchor"]
    if not all(math.isfinite(x) and x>0 for x in (bal,eq,start)):
        return 0., "Invalid equity"
    # Stop budget uses the worse of marked equity and balance minus all stop risks.
    # Profitable open positions never finance another setup.
    exposure = sum(float(p["risk_usd"]) for p in b["positions"].values())
    conservative = min(eq, bal-exposure)
    if not math.isfinite(exposure) or exposure<0 or b.get("pending"):
        return 0., "Reconcile exposure or pending order"
    if min(bal,eq) <= start-daily_stop(start):
        b["daily_lock"] = True
    if min(bal,eq) <= STARTING_CAPITAL_USD-OVERALL_HARD_LOCK:
        b["total_lock"] = True
    if b["total_lock"] or b["daily_lock"]:
        return 0., "Internal drawdown stop"
    if b["losses"] >= MAX_LOSSES_PER_DAY or b["count"] >= MAX_TRADES_PER_DAY:
        return 0., "Daily count limit"
    room = min(conservative-start+daily_stop(start),
               conservative-STARTING_CAPITAL_USD+OVERALL_HARD_LOCK,
               MAX_CONCURRENT_RISK_USD-exposure)
    if room < 1:
        return 0., "Insufficient buffer"
    reduced = b["losses"] > 0 or min(bal,eq) < start-20 or min(bal,eq) <= 4900
    budget = min(DEFENSE_RISK_USD if reduced else BASE_RISK_USD, HARD_MAX_RISK_USD, room)
    return math.floor(budget*100+1e-8)/100, ("Defense" if reduced else "Base")

def mt_floor_volume(vol, vmin=0.01, vmax=100.0, vstep=0.01):
    vals = [Decimal(str(v)) for v in (vol,vmin,vmax,vstep)]
    if not all(x.is_finite() and x>0 for x in vals):
        return None
    v,lo,hi,step=vals
    if hi<lo or v<lo:
        return None
    value=(min(v,hi)//step)*step
    return float(value) if value>=lo else None

def cost_model(info,entry):
    fee=BTC_FEE_RATE * entry * info["contract_size"] if info["is_crypto"] else GOLD_FEE
    return dict(info,comm_per_lot=fee)

def net_value(info, lot, points):
    return round(float(lot*(points*info["contract_size"]-info["comm_per_lot"])),2)

def stop_cost(info, lot, distance):
    # Entry is already on the correct side of spread. Reserve additional stop slippage.
    cost = lot*((distance+info["slip_cushion"])*info["contract_size"]+info["comm_per_lot"])
    return math.ceil(cost*100-1e-8)/100

def calc_lot_size_strict(pair_key, sl_dist, risk_budget_usd, spec=None, entry=None, model=None):
    if entry is None and ASSETS[pair_key]["is_crypto"]:
        return None,0.
    info = cost_model(model or ASSETS[pair_key],positive(entry if entry is not None else 1.))
    spec = spec or info
    if not all(math.isfinite(v) and v>0 for v in (sl_dist, risk_budget_usd)):
        return None,0.
    if not info["min_sl_dist"] <= sl_dist <= info["max_sl_dist"]:
        return None,0.
    budget = min(risk_budget_usd, HARD_MAX_RISK_USD)
    cost = stop_cost(info,1.,sl_dist)
    size = mt_floor_volume(budget/cost, spec["min_lot"], min(spec["max_lot"],info["max_lot"]),spec.get("step",.01))
    if size is None or stop_cost(info,size,sl_dist)>budget:
        return None,0.
    return size,stop_cost(info,size,sl_dist)


def number(value):
    x=float(value)
    if not math.isfinite(x):
        raise ValueError("Non-finite number")
    return x

def positive(value):
    x=number(value)
    if x<=0: raise ValueError("Non-positive value")
    return x

def utc_now():
    return datetime.now(timezone.utc)

def ist_now():
    return utc_now().astimezone(IST)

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

def is_gold_market_open(at_utc=None):
    # Gold spot/CFD follows NY session: closes Friday 17:00 NY, opens Sunday 18:00 NY
    ny = to_ny(at_utc or utc_now())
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

    if (not is_crypto) and (not is_gold_market_open(at_utc)):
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
    if (now_ts - news_cache["ts"]) > 1800 :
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

    if not news_cache["ts"] or not news_cache["events"] or now_ts-news_cache["ts"] > 3600:
        return False, "USD calendar unavailable"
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
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r = TELEGRAM_SESSION.post(url, json={"chat_id": target_chat_id, "text": text, "parse_mode": "HTML"}, timeout=6)
        if r.status_code == 200 and r.json().get("ok"):
            return True
        if r.status_code==400:
            retry=TELEGRAM_SESSION.post(url, json={"chat_id": target_chat_id, "text": strip_html_tags(text)}, timeout=6)
            if retry.status_code==200 and retry.json().get("ok"):
                return True
        print("Telegram message rejected:",r.status_code,flush=True)
        return False
    except Exception as e:
        print(f"TG Message Error: {type(e).__name__}", flush=True)
        return False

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
        print(f"TG Photo Error: {type(e).__name__}", flush=True)
        send_tg_message(caption_html, target_chat_id)

def fmt(val, dec=2):
    return "N/A" if val is None else f"{float(val):,.{dec}f}"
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
    cols = ["Open", "High", "Low", "Close", "Volume"]
    if not isinstance(df.index, pd.DatetimeIndex) or df.index.hasnans:
        return None
    ok = (np.isfinite(df[cols]).all(axis=1) & (df["Low"] > 0) & (df["Volume"] >= 0)
          & (df["High"] >= df[["Open","Low","Close"]].max(axis=1))
          & (df["Low"] <= df[["Open","High","Close"]].min(axis=1)))
    df = df[ok]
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



IST=ZoneInfo("Asia/Kolkata")
GOLD,BTC=tuple(ASSETS)
# The retest family shares one entry rule. Distances are multiples of initial stop risk.
RETEST_MODES=("retest","retest2")
EXIT_RULES={
    "retest":(1.50,.50,.20), "retest2":(2.,.75,.25),
    "range":(1.50,.65,.25)}
PROFILE=os.getenv("SIGNAL_PROFILE","duo").lower()
FEED=os.getenv("FEED","mt5").lower()
if PROFILE not in ("duo","balanced","core","retest","retest2") or FEED not in ("mt5","proxy"):
    raise ValueError("Use FEED mt5 or proxy and SIGNAL_PROFILE duo, core, balanced, retest or retest2")
ACTIVE=tuple(k for k,v in ASSETS.items() if v["mt5_name"] in os.getenv("SYMBOLS","XAUUSD,BTCUSD").upper().replace(" ","").split(","))
if not ACTIVE:raise ValueError("Use SYMBOLS=XAUUSD,BTCUSD")
SYMBOL={k:os.getenv(v["mt5_name"]+"_SYMBOL") or v["mt5_name"] for k,v in ASSETS.items()}
MT=None
identity=None
reasons={k:"First scan pending" for k in ACTIVE}
recent={}
report_job=None
chart_lock=threading.Lock()
def read_error(e):
    if not isinstance(e,(RuntimeError,ValueError)):return type(e).__name__
    msg=str(e)[:180]
    for secret in (BOT_TOKEN,TWELVEDATA_API_KEY,os.getenv("MT5_LOGIN"),os.getenv("STATE_KEY"),os.getenv("GH_TOKEN")):
        if secret:msg=msg.replace(secret,"[redacted]")
    return msg

def terminal():
    global MT,identity
    if FEED!="mt5":raise ValueError("MT5 history requires FEED=mt5 on a Windows terminal")
    if not os.getenv("MT5_SERVER") or not os.getenv("MT5_LOGIN"):
        raise ValueError("Set MT5_SERVER and MT5_LOGIN privately to verify the terminal. No password.")
    if MT is None:
        import MetaTrader5 as mt
        path=os.getenv("MT5_PATH")
        if not (mt.initialize(path) if path else mt.initialize()):
            raise RuntimeError("MT5 did not connect. Open the terminal on this Windows desktop.")
        MT=mt
    a=MT.account_info()
    status=MT.terminal_info()
    if not a or not status or not status.connected:raise RuntimeError("MT5 terminal offline")
    if a.currency!="USD" or a.server!=os.environ["MT5_SERVER"] or str(a.login)!=os.environ["MT5_LOGIN"]:
        raise RuntimeError("MT5 login, server or USD currency mismatch. Signals paused.")
    identity=hashlib.sha256(f"{a.server}/{a.login}".encode()).hexdigest()
    return MT

def init_specs():
    mt=terminal()
    for pk in ACTIVE:
        name=SYMBOL[pk]
        si=mt.symbol_info(name)
        if not si or not si.visible:raise ValueError("Show "+name+" in Market Watch and verify symbol suffix.")
        if si.currency_profit!="USD" or si.currency_base!=pk[:3]:
            raise ValueError("Check the base and profit currencies of "+name)
        if getattr(si,'chart_mode',0)!=getattr(mt,'SYMBOL_CHART_MODE_BID',0):
            raise ValueError("This build requires Bid bars for "+name)
        size=positive(si.trade_contract_size)
        tick=positive(si.trade_tick_size)
        value=positive(si.trade_tick_value_loss)
        if abs(value/(tick*size)-1)>.02 or abs(round(.01/tick)*tick-.01)>.000001:
            raise ValueError("Non-linear or incompatible tick value for "+name)
        ASSETS[pk].update(contract_size=size,min_lot=positive(si.volume_min),
            max_lot=min(positive(si.volume_max),.01/size if pk==BTC else ASSETS[pk]["max_lot"]),step=positive(si.volume_step),
            broker_min_stop=si.trade_stops_level*si.point,digits=int(si.digits))

def mt_bars(pk,bucket,days=None):
    api=terminal()
    if days:
        rates=api.copy_rates_range(SYMBOL[pk],api.TIMEFRAME_M5,
              (bucket-pd.Timedelta(days=days+5)).to_pydatetime(),(bucket-FIVE).to_pydatetime())
    else:
        rates=api.copy_rates_from_pos(SYMBOL[pk],api.TIMEFRAME_M5,0,1200)
    if rates is None or len(rates)<=MIN_BARS:raise ValueError("Load more M5 bars in MT5 for "+SYMBOL[pk])
    df=pd.DataFrame(rates)
    df.index=pd.to_datetime(df.time,unit="s",utc=True)
    df=df.rename(columns={"open":"Open","high":"High","low":"Low","close":"Close","tick_volume":"Volume"})
    df=df.loc[df.index<bucket]
    out=sanitize_df(df,MIN_BARS)
    if out is None or len(out)!=len(df) or not out.index.floor("5min").equals(out.index):
        raise ValueError("Malformed MT5 history")
    return out

def kraken():
    r=HTTP_SESSION.get("https://api.kraken.com/0/public/OHLC",params={"pair":"XBTUSD","interval":5},timeout=7)
    r.raise_for_status()
    raw=r.json()
    if raw.get("error"):raise RuntimeError("Kraken returned an error")
    df=pd.DataFrame(raw["result"]["XXBTZUSD"],columns=["t","Open","High","Low","Close","vwap","Volume","n"])
    df.index=pd.to_datetime(df.t,unit="s",utc=True)
    return sanitize_df(df,MIN_BARS)

def get_market(pk,now):
    bucket=pd.Timestamp(now).floor("5min")
    cached=ohlc_cache.get(pk)
    if cached and cached[0]==bucket:
        df,mid,spread,src,_=cached[1]
        if FEED=="proxy":return cached[1]
    elif FEED=="mt5":
        df=mt_bars(pk,bucket)
        src="MT5 Bid / "+SYMBOL[pk]+" / "+os.getenv("MT5_SERVER","")
    else:
        if pk==GOLD and not TWELVEDATA_API_KEY:raise RuntimeError("Missing TWELVEDATA_API_KEY for Gold")
        df=kraken() if pk==BTC else fetch_twelvedata_tf("XAU/USD","5min",750,MIN_BARS)
        src="Kraken BTC/USD proxy" if pk==BTC else "Twelve Data XAU/USD proxy"
        if df is None or df.empty or df.index[-1]>bucket:raise RuntimeError("Proxy feed unavailable or bad clock")
        mid=float(df.Close.iloc[-1])
        spread=ASSETS[pk]["spread_cost"]
        df=df.loc[df.index<bucket].copy()
    if len(df)<MIN_BARS or df.index[-1]+FIVE!=bucket:
        raise RuntimeError("Missing latest closed M5 bar. No replacement feed.")
    if FEED=="mt5":
        tick=terminal().symbol_info_tick(SYMBOL[pk])
        if not tick or not -5<=time.time()-tick.time<=45:raise RuntimeError("Stale MT5 tick or machine clock mismatch")
        bid,ask=positive(tick.bid),positive(tick.ask)
        if ask<bid:raise RuntimeError("Inverted quote")
        mid,spread=(bid+ask)/2,ask-bid
    data=(df,mid,spread,src,ASSETS[pk])
    ohlc_cache[pk]=(bucket,data)
    return data

def market_snapshot(pk,market):
    df,mid,sp,src,spec=market
    snap=build_snapshot(pk,frames(df),df.index[-1]+FIVE,mid,src,sp,PROFILE)
    if not snap:raise ValueError("Need more complete M5, M15 and H1 bars")
    snap["spec"]=spec
    return snap

def replay_job(data,start,until,source,bid,profile=PROFILE):
    try:
        result,rows=replay(data,profile,start,until,source,bid)
        summary=(f"{profile} | {source} | {result['first_utc'][:10]} to {result['last_utc'][:10]} UTC\n"
                 f"{result['trades']} signals, {result['closed']} closed. Net wins {result['win_pct']}%. "
                 f"4 signals on {result['days_with_four']}/{result['days']} days. Mean {result['per_day']}.\n"
                 f"Closed USD {result['closed_net']:+.2f} | end mark {result['open_mark']:+.2f} | "
                 f"DD {result['max_drawdown_usd']:.2f}. Model fills, assumed costs. No news filter or swaps.")
        for k,v in result["by_market"].items():
            summary+=f"\n{k} | {v['wins']}/{v['closed']} profitable | {v['win_pct']}% | USD {v['net']:+.2f}"
        summary+="\nBoth above 50% on closed trades? "+("Yes" if result["both_above_50"] else "No or insufficient data")
        summary+=f". Both net positive? {result['both_profitable']}. PF {result['profit_factor']}. No automatic activation."
        send_file("M5_replay.zip",simulation_zip(result,rows),"application/zip",summary)
    except Exception as e:send_tg_message("Replay failed. "+esc(read_error(e)))

def simulation_zip(m,rows):
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as z:
        z.writestr("trades.csv",csv_bytes(rows))
        z.writestr("daily.csv",csv_bytes([dict(day=d,signals=n) for d,n in m["daily"].items()]))
        z.writestr("summary.json",json.dumps(m,indent=2,default=float))
        z.writestr("assumptions.txt","M5 bar model. END_MARK is unresolved. No swaps, news filter or delivery latency. "
            "Stop first if both touched. Drawdown from marked closes. Days use "+str(RESET_ZONE)+" "+str(RESET_CLOCK)+
            ". Spread, commissions and slippage are modeled. No real orders.\n"+json.dumps(m["costs"],indent=2)+
            f"\nGold fee {GOLD_FEE} USD/lot. BTC notional fee rate {BTC_FEE_RATE}. {MAX_LOSSES_PER_DAY} losses stop. Profile {m.get('profile',PROFILE)}.")
    buf.seek(0)
    return buf

def comparison(data,start,until,source,bid):
    """Four independent books. Never tune or switch the active signal profile."""
    if set(data)!={GOLD,BTC}:raise ValueError("Need Gold and BTC together")
    buf=io.BytesIO()
    lines=[f"{source} | paper only | spread + slippage x1 / x1.5"]
    table=[]
    with zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as z:
        for profile in RETEST_MODES:
            for scale in (1.,1.5):
                m,rows=replay(data,profile,start,until,source,bid,cost_factor=scale)
                key=profile+("_normal" if scale==1 else "_higher_costs")
                lines.append(f"{key} | {m['wins']}/{m['closed']} profitable | net {m['net_usd']:+.2f} | DD {m['max_drawdown_usd']:.2f}")
                line=dict(case=key,**{k:m[k] for k in ("closed","wins","win_pct","closed_net","open_mark","net_usd","profit_factor",
                    "avg_win","avg_loss","expectancy_usd","max_drawdown_usd","days","days_with_four","per_day","both_above_50","both_profitable","sample_met")})
                parts=[]
                for pk in (GOLD,BTC):
                    asset=m["by_market"][pk]
                    parts.append(f"{pk[:3]} {asset['win_pct']}% USD {asset['net']:+.2f}")
                    line.update({pk[:3]+"_"+k:v for k,v in asset.items()})
                lines.append(" / ".join(parts))
                table.append(line)
                with zipfile.ZipFile(simulation_zip(m,rows)) as part:
                    for file in part.namelist():z.writestr(key+"/"+file,part.read(file))
        z.writestr("comparison.csv",csv_bytes(table))
        z.writestr("Readme.txt","A sample meets the requested numbers only if both markets exceed 50% net wins and both have positive closed P/L, with combined marked P/L positive. "
            "Open marks are excluded from accuracy. This is descriptive only. No test of future performance. Review coverage and costs. "
            "Target, first trigger and gross stop lock are in initial risk units. Retest2 has another stop lock at 1.85R. "
            "The four scenarios use separate USD 5000 books and the same candle history.")
    lines.append("Paper only. Net includes end marks. See comparison.csv. No settings changed.")
    buf.seek(0)
    return buf,"\n".join(lines)

def compare_job(data,start,until,source,bid):
    try:
        buf,caption=comparison(data,start,until,source,bid)
        send_file("Compare_M5.zip",buf,"application/zip",caption)
    except Exception as e:send_tg_message("Comparison failed. "+esc(read_error(e)))


def backtest(args,compare=False):
    global report_job
    if report_job and not report_job.done():raise ValueError("One export or replay is already running")
    days=int(args[0]) if args else (60 if FEED=="mt5" else 1)
    if compare and (len(args)>1 or set(ACTIVE)!={GOLD,BTC}):raise ValueError("Use /compare 65 with both symbols active")
    profile=args[1].lower() if len(args)>1 else PROFILE
    if len(args)>2 or profile not in ("duo","core","balanced","range","retest","retest2"):raise ValueError("Use /backtest 65 retest or /backtest 65 duo")
    if not 1<=days<=180:raise ValueError("Use 1 to 180 days")
    now=pd.Timestamp(utc_now()).floor("5min")
    start=now-pd.Timedelta(days=days)
    if FEED=="mt5":
        ds={pk:mt_bars(pk,now,days) for pk in ACTIVE}
        src="MT5 M5 / model costs"
    else:
        ds={pk:ohlc_cache[pk][1][0].copy() for pk in ACTIVE if pk in ohlc_cache}
        if days>1 or len(ds)!=len(ACTIVE):
            raise ValueError("Proxy has limited history. Use /backtest 1 with both feeds online. For long tests use MT5 or CLI CSV.")
        src="Proxy M5 / short sample"
    for k,f in ds.items():
        if len(f)<=MIN_BARS or f.index[MIN_BARS]>start+pd.Timedelta(days=3 if k==GOLD else 0) or f.index[-1]<now-pd.Timedelta(days=3 if k==GOLD else 1):
            raise ValueError("Short or stale history for "+k+". Load more M5 bars and check Max bars in chart.")
    send_tg_message("Paper replay started. ZIP will show the actual coverage and daily counts.")
    if compare:report_job=EXECUTOR.submit(compare_job,ds,start,now,src,FEED=="mt5")
    else:report_job=EXECUTOR.submit(replay_job,ds,start,now,src,FEED=="mt5",profile)

def aggregate(df, mins):
    # All indices are bar OPEN timestamps. Only complete aligned groups are eligible.
    group=df.resample(f"{mins}min",label="left",closed="left")
    out=group.agg({"Open":"first","High":"max","Low":"min","Close":"last","Volume":"sum"})
    return out[group.size()==mins//5].dropna()

def frames(df):
    return df,aggregate(df,15),aggregate(df,60)

def build_snapshot(pair, data, end, entry_mid, source, spread=None, profile="core"):
    f,m,h=data
    i=f.index.searchsorted(end, side="left")
    f=f.iloc[max(0,i-WINDOW):i]
    if len(f)<MIN_BARS or f.index[-1]+FIVE!=end or f.index[-4]+4*FIVE!=end:
        return None
    m=m.iloc[:m.index.searchsorted(end-pd.Timedelta(minutes=15),side="right")].tail(60)
    h=h.iloc[:h.index.searchsorted(end-pd.Timedelta(hours=1),side="right")].tail(54)
    if len(m)<25 or len(h)<16 or end-h.index[-1]>pd.Timedelta(hours=3):
        return None
    info=ASSETS[pair]
    dec=info["decimals"]
    cl=float(f["Close"].iloc[-1])
    smc=compute_master_smc(f,m,h,cl,dec)
    ict=compute_master_ict(f,m,cl,dec,info["is_crypto"],None,smc,at_utc=end.to_pydatetime())
    return dict(pair_key=pair, info=info, feed_src=source, spot=cl, entry_mid=entry_mid,
                spread=info["spread_cost"] if spread is None else spread,
                df_5m=f,df_15m=m,df_1h=h,amt=compute_amt_value_area(f,dec),smc=smc,
                ict=ict,atr_5m=max(compute_atr(f,14),info["min_sl_dist"]*.20),
                extra={"score":0},profile=profile)

def read_bars(file):
    # UTC when no explicit offset. Also accept MT5 <DATE> <TIME> tab-separated exports.
    df=pd.read_csv(file,sep=None,engine="python",encoding="utf-8-sig",header=None,dtype=str)
    names=[str(x).strip().lower().strip("<>") for x in df.iloc[0]]
    if "open" in names:
        df.columns=names
        df=df.iloc[1:].copy()
        if "date" in names and "time" in names:
            t=df["date"]+" "+df["time"]
        else:
            t=df[next(k for k in ("datetime","date","timestamp","time","open_time","open time") if k in names)]
        out=df[["open","high","low","close"]].copy()
        out["volume"]=df.get("volume",df.get("tickvol",df.get("vol",df.get("tick_volume",0.0))))
    else:
        t=df.iloc[:,0]
        out=df.iloc[:,1:5].copy()
        out["volume"]=df.iloc[:,5] if df.shape[1]>5 else 0.
    if str(t.iloc[0]).isdigit():
        idx=pd.to_datetime(pd.to_numeric(t),unit="ms" if int(t.iloc[0])>1e11 else "s",utc=True)
    else:
        idx=pd.to_datetime(t,utc=True)
    out.index=pd.DatetimeIndex(idx)
    out.columns=["Open","High","Low","Close","Volume"]
    data=sanitize_df(out,1)
    if data is None or len(data)!=len(out) or not data.index.floor("5min").equals(data.index) or not (data.index.to_series().diff()==FIVE).any():
        raise ValueError("Invalid M5 timestamps, duplicates or invalid OHLC values")
    return data


def compute_atr(df, period=14):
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

    sub_1h = df_1h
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
    intra_win = df_15m.tail(24)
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

    sub_5m = df_5m.tail(64)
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
        c_prev2 = float(sub_5m["Close"].iloc[-2])
        c_prev3 = float(sub_5m["Close"].iloc[-3])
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
    sub_15 = df_15m.tail(59)
    bull_obs, bear_obs, bull_breakers, bear_breakers = [], [], [], []
    arr = {k: sub_15[k].to_numpy() for k in ("Open", "High", "Low", "Close")}
    for i in range(2, len(sub_15) - 2):
        o, h, l, c = float(arr["Open"][i]), float(arr["High"][i]), float(arr["Low"][i]), float(arr["Close"][i])
        nxt_body    = float(arr["Close"][i + 1] - arr["Open"][i + 1])
        future_bars = {k: v[i+2:] for k, v in arr.items()}

        if c < o and nxt_body > (atr_15m * 0.65):
            broken  = any(future_bars["Close"] < l)
            touches = int((future_bars["Low"] <= h).sum())
            if (not broken) and touches <= 3 and spot >= l:
                bull_obs.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i], "after_ts": sub_15.index[i + 1]})
            elif broken and spot < l:
                bear_breakers.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i], "after_ts": sub_15.index[i+2+int(np.argmax(future_bars["Close"] < l))]})

        if c > o and (-nxt_body) > (atr_15m * 0.65):
            broken  = any(future_bars["Close"] > h)
            touches = int((future_bars["High"] >= l).sum())
            if (not broken) and touches <= 3 and spot <= h:
                bear_obs.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i], "after_ts": sub_15.index[i + 1]})
            elif broken and spot > h:
                bull_breakers.append({"top": round(h, dec), "bot": round(l, dec), "ts": sub_15.index[i], "after_ts": sub_15.index[i+2+int(np.argmax(future_bars["Close"] > h))]})

    # 5M Order Blocks (only consider OBs whose displacement bar already finished before the last 2 bars)
    bull_obs_5m, bear_obs_5m = [], []
    arr = {k: sub_5m[k].to_numpy() for k in ("Open", "High", "Low", "Close")}
    for i in range(2, len(sub_5m) - 3):
        o, h, l, c = float(arr["Open"][i]), float(arr["High"][i]), float(arr["Low"][i]), float(arr["Close"][i])
        nxt_body    = float(arr["Close"][i + 1] - arr["Open"][i + 1])
        future_bars = {k: v[i+2:] for k, v in arr.items()}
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
        post = rec4_5m[rec4_5m.index >= zone["after_ts"] + pd.Timedelta(minutes=15)]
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
        "bull_taps": [tapped_bull_obs, tapped_bull_bbs, tapped_bull_5m_obs],
        "bear_taps": [tapped_bear_obs, tapped_bear_bbs, tapped_bear_5m_obs],
        "tapped_bull_poi": tapped_bull_poi, "tapped_bear_poi": tapped_bear_poi,
        "tapped_bull_5m_ob": tapped_bull_5m_ob, "tapped_bear_5m_ob": tapped_bear_5m_ob,
        "eqh": eqh_lvl, "eql": eql_lvl,
        "sw15_above": round(sw15_above, dec) if sw15_above else None,
        "sw15_below": round(sw15_below, dec) if sw15_below else None
    }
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
    sub_5   = df_5m.tail(54)
    min_gap = atr_5m * 0.22
    bull_fvgs, bear_fvgs, bull_ifvgs, bear_ifvgs = [], [], [], []
    last_sub_idx = len(sub_5) - 1

    arr = {k: sub_5[k].to_numpy() for k in ("Open", "High", "Low", "Close")}
    for i in range(2, len(sub_5)):
        h_p2, l_p2 = float(arr["High"][i - 2]), float(arr["Low"][i - 2])
        h_c, l_c   = float(arr["High"][i]), float(arr["Low"][i])
        after = arr["Close"][i+1:]
        bars_ago   = last_sub_idx - i

        if (l_c - h_p2) >= min_gap:
            gb, gt = round(h_p2, dec), round(l_c, dec)
            gce = round((gb + gt) / 2.0, dec)
            inv_mask = (after < gb) 
            if not np.any(inv_mask):
                if spot >= gb:
                    bull_fvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago, "sub_idx": i})
            elif spot <= gt:
                inv_idx = i + 1 + int(np.where(inv_mask)[0][0])
                bear_ifvgs.append({"bot": gb, "top": gt, "ce": gce, "bars_ago": bars_ago, "inv_bars_ago": last_sub_idx - inv_idx})

        if (l_p2 - h_c) >= min_gap:
            gb, gt = round(h_c, dec), round(l_p2, dec)
            gce = round((gb + gt) / 2.0, dec)
            inv_mask = (after > gt) 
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

    recent_6 = df_5m.tail(6)
    rec_hi, rec_lo, rec_cl = float(recent_6["High"].max()), float(recent_6["Low"].min()), float(recent_6["Close"].iloc[-1])

    sweep_event, sweep_bias = "None", 0
    for name, lvl in ssl_pools:
        if rec_lo < lvl and rec_cl > lvl:
            sweep_event, sweep_bias = f"🟢 SSL Turtle Soup ({name} @ {fmt(lvl, dec)})", +1
            break
    for name, lvl in bsl_pools:
        if rec_hi > lvl and rec_cl < lvl:
            if sweep_bias == 1:
                sweep_event, sweep_bias = "Mixed sweep", 0
            else:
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
        "smt": smt_data or {"status": "Off", "bias": 0}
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
    last3    = df_5m.tail(3)
    c_prev   = df_5m.iloc[-1]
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
def build_competition_trade_plan(snap, direction, entry, risk_budget_usd):
    info   = snap["info"]
    dec    = info["decimals"]
    atr_5m = snap["atr_5m"]
    df_5m  = snap["df_5m"]
    amt    = snap["amt"]
    smc    = snap["smc"]
    ict    = snap["ict"]

    balanced = snap.get("profile","core") == "balanced"
    min_rr = MIN_RR_RATIO if balanced else 1.8
    aim_rr = TARGET_RR_RATIO if balanced else 2.3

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

    # Structure candidates from closed candles.
    if direction == "BUY":
        if smc["bull_ob"] and smc["bull_ob"]["bot"] < entry:
            _add_sl(smc["bull_ob"]["bot"], "Behind 15M Bull OB", 1, max_sl_cap * 0.95)
        if smc["bull_ob_5m"] and smc["bull_ob_5m"]["bot"] < entry:
            _add_sl(smc["bull_ob_5m"]["bot"], "Behind 5M Bull OB", 1, max_sl_cap * 0.95)
        _add_sl(float(df_5m.tail(8)["Low"].min()), "Behind 40M Swing Low", 2)
        _add_sl(float(df_5m.tail(5)["Low"].min()), "Behind 25M Swing Low", 3)
    else:
        if smc["bear_ob"] and smc["bear_ob"]["top"] > entry:
            _add_sl(smc["bear_ob"]["top"], "Behind 15M Bear OB", 1, max_sl_cap * 0.95)
        if smc["bear_ob_5m"] and smc["bear_ob_5m"]["top"] > entry:
            _add_sl(smc["bear_ob_5m"]["top"], "Behind 5M Bear OB", 1, max_sl_cap * 0.95)
        _add_sl(float(df_5m.tail(8)["High"].max()), "Behind 40M Swing High", 2)
        _add_sl(float(df_5m.tail(5)["High"].max()), "Behind 25M Swing High", 3)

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
        req_min_tp = max(info["min_tp_dist"], round(cand_sl_dist * min_rr, dec))
        max_tp_cap = min(info["max_reachable_tp"], round(cand_sl_dist * MAX_RR_CAP, dec))

        if req_min_tp > info["max_reachable_tp"]:
            last_reject_msg = f"SL ({fmt(cand_sl_dist, dec)}) ke liye minimum TP reach cap se bahar hai"
            continue

        wall_block = None
        for w_name, w_lvl in major_walls:
            if w_lvl is None:
                continue
            dist_to_wall = (w_lvl - entry) if direction == "BUY" else (entry - w_lvl)
            if balanced and dist_to_wall > 0:
                max_tp_cap = min(max_tp_cap, round(dist_to_wall-front_run,dec))
            if 0 < dist_to_wall < (cand_sl_dist * 1.00) or max_tp_cap < req_min_tp:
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
            ideal_dist = cand_sl_dist * aim_rr
            valid_targets.sort(key=lambda x: abs(x[0] - ideal_dist))
            selected_tp_dist, selected_tp_price, selected_tp_reason = valid_targets[0]
        else:
            selected_tp_dist   = round(min(max(cand_sl_dist * aim_rr, req_min_tp), max_tp_cap), dec)
            selected_tp_price  = round(entry + selected_tp_dist, dec) if direction == "BUY" else round(entry - selected_tp_dist, dec)
            selected_tp_reason = f"Asymmetric Runner Target ({aim_rr:.1f}R)"
        break

    if selected_sl_dist is None or selected_tp_dist is None:
        return None, last_reject_msg or "Safe SL + minimum target match nahi hua"

    actual_rr = round(selected_tp_dist / max(selected_sl_dist, 1e-9), 2)
    sl_price  = round(entry - selected_sl_dist, dec) if direction == "BUY" else round(entry + selected_sl_dist, dec)
    be_price  = round(entry + selected_sl_dist * TRAIL_BE_TRIGGER_R, dec) if direction == "BUY" else round(entry - selected_sl_dist * TRAIL_BE_TRIGGER_R, dec)

    lot, risk_usd = calc_lot_size_strict(snap["pair_key"], selected_sl_dist, risk_budget_usd, snap.get("spec"), entry)
    if lot is None:
        return None, f"Risk-capped lot limits ke bahar (SL {fmt(selected_sl_dist, dec)} pts)"

    reward_usd = net_value(cost_model(info,entry), lot, selected_tp_dist - info["slip_cushion"]/2)
    if reward_usd <= 0 or risk_usd <= 0:
        return None, "No net opportunity after costs"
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
        "reward_usd": reward_usd,
        "plan_log":dict(buffer=sl_buffer,floor=min_sl_floor,options=sl_options,rr_min=min_rr,aim=aim_rr,
                        front=front_run,candidates=valid_targets,walls=major_walls,cap=max_tp_cap,required=req_min_tp)
    }, "READY"
def evaluate_single(snap, risk_budget_usd, backtest_mode=False):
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
    balanced = snap.get("profile","core") == "balanced"

    c0 = df_5m.iloc[-1]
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

    # Use the same late-entry check in historical and paper mode.
    if abs(snap.get("entry_mid", spot) - cl0) > (atr * (0.75 if balanced else 1.25)):
        return None, f"Late Entry Guard: price already moved {abs(snap.get('entry_mid',spot) - cl0)/atr:.1f}x ATR after close"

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

    if balanced:
        buy = direction == "BUY"
        sign = 1 if buy else -1
        aligned_break = smc["ltf_broke_up" if buy else "ltf_broke_down"]
        retest = (bull_sweep_or_poi or ict["tapped_bull_fvg"]) if buy else (bear_sweep_or_poi or ict["tapped_bear_fvg"])
        # A time window or a stale flip alone is not price confirmation.
        prev = df_5m.iloc[-2]
        follow = sign*(cl0 - float(prev["High" if buy else "Low"])) > 0
        if not (retest or aligned_break or follow):
            return None, "Need aligned retest or close through previous range"
        if ict["sweep_bias"] == -sign and not aligned_break:
            return None, "Opposite liquidity sweep"
        # Alternate trend setup: a pullback to the EMA, then a directional reclaim.
        if not is_ranging_rev and follow and body_r >= .5:
            ema = df_5m["Close"].tail(70).ewm(span=20, adjust=False).mean()
            pull = df_5m["Low" if buy else "High"].tail(4).to_numpy()
            if (sign*(ema.iloc[-1]-ema.iloc[-5])>0 and
                0 < sign*(cl0-ema.iloc[-1]) < 1.8*atr and
                np.min(sign*(pull-ema.tail(4).to_numpy())) <= .2*atr):
                smc_triggers.append("Trend pullback to 5M EMA20")
                smc_confirms.append("Directional close through prior candle")
        if not retest and not aligned_break and abs(vwap_dist_atr) > 3:
            return None, "Stretched without a retest"


    smc_full    = bool(smc_triggers and smc_confirms)
    ict_full    = bool(ict_triggers and ict_confirms)
    cross_combo = bool((smc_triggers and ict_confirms) or (ict_triggers and smc_confirms))

    if smc_full and ict_full:
        setup_source, setup_badge = "SMC + ICT", "🔥 SMC + ICT CONFLUENCE"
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
        has_extreme_rev = bull_sweep_or_poi if direction == "BUY" else bear_sweep_or_poi
        if not has_extreme_rev:
            return None, "1H ranging: waiting for matching sweep or retest"

    sign = 1 if direction == "BUY" else -1
    spread = snap.get("spread",info["spread_cost"])
    if not math.isfinite(spread) or spread < 0 or spread > 2.5*info["spread_cost"]:
        return None, "Spread too wide or invalid"
    entry = round(snap.get("entry_mid", spot) + sign * (spread + info["slip_cushion"])/2, dec)
    if sign*(entry-cl0) > atr*0.95 and balanced:
        return None, "Move already extended after costs"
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
        "reasons": reasons[:4],
        "trigger_log":[clean(x) for x in smc_triggers+ict_triggers],
        "confirm_log":[clean(x) for x in smc_confirms+ict_confirms],
        "budget":risk_budget_usd,
        "trail_trigger":TRAIL_BE_TRIGGER_R,"trail_lock":TRAIL_BE_LOCK_R
    }, f"Setup {setup_source} {direction}"


# Breakout in XAU and a failed breakout in BTC. Precomputed fields use only
# rolling windows ending on / before each eligible bar (including the close).
def range_features(f,mode="range"):
    h,l,c=f.High,f.Low,f.Close
    a=pd.DataFrame(index=f.index)
    a["atr"]=pd.concat([h-l,(h-c.shift()).abs(),(l-c.shift()).abs()],axis=1).max(axis=1).rolling(14).mean()
    a["sma20"]=c.rolling(20).mean()
    a["sma72"]=c.rolling(72).mean()
    a["older"]=a.sma72.shift(6)
    for name,v,func in (("high",h,"max"),("low",l,"min")):
        for n,offset in ((2,0),(4,0),(12,1),(48,2)):
            a[name+str(n)]=getattr(v.shift(offset).rolling(n),func)()
    if mode in RETEST_MODES:
        # The latest completed M5 close beyond a preceding 12-bar range.
        # At decision time the break must already be at least one bar old.
        for label,sg in (("high",1),("low",-1)):
            level=a[label+"12"]
            event=(sg*(c-level)>.10*a.atr) & (sg*(c-f.Open)>0)
            nums=pd.Series(np.arange(len(c),dtype=float),index=c.index)
            prev=nums.where(event).shift(1).ffill(limit=5)
            a[label+"_age"]=(nums-prev).fillna(0)
            a[label+"_line"]=level.where(event).shift(1).ffill(limit=5).fillna(0)
            a[label+"_break"]=c.where(event).shift(1).ffill(limit=5).fillna(0)
            a[label+"_atr"]=a.atr.where(event).shift(1).ffill(limit=5).fillna(0)
    return a

def range_candidate(pk,bar,a):
    o,h,l,c=map(float,bar)
    side=1 if c>o else -1
    span=h-l
    atr=a["atr"]
    if not np.isfinite(atr) or atr<=0 or span<=0:return False
    if not (.45*atr<=span<=2.5*atr and abs(c-o)>.25*span):return False
    if (c-l if side>0 else h-c)<.65*span:return False
    if "high_age" in a:
        name="high" if side>0 else "low"
        level=a[name+"_line"]
        wick=side*((l if side>0 else h)-level)
        return 1<=a[name+"_age"]<=6 and -.50*atr<=wick<=.15*atr and side*(c-level)>=.15*atr
    if pk==GOLD:
        level=a["high12" if side>0 else "low12"]
        return (abs(c-o)>=.55*span and side*(c-level)>0 and side*(a["sma20"]-a["sma72"])>0
                and side*(a["sma72"]-a["older"])>0)
    level=a["low48" if side>0 else "high48"]
    extreme=a["low2" if side>0 else "high2"]
    return atr>.0015*c and side*(extreme-level)<0 and side*(c-level)>=.1*atr

def range_signal(s,cap):
    f=s["df_5m"];pk=s["pair_key"];info=s["info"]
    if not s["ict"]["kz"]["active"]:return None,"Closed or outside London / NY sessions"
    if f.index[-1]-f.index[-5]!=4*FIVE:return None,"Missing recent candles"
    a=s.get("range_inputs")
    retest=s.get("profile") in RETEST_MODES
    if a is None:a=range_features(f,s.get("profile")).iloc[-1].to_dict()
    o,h,l,c=map(float,f.iloc[-1][["Open","High","Low","Close"]])
    if retest and not range_candidate(pk,(o,h,l,c),a):return None,"No qualifying retest within six M5 bars"
    if not range_candidate(pk,(o,h,l,c),a):
        return None,"Waiting for trend and H1 range break" if pk==GOLD else "Waiting for 48-bar sweep, recovery and volatility"
    side=1 if c>o else -1
    up=side>0
    spread=s["spread"];mid=s["entry_mid"];atr=a["atr"]
    if not math.isfinite(spread) or not 0<=spread<=2.5*info["spread_cost"]:return None,"Spread guard"
    if abs(mid-c)>.60*atr:return None,"Late quote, move exceeds 0.60 ATR"
    entry=round(mid+side*(spread+info["slip_cushion"])/2,2)
    ref=a["low4" if up else "high4"]
    structure=side*(entry-ref)+.50*atr
    minimum=max(info["min_sl_dist"],2*atr) if pk==GOLD else max(info["min_sl_dist"],3*atr,.0075*entry)
    dist=round(max(minimum,structure),2)
    if dist>info["max_sl_dist"] or dist-spread<=info.get("broker_min_stop",0):return None,"Stop distance outside risk constraints"
    lot,risk=calc_lot_size_strict(pk,dist,cap,s.get("spec"),entry,info)
    if not lot:return None,"No legal volume within risk budget"
    route=s.get("profile") if retest else "range"
    rr,trigger_r,lock_r=EXIT_RULES[route]
    target=round(rr*dist,2)
    reward=net_value(cost_model(info,entry),lot,target)
    if reward<=0:return None,"No positive target after costs"
    if retest:
        name="high" if up else "low"
        age=int(a[name+"_age"])
        lvl=a[name+"_line"];start=f.index[-13-age];known=f.index[-1-age]+FIVE;touch=f.index[-1]
        if touch-start!=(age+12)*FIVE:return None,"Gap in retest history"
        crossed=f.Close.iloc[-age:-1]
        if (side*(crossed-lvl)<-.50*atr).any():return None,"Level already invalidated"
        setup="Break and retest"; trigger="12-bar "+name
        mode="retest candle"
        checks=[f"Break above {lvl:.3f}" if up else f"Break below {lvl:.3f}",
              f"Break candle closed at {a[name+'_break']:.3f}. Retest after {age*5} min.",
              "Retest wick near level. Close cleared the level by at least 0.15 ATR."]
    elif pk==GOLD:
        lvl=a["high12" if up else "low12"]
        start=f.index[-13];known=f.index[-1];touch=known
        setup="Gold trend breakout"
        trigger="12-bar high" if up else "12-bar low"
        checks=[f"Close broke the previous {trigger} at {lvl:.3f}",
          f"SMA20 {a['sma20']:.3f} vs SMA72 {a['sma72']:.3f}. SMA72 six bars ago {a['older']:.3f}.",
          f"Body {100*abs(c-o)/(h-l):.1f}% (minimum 55%)."]
        mode="break candle"
    else:
        lvl=a["low48" if up else "high48"]
        start=f.index[-50];known=f.index[-2]
        field="Low" if up else "High"
        touch=next(t for t,v in f[field].tail(2).items() if side*(float(v)-lvl)<0)
        setup="BTC sweep and reclaim"
        trigger="48-bar low" if up else "48-bar high"
        checks=[f"Price swept the prior {trigger} at {lvl:.2f}, then returned into the range.",
            f"Recovery {side*(c-lvl):.2f} (minimum {atr*.1:.2f}).",
            f"ATR {atr:.2f} above 0.15% of close ({.0015*c:.2f})."]
        mode="sweep candle"
    zone=dict(label=trigger,low=round(lvl,5),high=round(lvl,5),known=known.isoformat(),touch=mode,
              candle=touch.isoformat(),minutes=int((f.index[-1]+FIVE-touch).total_seconds()/60),bars=len(f.loc[touch:]))
    evidence=dict(inputs=a,trigger=trigger,level=lvl,window_start=start.isoformat(),zone=zone,structure=structure,
        minimum=minimum,ref=ref,atr=atr,decision="above" if up else "below",body_pct=100*abs(c-o)/(h-l),
        close_pct=100*(c-l if up else h-c)/(h-l),span=h-l)
    return dict(route=route,target_r=rr,setup_source=setup,entry=entry,direction="BUY" if up else "SELL",
        sl=round(entry-side*dist,2),tp2=round(entry+side*target,2),tp1=round(entry+side*trigger_r*dist,2),
        sl_dist=dist,initial_sl_dist=dist,tp_dist=target,actual_rr=round(target/dist,2),lot=lot,risk_usd=risk,
        reward_usd=reward,sl_reason="4-bar swing plus 0.50 ATR, with distance floor",tp_reason=f"{rr:.2f}R fixed",
        reasons=checks,budget=cap,decision=evidence,trail_trigger=trigger_r,trail_lock=lock_r),"Confirmed "+setup


def evaluate_master_smc_ict_signal(snap,risk_budget_usd,backtest_mode=False):
    """One decision per candle. Try the old setup first and a pullback variant second."""
    prof=snap.get("profile","duo")
    if prof in ("range","retest","retest2"):return range_signal(snap,risk_budget_usd)
    routes=("core","balanced") if prof=="duo" else (prof,)
    failures=[]
    for route in routes:
        sig,why=evaluate_single(dict(snap,profile=route),risk_budget_usd,backtest_mode)
        if sig:
            sig["route"]=route
            sig["fallback_log"]=[clean(v) for v in failures]
            return sig,why
        if why not in failures:failures.append(why)
    return None," | ".join(failures)


def proposed_stop(p, close, low4, high4):
    side = 1 if p["direction"]=="BUY" else -1
    init,ent = p["initial_sl_dist"],p["entry"]
    r = side*(close-ent)/init
    if r >= TRAIL_RUN_TRIGGER_R:
        lock = max(TRAIL_RUN_FLOOR_R, side*((low4 if side==1 else high4)-ent)/init)
        lock = min(lock,r-.25)
    elif r >= TRAIL_MID_TRIGGER_R:
        lock = TRAIL_MID_LOCK_R
    elif r >= p.get("trail_trigger",TRAIL_BE_TRIGGER_R):
        lock = p.get("trail_lock",TRAIL_BE_LOCK_R)
    else:
        return p["sl"]
    cand = round(ent+side*init*lock,2)
    return cand if side*(cand-p["sl"])>0 and side*(close-cand)>0 else p["sl"]

def bar_exit(p, bar, info):
    # Midpoint OHLC to executable side. Resolve ambiguous bars stop-first.
    op,hi,lo,cl=bar
    side=1 if p["direction"]=="BUY" else -1
    half=info["spread_cost"]/2
    slip=info["slip_cushion"]/2
    op,hi,lo,cl=(v-side*half for v in (op,hi,lo,cl))
    stop,tp=p["sl"],p["tp2"]
    if side*(op-stop)<=0:
        return op-side*slip,"STOP_GAP"
    if side*(op-tp)>=0:
        return tp,"TARGET"
    if (lo<=stop if side==1 else hi>=stop):
        return stop-side*slip,("TRAIL" if side*(stop-p["entry"])>=0 else "STOP")
    if (hi>=tp if side==1 else lo<=tp):
        return tp,"TARGET"
    p["lows"]=(p["lows"]+[lo])[-4:]
    p["highs"]=(p["highs"]+[hi])[-4:]
    p["sl"]=proposed_stop(p,cl,min(p["lows"]),max(p["highs"]))
    p["mark"]=cl
    return None,None

def pnl_at(p, px):
    side=1 if p["direction"]=="BUY" else -1
    return net_value(cost_model(ASSETS[p["pair_key"]],p["entry"]),p["lot"],side*(px-p["entry"]))

def install_paper(b,pk,sig,at,src):
    p=dict(sig,pair_key=pk,opened=at.isoformat(),through=at.isoformat(),source=src,
           lows=[],highs=[],initial_stop=sig["sl"],mark=sig["entry"])
    b["positions"][pk]=p
    b["count"]+=1
    b["seen"][pk]=at.isoformat()
    return p

def close_paper(b,pk,px,why,end):
    p=b["positions"].pop(pk)
    pnl=pnl_at(p,px)
    b["balance"]=round(b["balance"]+pnl,2)
    b["losses"]+=int(pnl<0)
    b["cooldown"][pk]=(end+timedelta(minutes=12 if pnl<0 else 5)).isoformat()
    return dict(asset=pk,opened=p["opened"],closed=end.isoformat(),side=p["direction"],
                entry=p["entry"],sl=p["initial_stop"],tp=p["tp2"],lot=p["lot"],
                exit=round(px,4),reason=why,pnl=pnl,risk=p["risk_usd"],net_r=round(pnl/p["risk_usd"],4),
                setup=p["setup_source"],feed=p["source"],route=p.get("route","core"),
                reasons=" / ".join(p.get("reasons",[])),stop_basis=p.get("sl_reason",""),target_basis=p.get("tp_reason",""))

def mark_book(b):
    b["equity"]=round(b["balance"]+sum(pnl_at(p,p["mark"]) for p in b["positions"].values()),2)

def available(b,pk,t):
    if pk in b["positions"] or b["seen"].get(pk)==t.isoformat():
        return 0.,"Already open or signalled"
    if pk in b["cooldown"] and pd.Timestamp(t)<pd.Timestamp(b["cooldown"][pk]):
        return 0.,"Cooldown"
    return risk_budget(b)

def basic_filter(pk,t,row):
    o,h,l,c=row
    if abs(c-o)<.40*(h-l) or h<=l:
        return False
    pos=(c-l)/(h-l)
    if (c>o and pos<.65-1e-9) or (c<o and pos>.35+1e-9):
        return False
    return get_ict_killzone_and_macro(ASSETS[pk]["is_crypto"],at_utc=t.to_pydatetime())["active"]

def metrics(rows,days,dd,low,worst,marked,lock):
    pnl=[r["pnl"] for r in rows]
    wins=sum(x>0 for x in pnl)
    losses=sum(x<0 for x in pnl)
    gross=sum(max(0,x) for x in pnl)
    grossloss=-sum(min(0,x) for x in pnl)
    n=len(rows)
    return dict(trades=n,wins=wins,losses=losses,flat=n-wins-losses,days=days,
                per_day=round(n/max(1,days),2), win_pct=round(100*wins/n,2) if n else None,
                net_usd=round(sum(pnl),2),mean_r=round(sum(r["net_r"] for r in rows)/n,3) if n else None,
                profit_factor=round(gross/grossloss,3) if grossloss else None,
                max_drawdown_usd=round(dd,2),min_equity_usd=round(low,2),
                worst_day_delta=round(worst,2),end_marks=marked,total_lock=lock)

def retest_snapshot(pk,series,end,i,mid,spread,profile,settings):
    # Retest never reads SMC, ICT (other than session hours), H1 bias or VWAP.
    # The caller has checked the window. Apply the exact same history screens as build_snapshot.
    f,m,h=series
    if i<MIN_BARS or f.index[i-1]+FIVE!=end or f.index[i-4]+4*FIVE!=end:return None
    j=m.index.searchsorted(end-3*FIVE,side="right")
    k=h.index.searchsorted(end-12*FIVE,side="right")
    if j<25 or k<16 or end-h.index[k-1]>36*FIVE:return None
    return dict(pair_key=pk,info=settings,df_5m=f.iloc[max(0,i-WINDOW):i],
                entry_mid=mid,spread=spread,profile=profile,ict={"kz":{"active":True}})

def replay(streams,profile="duo",start=None,until=None,source="CSV model",bid_feed=False,quote_bars=None,stress=1.0,examples=None,cost_factor=1.0):
    """Forward, one shared book across instruments. End-of-data exits are marked explicitly."""
    if not .1<=cost_factor<=10 or (profile not in RETEST_MODES and cost_factor!=1):
        raise ValueError("Invalid retest cost sensitivity")
    # Local copies prevent a concurrent stress replay changing actual alert sizes.
    settings={k:dict(v,spread_cost=cost_factor*v["spread_cost"],slip_cushion=cost_factor*v["slip_cushion"]) for k,v in ASSETS.items()}
    stress=stress*cost_factor
    data={k:frames(df) for k,df in streams.items()}
    bars={k:df[["Open","High","Low","Close"]].to_numpy(dtype=float) for k,df in streams.items()}
    candidates={}
    if profile in ("range","retest","retest2"):
        for pk,df in streams.items():
            a=range_features(df,profile).to_dict("records")
            candidates[pk]={i+1:v for i,v in enumerate(a) if i>=MIN_BARS-1 and range_candidate(pk,bars[pk][i],v)}
    b=opening_book()
    events={}
    for pk,df in streams.items():
        for i in range(MIN_BARS,len(df)):
            t=df.index[i]
            if (start is None or t>=start) and (until is None or t<until):
                events.setdefault(t,{})[pk]=i
    if not events:
        raise ValueError("Need more than 240 M5 candles and a valid test range")
    peak=low=STARTING_CAPITAL_USD
    dd=worst=0.
    days=set()
    rows=[]
    for t,group in sorted(events.items()):
        roll_day(b,t)
        days.add(b["day"])
        for pk,i in group.items():
            budget,_=available(b,pk,t)
            if budget<=0:continue
            if profile in ("range","retest","retest2"):
                if i not in candidates[pk] or not get_ict_killzone_and_macro(settings[pk]["is_crypto"],t.to_pydatetime())["active"]:continue
            elif not basic_filter(pk,t,bars[pk][i-1]):continue
            mid=bars[pk][i,0]+(settings[pk]["spread_cost"]/2 if bid_feed else 0)
            sp=settings[pk]["spread_cost"]
            if quote_bars and pk in quote_bars:
                sp=float(quote_bars[pk][i,4]-quote_bars[pk][i,0])*stress
            if profile in RETEST_MODES and examples is None:
                snap=retest_snapshot(pk,data[pk],t,i,mid,sp,profile,settings[pk])
            else:
                snap=build_snapshot(pk,data[pk],t,mid,source,spread=sp,profile=profile)
                if snap:snap["info"]=settings[pk]
            if snap:
                if profile in ("range","retest","retest2"):snap["range_inputs"]=candidates[pk][i]
                sig,_=evaluate_master_smc_ict_signal(snap,budget,backtest_mode=True)
                if sig:
                    if examples is not None:
                        record=freeze(snap,sig,t,"Historical news not applied",True)
                        book_details(record,b,budget)
                        examples[pk,t.isoformat()]=record
                    install_paper(b,pk,sig,t,source)
        for pk,i in group.items():
            if pk not in b["positions"]: continue
            bar=bars[pk][i]+(settings[pk]["spread_cost"]/2 if bid_feed else 0)
            p=b["positions"][pk]
            before=p["sl"]
            info=settings[pk]
            if quote_bars and pk in quote_bars:
                quotes=quote_bars[pk][i]
                side=1 if p["direction"]=="BUY" else -1
                bar=(quotes[:4] if side==1 else quotes[4:]).copy()
                bar-=side*(stress-1)*(quotes[4]-quotes[0])/2
                info=dict(info,spread_cost=0.)
            px,why=bar_exit(p,bar,info)
            if examples is not None and before!=p["sl"]:
                examples[pk,p["opened"]]["events"].append(dict(at=(t+FIVE).isoformat(),event=f"M5 closed. Paper stop moved from {before:.2f} to {p['sl']:.2f}."))
            if px is not None:
                rows.append(close_paper(b,pk,px,why,t+FIVE))
        mark_book(b)
        peak=max(peak,b["equity"])
        low=min(low,b["equity"])
        worst=min(worst,b["equity"]-b["anchor"])
        dd=max(dd,peak-b["equity"])
        risk_budget(b)
    marked=len(b["positions"])
    for pk,p in list(b["positions"].items()):
        sign=1 if p["direction"]=="BUY" else -1
        rows.append(close_paper(b,pk,p["mark"]-sign*settings[pk]["slip_cushion"]/2,"END_MARK",t+FIVE))
    mark_book(b)
    risk_budget(b)
    stats=metrics(rows,len(days),max(dd,peak-b["equity"]),min(low,b["equity"]),
                   min(worst,b["equity"]-b["anchor"]),marked,b["total_lock"])

    # An unresolved mark contributes to the ending equity but is not a win or loss.
    closed=[v for v in rows if v["reason"]!="END_MARK"]
    marks=[v for v in rows if v["reason"]=="END_MARK"]
    counts=Counter(firm_day(pd.Timestamp(x["opened"])).isoformat() for x in rows)
    freq={str(n):sum(counts[day]==n for day in days) for n in range(5)}
    wins=sum(v["pnl"]>0 for v in closed)
    negative=-sum(min(0,v["pnl"]) for v in closed)
    stats.update(wins=wins,losses=sum(v["pnl"]<0 for v in closed),closed=len(closed),
                 flat=sum(v["pnl"]==0 for v in closed),
                 win_pct=round(100*wins/len(closed),2) if closed else None,
                 closed_net=round(sum(v["pnl"] for v in closed),2),
                 open_mark=round(sum(v["pnl"] for v in marks),2),
                 mean_r=round(sum(v["net_r"] for v in closed)/len(closed),3) if closed else None,
                 profit_factor=round(sum(max(0,v["pnl"]) for v in closed)/negative,3) if negative else None,
                 days_by_entries=freq,days_with_four=freq["4"],
                 daily={pd.Timestamp(day).tz_convert(RESET_ZONE).date().isoformat():counts[day] for day in sorted(days)},
                 source=source,first_utc=min(events).isoformat(),last_utc=max(events).isoformat())
    if examples is not None:
        for v in rows:examples[v["asset"],v["opened"]]["paper_exit"]=v
    stats.update(profile=profile,by_market={},cost_factor=cost_factor)
    stats["costs"]={k:{name:settings[k][name] for name in ("spread_cost","slip_cushion","contract_size","min_lot")} for k in streams}
    stats["exit_rule"]=EXIT_RULES.get(profile)
    stats["target_hits"]=sum(x["reason"]=="TARGET" for x in closed)
    stats["trail_exits"]=sum(x["reason"]=="TRAIL" for x in closed)
    stats["avg_win"]=round(sum(max(0,x["pnl"]) for x in closed)/wins,3) if wins else None
    stats["avg_loss"]=round(-negative/stats["losses"],3) if stats["losses"] else None
    stats["expectancy_usd"]=round(stats["closed_net"]/len(closed),4) if closed else None
    stats["coverage"]={}
    for pk,df in streams.items():
        subset=df.iloc[MIN_BARS:]
        if start is not None:subset=subset.loc[subset.index>=start]
        if until is not None:subset=subset.loc[subset.index<until]
        stats["coverage"][pk]=dict(bars=len(subset),first=subset.index[0].isoformat() if len(subset) else None,
                                     last=subset.index[-1].isoformat() if len(subset) else None)
    for pk in streams:
        profits=[v["pnl"] for v in closed if v["asset"]==pk]
        n=len(profits)
        w=sum(x>0 for x in profits)
        stats["by_market"][pk]=dict(closed=n,wins=w,win_pct=round(100*w/n,2) if n else None,net=round(sum(profits),2))
    stats["both_above_50"]=set(streams)=={GOLD,BTC} and all(v["wins"]*2>v["closed"] for v in stats["by_market"].values())
    stats["both_profitable"]=len(streams)==2 and all(v["net"]>0 for v in stats["by_market"].values())
    stats["sample_met"]=stats["both_above_50"] and stats["both_profitable"] and stats["net_usd"]>0
    return stats,rows






def clean(s):
    return " ".join(str(s).replace("–","-").replace("—","-").encode("ascii","ignore").decode().split())

def local(t,secs=False):
    return pd.Timestamp(t).tz_convert(IST).strftime("%d %b %Y %H:%M:%S" if secs else "%d %b %Y %H:%M")

def setup_zone(s,sig):
    """Reconstruct only areas the signal engine actually detected, from closed candles."""
    f,sm,ic=s["df_5m"],s["smc"],s["ict"]
    up=sig["direction"]=="BUY"
    side="bull" if up else "bear"
    hits=sm[side+"_taps"]
    end=f.index[-1]+FIVE
    items=[]
    why=" ".join(sig.get("trigger_log",sig["reasons"])+sig.get("confirm_log",[])).lower()
    for pools,label in zip(hits,("M15 order block","M15 breaker","M5 order block")):
        if not pools:continue
        if label.startswith("M15") and "15m " not in why:continue
        if label.startswith("M5") and "5m "+("bullish" if up else "bearish")+" ob" not in why:continue
        z=pools[-1]
        known=z["after_ts"]+3*FIVE if "after_ts" in z else z["ts"]+2*FIVE
        items.append((label,z,known,4,.30 if "M15" in label else .25))
    if ic["tapped_"+side+"_fvg"] and "fvg pullback" in why:
        z=ic[side+"_fvg"]
        items.append(("M5 fair value gap",z,end-z["bars_ago"]*FIVE,3,.2))
    for label,z,start,n,tol in items:
        sub=f.tail(n)
        sub=sub[sub.index>=start]
        hits=sub[(sub.High>=z["bot"]) & (sub.Low<=z["top"])]
        touch="overlap"
        if hits.empty:
            touch="near zone"
            pad=compute_atr(f,14)*tol
            hits=sub[(sub.High>=z["bot"]-pad) & (sub.Low<=z["top"]+pad)]
        if hits.empty:continue
        ts=hits.index[0]
        return dict(label=label,low=z["bot"],high=z["top"],known=start.isoformat(),touch=touch,
                    candle=ts.isoformat(),minutes=int((end-ts).total_seconds()/60),bars=len(f.loc[ts:]))
    if ic[side+"_ifvg_fresh"] and ("ifvg" in why or "inverse fvg" in why):
        z=ic[side+"_ifvg"]
        start=end-z["inv_bars_ago"]*FIVE
        return dict(label="M5 inverse gap",low=z["bot"],high=z["top"],known=start.isoformat(),
            touch="flip close",candle=start.isoformat(),minutes=int((end-start).total_seconds()/60),bars=z["inv_bars_ago"])
    return None

def describe_candle(f):
    o,h,l,c=map(float,f.iloc[-1][["Open","High","Low","Close"]])
    a,ph,pl,b=map(float,f.iloc[-2][["Open","High","Low","Close"]])
    span=max(h-l,1e-10)
    body=100*abs(c-o)/span
    hi=100*(h-max(o,c))/span
    lo=100*(min(o,c)-l)/span
    pattern="bullish" if c>o else "bearish" if c<o else "flat"
    if (a-b)*(c-o)>0 and min(o,c)<=min(a,b) and max(o,c)>=max(a,b):pattern+=" engulfing body"
    elif c>ph or c<pl:pattern+=" range break"
    elif h<=ph and l>=pl:pattern+=" inside bar"
    else:pattern+=" candle"
    return f"{pattern.capitalize()} | body {body:.0f}% | upper wick {hi:.0f}% | lower wick {lo:.0f}%"

def freeze(s,sig=None,issued=None,news="Not checked",backtest=False):
    f,sm,ic,amt=s["df_5m"],s["smc"],s["ict"],s["amt"]
    end=f.index[-1]+FIVE
    pk=s["pair_key"]
    ident=("G" if pk==GOLD else "B")+end.strftime("%y%m%d%H%M")
    levels=[("Prev NY high",ic["pdh"],1),("Prev NY low",ic["pdl"],1),
            ("H1 high",sm["dr_high"],1),("H1 low",sm["dr_low"],1),
            ("Asia high",ic["asia_h"],2),("Asia low",ic["asia_l"],2),
            ("London high",ic["lon_h"],2),("London low",ic["lon_l"],2),
            ("VWAP",amt["vwap"],2),("M15 swing H",sm["sw15_above"],2),("M15 swing L",sm["sw15_below"],2)]
    sig=dict(sig or {})
    if sig:sig["reasons"]=[clean(v) for v in sig["reasons"]]
    return dict(id=ident,symbol=pk,source=s["feed_src"],time=end.isoformat(),
        audit=decision_log(s,sig) if sig else [],
        issued=(issued or end).isoformat(),day=firm_day(end).isoformat(),profile=s.get("profile",PROFILE),
        test=backtest,news=news,signal=sig,levels=[(n,float(v),p) for n,v,p in levels if v is not None],
        zone=(sig["decision"]["zone"] if sig.get("decision") else setup_zone(s,sig)) if sig else None,decimals=s["info"].get("digits",2),
        bars=[[ts.isoformat(),*map(float,row)] for ts,row in zip(f.tail(64).index,f.tail(64)[["Open","High","Low","Close"]].to_numpy())],
        spread=round(s["spread"],6),mid=s["entry_mid"],atr=round(s["atr_5m"],3),
        h1=sm["h1_bias"],pos=round(sm["pos_pct"],1),m5=clean(sm["ltf_event"]),
        session=clean(ic["kz"]["killzone"]),sweep=clean(ic["sweep_event"]),amt=amt["state"],
        candle=describe_candle(f),notes=[],events=[],delivery="historical" if backtest else "pending")

def area_text(r):
    z=r["zone"]
    if not z:return "No timed zone retest recorded. Only the candle close is confirmed."
    if r["signal"].get("route") in RETEST_MODES:
        delay=int((pd.Timestamp(r["time"])-pd.Timestamp(z["known"])).total_seconds()/60)
        return (f"{z['label']} {z['low']:.3f}. Break close {local(z['known'])} IST. Retest candle opened {local(z['candle'])[-5:]}. "
                f"Break close to confirmation {delay} min.")
    return (f"{z['label']} {z['low']:.2f} - {z['high']:.2f} | confirmed {local(z['known'])} IST. "
            f"Recent {z['touch']} at {local(z['candle'])} IST to signal close: {z['minutes']} min ({z['bars']} bars).")

def plain_rule(r):
    sig=r["signal"]
    words=" ".join(sig.get("reasons",[])).lower()
    up=sig.get("direction")=="BUY"
    side="upar" if up else "neeche"
    z=r.get("zone")
    if sig.get("route") in RETEST_MODES:
        event=f"Price ne {z['label']} toda. Phir usi level ko test kiya aur break ki taraf close diya."
    elif sig.get("route")=="range":
        event="Trend ke saath pichhli 12 candles ki range tooti." if r["symbol"]==GOLD else "Price level ke paar gaya aur phir range ke andar band hua."
    elif z and z["label"]=="M5 inverse gap":
        event="Price ne purane imbalance ko cross kiya. Gap ki direction badli."
    elif z:
        event=f"Price {z['label']} ke paas wapas aaya."
    elif "sweep" in words or "turtle soup" in words:
        event="Price ne pehle ka level cross karke phir range ke andar close diya."
    elif "ema20" in words:event="Trend mein EMA20 tak pullback aur pichhli candle ki range ka break mila."
    elif "ote" in words:event="H1 range ke retracement area mein setup mila."
    else:event="Neeche diye setup aur confirmation saath mile."
    return f"{event} M5 candle open se {side} band hui. Signal close ke baad bana."

def exit_description(q):
    text=f"M5 close at +{q.get('trail_trigger',TRAIL_BE_TRIGGER_R):g}R moves SL to +{q.get('trail_lock',TRAIL_BE_LOCK_R):g}R gross."
    if q["actual_rr"]>TRAIL_MID_TRIGGER_R:text+=" At +1.85R move SL to +0.95R."
    if q["actual_rr"]>TRAIL_RUN_TRIGGER_R:text+=" From +2.25R trail the last four bars."
    return text+" These are model stops."

def decision_log(s,q):
    """Store the actual decision inputs. Exporting an alert never loads a newer chart."""
    f,h,m,sm,ic,info=s["df_5m"],s["df_1h"],s["df_15m"],s["smc"],s["ict"],s["info"]
    up=q["direction"]=="BUY"
    sign=1 if up else -1
    d=q.get("decision")
    a=d["atr"] if d else s["atr_5m"]
    o,hi,lo,c=map(float,f.iloc[-1][["Open","High","Low","Close"]])
    span=hi-lo
    body=100*abs(c-o)/span
    strength=100*((c-lo) if up else (hi-c))/span
    point=s["entry_mid"]
    slip=info["slip_cushion"]
    fee=cost_model(info,q["entry"])["comm_per_lot"]
    spec=s.get("spec") or info
    midgap=abs(point-c)/a
    mode=q["route"]
    context=[clean(ic["kz"]["killzone"])+f" active. M5 decision at {local(f.index[-1]+FIVE)} IST. All times below in IST.",
        f"Last closed M15 ended {local(m.index[-1]+3*FIVE)}, price {m.Close.iloc[-1]:.3f}. H1 ended {local(h.index[-1]+12*FIVE)}, price {h.Close.iloc[-1]:.3f}.",
        f"H1 {sm['h1_bias']} | range {sm['dr_low']:.2f} to {sm['dr_high']:.2f} | VWAP {s['amt']['vwap']:.2f} | {s['amt']['state']}."]
    if d:context.append("M15, H1 and VWAP are chart context only. The entry decision uses M5 price action.")
    else:
        sh,sl=detect_swings(h,left=2,right=2)
        def pair(v):return " to ".join(f"{x['price']:.2f}" for x in v[-2:]) or "none"
        context.extend([f"H1 swing highs {pair(sh)}, lows {pair(sl)}. Rising pairs support buys, falling pairs support sells.",
            f"If mixed, compare close to EMA20 {h.Close.ewm(span=20,adjust=False).mean().iloc[-1]:.2f} and EMA50 {h.Close.ewm(span=50,adjust=False).mean().iloc[-1]:.2f} in order. With too few swings use EMA20 alone."])
    audit=[("01   Market at the decision",context)]
    lines=[]
    if d:
        v=d["inputs"]
        level=d["level"]
        lines.append(f"Reference window from {local(d['window_start'])}. Prior {d['trigger']} = {level:.4f}.")
        if mode in RETEST_MODES:
            label="high" if up else "low"
            age=int(v[label+"_age"])
            cross=sign*(v[label+"_break"]-level)/v[label+"_atr"]
            wick=sign*((lo if up else hi)-level)/a
            between=sign*(f.Close.iloc[-age:-1]-level)/a
            adverse=f"Worst signed close between them {between.min():+.3f} ATR (floor -0.50)." if len(between) else "No candle between break and retest."
            lines.extend([f"Directional break close {v[label+'_break']:.4f} cleared the level by {cross:.3f} ATR (must exceed 0.10). Break ATR {v[label+'_atr']:.4f}.",
                f"Retest after {age*5} minutes (allowed 5 to 30). {adverse}",
                f"Signed wick distance {wick:+.3f} ATR (allowed -0.50 to +0.15). Close cleared level by {sign*(c-level)/a:.3f} ATR (min 0.15).",
                "Positive distances follow the break direction. A missing bar or an invalidating close cancels this setup."])
        else:lines.extend(q["reasons"])
        lines.append(f"Body {body:.2f}% (must exceed 25%). Close strength {strength:.2f}% from the {'low' if up else 'high'} (min 65%).")
        limits=(.45,.60)
        floor="max of 2 ATR and the instrument minimum" if s["pair_key"]==GOLD else "max of 3 ATR, 0.75% of entry and the instrument minimum"
        plan=[f"Extreme of last four bars {d['ref']:.4f}. Entry to extreme plus half ATR gives {d['structure']:.4f} points.",
              f"Floor {d['minimum']:.4f} is the {floor}. Take the larger distance, rounded to 2 decimals.",
              f"Fixed target {q['target_r']:.2f} times the initial stop distance. An adjusted stop can close the trade early."]
    else:
        limits=(.35,.75 if mode=="balanced" else 1.25)
        if q.get("fallback_log"):lines.append("Core declined first. "+" / ".join(q["fallback_log"]))
        lines.extend([f"Body {body:.2f}% (min 40%). Close strength {strength:.2f}% from the {'low' if up else 'high'} (min 58%). Opposing wick {100-strength:.2f}% (max 35%).",
            f"H1 range position {sm['pos_pct']:.1f}%. "+("Buy needs bullish H1 or range at or below 42%. Above 82% needs acceptance above value." if up else "Sell needs bearish H1 or range at or above 58%. Below 18% needs acceptance below value."),
            f"Signed distance from VWAP {sign*(c-s['amt']['vwap'])/a:.2f} ATR. Beyond +3 needs acceptance. Ranging H1 needs a sweep or a matching zone.",
            "At least one trigger and one confirmation required. Matched triggers  /  "+"  /  ".join(q["trigger_log"]),
            "Matched confirmations  /  "+"  /  ".join(q["confirm_log"])])
        if mode=="balanced":
            k="bull" if up else "bear"
            touch=ic["sweep_bias"]==sign or sm[k+"_taps"] and any(sm[k+"_taps"]) or sm["idm_sweep_"+k] or ic["tapped_"+k+"_fvg"]
            follow=sign*(c-f.iloc[-2]["High" if up else "Low"])>0
            br=sm["ltf_broke_up" if up else "ltf_broke_down"]
            lines.append(f"Need one of retest/sweep {bool(touch)}, structure break {bool(br)}, prior range break {bool(follow)}. After costs move {sign*(q['entry']-c)/a:.2f} ATR (max 0.95).")
            if "EMA20" in str(q["trigger_log"]):
                ema=f.Close.tail(70).ewm(span=20,adjust=False).mean()
                lines.append(f"M5 EMA20 moved {ema.iloc[-5]:.3f} to {ema.iloc[-1]:.3f}. Pullback within 0.2 ATR, close within 1.8 ATR on trend side, body at least 50%.")
        p=q["plan_log"]
        plan=[f"Floor {p['floor']:.3f}, buffer {p['buffer']:.3f}. Check by priority then distance. Reject blocking opposite zones.",
            "Stop distances  /  "+"  /  ".join(f"{name} {val:.2f}" for val,name,_ in p["options"]),
            f"Min {p['rr_min']}R, aim {p['aim']}R. Target distance {p['required']:.2f} to {p['cap']:.2f}. Offset {p['front']:.3f} before a level.",
            "Closest to aim  /  "+("  /  ".join(f"{name} {price:.2f}" for _,price,name in p["candidates"]) or "No qualifying level. Use capped multiple of risk.")]
        if p["walls"]:plan.append("Opposing zones  /  "+"  /  ".join(f"{name} {price:.2f}" for name,price in p["walls"] if price is not None))
    lines.append(f"ATR14 {a:.4f}. Candle range {span/a:.3f} ATR ({limits[0]} to 2.50). Quote drift {midgap:.3f} ATR (max {limits[1]}).")
    audit.append(("02   Direction and entry checks",lines))
    n=max(6,age+1) if mode in RETEST_MODES else 6
    candles=[f"{local(ts)}     O {v.Open:.3f}     H {v.High:.3f}     L {v.Low:.3f}     C {v.Close:.3f}"+
             ("     CONFIRM" if ts==f.index[-1] else "     BREAK" if mode in RETEST_MODES and ts==f.index[-1-age] else "")
             for ts,v in f.tail(n).iterrows()]
    audit.append(("03   M5 sequence   /   candle opening times",candles))
    plan.insert(0,f"Mid {point:.4f} {'+' if up else '-'} half of (spread {s['spread']:.4f} + slip {slip:g}) = {q['entry']:.2f} rounded. Spread cap {2.5*info['spread_cost']:.4f}.")
    plan.append(f"Initial stop {q['sl']:.2f} invalidates plan. 1R = {q['sl_dist']:.2f} points. Target {q['tp2']:.2f}.")
    audit.append(("04   Entry price, stop and target",plan))
    lot=q["lot"]
    cost=stop_cost(cost_model(info,q["entry"]),1,q["sl_dist"])
    audit.append(("05   Sizing and exit rules",[
        f"One lot risk = (distance + {slip:g} slip reserve) x {info['contract_size']:g} units + {fee:.4f} fee, rounded up to USD {cost:.2f}.",
        f"Budget {q['budget']:.2f} / {cost:.2f}, capped at {min(spec['max_lot'],info['max_lot']):g} lots, rounded down by {spec.get('step',.01):g} to {lot:g}. Risk USD {q['risk_usd']:.2f}.",
        exit_description(q),
        "Stops never loosen. If both levels trade within one M5 bar, the model checks the stop first. Gaps can increase the loss."]))
    return audit

def book_details(record,b,cap):
    record["budget"]=cap
    record["paper_before"]={k:b[k] for k in ("balance","equity","anchor","count","losses")}
    exposure=sum(float(p["risk_usd"]) for p in b["positions"].values())
    record["audit"].append(("06   Paper account before entry",[
        f"USD balance {b['balance']:.2f} | equity {b['equity']:.2f} | daily anchor {b['anchor']:.2f} | risk already open {exposure:.2f} / {MAX_CONCURRENT_RISK_USD:.2f}.",
        f"Earlier alerts {b['count']} / {MAX_TRADES_PER_DAY}. Losses {b['losses']} / {MAX_LOSSES_PER_DAY}. Pause at daily loss {daily_stop(b['anchor']):.2f} or equity {STARTING_CAPITAL_USD-OVERALL_HARD_LOCK:.2f}.",
        "The model limits risk to USD 20, reduced to 12 after a loss or under drawdown. Actual broker fills require separate evidence."]))


def why_text(r):
    q=r["signal"]
    title="LONG" if q["direction"]=="BUY" else "SHORT"
    return (f"{r['id']} | {r['symbol']} {title} | {local(r['time'])} IST\n"
        f"{r['source']} | {r['session']}\nH1 {r['h1']} | range {r['pos']}% | ATR {r['atr']}\n"
        f"{r['candle']}\n{plain_rule(r)}\n{area_text(r)}\nZone time = chart interval, personal wait alag hai.\n"
        f"Entry ka reason  {' + '.join(q['reasons'])}\n"
        f"Model entry {q['entry']:.2f} | SL {q['sl']:.2f} ({q['sl_reason']})\n"
        f"Target {q['tp2']:.2f} ({q['tp_reason']}) | trail check {q['tp1']:.2f} at M5 close.\n"
        f"{exit_description(q) if 'trail_trigger' in q else 'Legacy record.'}\n"
        f"{r['news']} | /report {r['id']} for numeric checks and risk")

def get_record(b,ref=""):
    records=b.get("records",{})
    if ref.lower()=="last":ref=""
    if ref.upper() in records:return records[ref.upper()]
    pk=asset(ref) if ref else None
    if ref and not pk:raise ValueError("Unknown signal ID. See /list")
    for r in reversed(list(records.values())):
        if not pk or r["symbol"]==pk:return r
    raise ValueError("Abhi koi saved signal nahi hai. Use /status or /chart btc.")

def asset(ref):
    return {"gold":GOLD,"xauusd":GOLD,"btc":BTC,"btcusd":BTC}.get(ref.lower())



def chart(r):
    with chart_lock:
        if plt is None:raise RuntimeError("Install matplotlib")
        fig=plt.figure(figsize=(13.4,6.5),dpi=136,facecolor="#0c192b")
        try:
            ax=fig.add_axes([.071,.126,.748,.706],facecolor="#0c192b")
            muted,white,green,red,blue,gold="#98aec6","#e9f0f6","#38d3b2","#ff7380","#73b6ff","#f9c575"
            bars,q=r["bars"],r["signal"]
            n=len(bars)
            o,h,l,c=np.array([bar[1:] for bar in bars]).T
            dec=r.get("decimals",2)
            up=q.get("direction")=="BUY"
            tag=("LONG" if up else "SHORT") if q else "LEVELS"
            tint=(green if up else red) if q else blue
            xend=n+15
            vals=[min(l),max(h)]
            if q:vals.extend((q["sl"],q["tp2"],q["entry"]))
            base=max(max(vals)-min(vals),1e-6)
            low,high=min(vals)-base*.09,max(vals)+base*.09
            ax.set(xlim=(-1,xend),ylim=(low,high))
            ax.yaxis.set_major_locator(matplotlib.ticker.MaxNLocator(7))
            ax.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("{x:."+str(dec)+"f}"))
            for spine in ax.spines.values():spine.set_visible(False)
            ax.grid(axis="y",color="#25374b",lw=.6)
            ax.set_axisbelow(True)
            ax.tick_params(colors=muted,length=0,labelsize=9,pad=7)
            xx=list(range(0,n,12))
            ax.set_xticks(xx,[local(bars[i][0])[-5:] for i in xx])
            fig.text(.029,.92,f"{r['symbol']}    /    M5",color=white,size=18,weight="bold")
            fig.text(.284,.924,tag,color=tint,size=14,weight="bold")
            fig.text(.97,.925,local(r["time"])+" IST   |   "+("REPLAY" if r["test"] else "PAPER" if q else "REVIEW"),color=white,ha="right",size=11,weight="bold")
            fig.text(.03,.869,clean(r["source"])[:65]+"     /     H1 "+r["h1"]+"     /     "+r["session"],color=muted,size=10)
            for i in range(n):
                col=green if c[i]>=o[i] else red
                ax.plot([i,i],[l[i],h[i]],color=col,lw=1.1,zorder=4)
                ax.add_patch(mpatches.Rectangle((i-.32,min(o[i],c[i])),.64,max(abs(o[i]-c[i]),base*.002),facecolor=col,zorder=5))
            labels=[]
            def line(label,y,col,style,at=0,width=1):
                if low<=y<=high:
                    ax.hlines(y,at,xend,color=col,linestyle=style,lw=width,alpha=.85,zorder=3)
                    labels.append((float(y),label,col))
            z=r["zone"]
            if z:
                start=next((i for i,b in enumerate(bars) if pd.Timestamp(b[0])>=pd.Timestamp(z["known"])),0)
                if z["low"]==z["high"]:
                    line("Setup level",z["low"],gold,"--",max(0,start-13),1.35)
                    if q.get("route") in RETEST_MODES:
                        ax.scatter(start-1,c[start-1],s=44,marker="D",facecolors=gold,edgecolors="#152339",zorder=7)
                ax.fill_between([start,n-1],[z["low"]]*2,[z["high"]]*2,color=gold,alpha=.12)
                at=next((i for i,b in enumerate(bars) if b[0]==z["candle"]),None)
                if at is not None:
                    ax.scatter(at,l[at] if up else h[at],s=100,marker="o",facecolors="none",edgecolors=gold,zorder=6,lw=1.6)
            if q:
                ent,sl,tp=q["entry"],q["sl"],q["tp2"]
                for price,col in [(tp,green),(sl,red)]:
                    ax.fill_between([n-.3,xend],[price]*2,[ent]*2,color=col,alpha=.19)
                line("TP",tp,green,"-",n-1,1.5)
                line("Entry",ent,white,"-",n-1,1.7)
                line("SL",sl,red,"-",n-1,1.5)
                line("Trail check",q["tp1"],gold,":",n-.3)
                ax.scatter(n-1,ent,marker="^" if up else "v",s=95,edgecolor="#0c192b",color=white,zorder=7)
                ax.text(n+7,(tp+ent)*.5,f"{q['actual_rr']:.2f}R",ha="center",va="center",color=green,weight="bold",fontsize=11)
            else:line("Close",c[-1],white,"-",n-1,1.35)
            for name,y,rank in sorted(r["levels"],key=lambda x:(x[2],abs(x[1]-c[-1]))):
                if len(labels)>=9 or not low+base*.015<y<high-base*.015:continue
                if any(abs(y-t[0])<base*.028 for t in labels):continue
                line(name,y,blue if rank==1 else muted,"--" if rank==1 else ":",0,1.15 if rank==1 else .9)
            labels.sort()
            gap=(high-low)*.082
            placed=[]
            for y,_,_ in labels:
                placed.append(max(y,(placed[-1]+gap) if placed else low+.025*base))
            for i in range(len(labels)-1,-1,-1):
                placed[i]=min(placed[i],placed[i+1]-gap if i+1<len(labels) else high-.025*base)
            for (y,name,color),yy in zip(labels,placed):
                ax.plot([xend,xend+1],[y,yy],clip_on=False,color=color,lw=.85)
                ax.text(xend+1.45,yy,f"{name}  {y:.{dec}f}",color=color,weight="bold",fontsize=9.7,clip_on=False,va="center")
            fig.text(.033,.032,"IST   /   candle open",color=muted,size=9)
            fig.text(.236,.032,"- -   Major range",color=blue,size=9.5)
            fig.text(.405,.032,"...   Session / swing / VWAP",color=muted,size=9.5)
            if z and z["low"]==z["high"]:fig.text(.657,.032,"Gold line = level   /   circle = test",color=gold,size=9.5)
            elif z:fig.text(.657,.032,f"{z['label']}   {z['low']:.2f} - {z['high']:.2f}",color=gold,size=9.5)
            buf=io.BytesIO()
            fig.savefig(buf,format="png",facecolor=fig.get_facecolor(),dpi=136)
            buf.seek(0)
            return buf
        finally:plt.close(fig)



def send_file(name,buf,mime="application/octet-stream",caption=""):
    raw=buf.getvalue()
    if not 0<len(raw)<48000000:raise ValueError("File too big. Select a shorter range.")
    res=TELEGRAM_SESSION.post("https://api.telegram.org/bot"+BOT_TOKEN+"/sendDocument",
        data={"chat_id":CHAT_ID,"caption":caption[:950]},files={"document":(name,raw,mime)},timeout=50)
    if not res.ok or not res.json().get("ok"):raise RuntimeError("Document delivery failed. Retry with /report.")

def csv_bytes(rows):
    def safe(v):
        if isinstance(v,str) and v.lstrip().startswith(("=","+","-","@")):return "'"+v
        return v
    keys=list(dict.fromkeys(k for r in rows for k in r))
    buf=io.StringIO(newline="")
    w=csv.DictWriter(buf,fieldnames=keys)
    w.writeheader()
    for row in rows:w.writerow({k:safe(v) for k,v in row.items()})
    return buf.getvalue().encode("utf-8-sig")

def signal_csv(records):
    rows=[]
    for r in records:
        q=r["signal"];ex=r.get("execution",{});x=r.get("paper_exit",{})
        rows.append(dict(id=r["id"],symbol=r["symbol"],feed=r["source"],close_utc=r["time"],issued_utc=r["issued"],
            delivery=r["delivery"],profile=r["profile"],route=q["route"],direction=q["direction"],
            entry=q["entry"],sl=q["sl"],tp=q["tp2"],lot=q["lot"],risk=q["risk_usd"],stop_reason=q["sl_reason"],
            target_reason=q["tp_reason"],reasons=" | ".join(q["reasons"]),session=r["session"],h1=r["h1"],
            candle=r["candle"],area=area_text(r),news=r["news"],paper_exit=x.get("exit"),
            paper_reason=x.get("reason"),paper_pnl=x.get("pnl"),paper_time=x.get("closed"),
            execution=ex.get("source","No linked trade"),position=ex.get("pid"),fill_time=ex.get("at"),
            fill_price=ex.get("entry"),lots=ex.get("lot"),exit_price=ex.get("exit"),exit_time=ex.get("closed"),
            reported_net=ex.get("net"),notes=json.dumps(r["notes"],ensure_ascii=False)))
    return io.BytesIO(csv_bytes(rows))

def report_pdf(records):
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    from reportlab.lib.colors import HexColor
    from reportlab.lib.utils import simpleSplit
    result=io.BytesIO()
    doc=canvas.Canvas(result,pagesize=(595,842),pageCompression=1)
    doc.setTitle("Signal journal | M5 | paper and execution history")
    navy,teal,muted,cream="#11263b","#007763","#516679","#eef4f6"
    def label(x,y,s,size=10,col=navy,bold=False,right=False):
        doc.setFillColor(HexColor(col));doc.setFont("Helvetica-Bold" if bold else "Helvetica",size)
        (doc.drawRightString if right else doc.drawString)(x,y,clean(s))
    def rectangle(x,y,w,h,col):
        doc.setFillColor(HexColor(col));doc.rect(x,y,w,h,stroke=0,fill=1)
    def page(r,extra=False):
        rectangle(0,799,595,43,navy)
        label(28,815,"07   /   M5     SIGNAL JOURNAL",10,"#ffffff",True)
        label(566,815,("HISTORICAL REPLAY" if r["test"] else "PAPER ALERT")+"     /     "+r["id"],9,"#93e4d7",True,True)
        rectangle(28,37,539,1,"#c3d4da")
        label(28,21,"IST (UTC +05:30)    /    Model prices are estimates. Check original broker records.",8,muted)
        label(566,21,"PAGE   "+str(doc.getPageNumber()),8,teal,True,True)
        return 773
    for r in records:
        q=r["signal"];x=r.get("paper_exit")
        side="LONG" if q["direction"]=="BUY" else "SHORT"
        y=page(r)
        label(28,765,r["symbol"]+"    "+side,21,navy,True)
        label(566,770,local(r["time"])+" IST",12,teal,True,True)
        label(566,753,q["setup_source"]+"   /   "+q["route"].upper()+"   /   "+r["delivery"].upper(),8.5,muted,True,True)
        rectangle(28,689,539,49,cream)
        for i,(title,num) in enumerate([("ENTRY",q["entry"]),("STOP",q["sl"]),("TARGET",q["tp2"]),("LOTS",q["lot"]),("EST. RISK",f"${q['risk_usd']:.2f}")]):
            label(39+106*i,720,title,8,muted,True)
            label(39+106*i,702,str(num) if i>=3 else f"{num:.2f}",12.5,teal if i==2 else navy,True)
        doc.drawImage(ImageReader(chart(r)),28,416,width=539,height=261.5)
        y=397
        def ensure(lines):
            nonlocal y
            if y-lines<45:doc.showPage();y=page(r,True)
        def section(title,lines):
            nonlocal y
            ensure(36)
            label(28,y,title.upper(),9.2,teal,True);y-=14
            for line in lines:
                for frag in simpleSplit(clean(line),"Helvetica",9.4,537):
                    ensure(11)
                    label(28,y,frag,9.4)
                    y-=11.7
            y-=7
        lines=[]
        for ts,o,h,l,c in r["bars"][-2:]:
            lines.append(f"{local(ts)[-5:]} open    O {o:.{r['decimals']}f}    H {h:.{r['decimals']}f}    L {l:.{r['decimals']}f}    C {c:.{r['decimals']}f}")
        section("01    Candle close and setup",lines+[r["candle"]+f"   |   H1 range position {r['pos']}%   |   ATR {r['atr']}",
            plain_rule(r)," + ".join(q["reasons"]),area_text(r)])
        section("02    Model plan and levels",[
            q["sl_reason"]+" with volatility buffer. Target based on "+q["tp_reason"]+f"   |   {q['actual_rr']:.2f}R gross.",
            f"Trail check {q['tp1']:.2f} at M5 close. Spread input {r['spread']:.4f}. {r['news']}.",
            "   /   ".join(f"{n} {v:.2f}" for n,v,rank in r["levels"] if rank==1)])
        events=[f"Created {local(r['issued'],True)} IST. Zone interval measures candle time only."]
        for item in r["events"]:events.append(f"{local(item['at'],True)}  {item['event']}")
        if x and x["reason"]=="END_MARK":events.append(f"Unresolved at test end. Estimated USD {x['pnl']:+.2f} excluded from win rate.")
        elif x:events.append(f"{local(x['closed'])} IST   |   {x['reason']} at {x['exit']:.4f}   |   simulated USD {x['pnl']:+.2f}. Bar end time.")
        else:events.append("Paper exit pending.")
        section("03    Signal timeline and simulated outcome",events)
        section("04    Execution evidence",execution_lines(r))
        if r["notes"]:section("Trader notes / entered later",[local(d["at"],True)+" IST  "+(d["text"] if d["text"].isascii() else "Unicode note saved in /csv and /archive") for d in r["notes"]])
        if r.get("audit"):
            doc.showPage()
            y=page(r,True)
            label(28,761,"Why this signal qualified",18,navy,True)
            label(565,762,"    /    ".join(dict.fromkeys([r["profile"].upper(),q["route"].upper(),side])),10,teal,True,True)
            y=737
            for heading,items in r["audit"]:section(heading,items)
            if x and x.get("reason")!="END_MARK":
                why={"STOP":"Initial stop touched.","STOP_GAP":"Price opened through the stop.","TRAIL":"Adjusted stop touched before the target.","TARGET":"Target reached."}
                held=(pd.Timestamp(x["closed"])-pd.Timestamp(r["time"])).total_seconds()/60
                section("07   Exit review   /   simulation only",[
                    f"{why.get(x['reason'],x['reason'])} {held:.0f} min from signal to exit bar close. Intrabar execution time unknown.",
                    f"Net USD {x['pnl']:+.2f} divided by reserved risk USD {x['risk']:.2f} = {x['net_r']:+.3f} net R. Chart shows only information available at entry."])
        else:section("Legacy record",["Detailed checks were not stored at signal time. No missing checks have been reconstructed."])
        doc.showPage()
    doc.save()
    result.seek(0)
    return result



def entered_time(value):
    stamp=pd.Timestamp(value)
    if pd.isna(stamp):raise ValueError("Use date and time")
    if stamp.tzinfo is None:stamp=stamp.tz_localize(IST)
    stamp=stamp.tz_convert("UTC")
    if stamp>pd.Timestamp(utc_now())+pd.Timedelta(seconds=3):raise ValueError("Future time")
    return stamp

def manual_entry(r,args):
    if r.get("execution") or r["test"]:raise ValueError("Already linked or a replay")
    if len(args)!=3:raise ValueError("Use /fill ID PRICE LOT YYYY-MM-DDTHH:MM:SS in IST")
    price,lot=map(positive,args[:2])
    when=entered_time(args[2])
    if when<pd.Timestamp(r["issued"]):raise ValueError("Entry preceded the alert")
    r["execution"]=dict(source="Manual log / unverified",entry=price,lot=lot,at=when.isoformat(),logged=utc_now().isoformat())

def manual_exit(r,args):
    ex=r.get("execution",{})
    if not ex.get("source","").startswith("Manual") or "exit" in ex:raise ValueError("Open manual /fill needed first")
    if len(args)!=3:raise ValueError("Use /exit ID PRICE NET_USD YYYY-MM-DDTHH:MM:SS in IST")
    when=entered_time(args[2])
    if when<pd.Timestamp(ex["at"]):raise ValueError("Exit preceded entry")
    ex.update(exit=positive(args[0]),net=number(args[1]),closed=when.isoformat(),exit_logged=utc_now().isoformat())

def link_deals(b,r,pid):
    if r["test"] or FEED!="mt5":raise ValueError("Use /fill for manual logs in proxy mode")
    if not pid.isdigit() or int(pid)<=0:raise ValueError("Use an MT5 position ID")
    pid=str(int(pid))
    if r.get("execution",{}).get("pid",pid)!=pid or (r.get("execution") and "pid" not in r["execution"]):
        raise ValueError("Signal already linked to another record")
    if any(v["id"]!=r["id"] and v.get("execution",{}).get("pid")==pid for v in b["records"].values()):
        raise ValueError("This position is already linked")
    api=terminal()
    if b["account"]!=identity:raise ValueError("Wrong account")
    deals=api.history_deals_get(position=int(pid))
    if not deals:raise ValueError("No history for this MT5 POSITION_ID")
    direction=api.DEAL_TYPE_BUY if r["signal"]["direction"]=="BUY" else api.DEAL_TYPE_SELL
    rows=[]
    for d in sorted(deals,key=lambda d:d.time_msc):
        if d.symbol!=SYMBOL[r["symbol"]] or str(d.position_id)!=pid:raise ValueError("Symbol or position mismatch")
        if d.entry not in (api.DEAL_ENTRY_IN,api.DEAL_ENTRY_OUT,getattr(api,"DEAL_ENTRY_OUT_BY",3)):
            raise ValueError("Reversal or complex position. Keep the original statement.")
        incoming=d.entry==api.DEAL_ENTRY_IN
        if (d.type not in (api.DEAL_TYPE_BUY,api.DEAL_TYPE_SELL)) or (d.type==direction)!=incoming:
            raise ValueError("Direction mismatch")
        ts=pd.to_datetime(d.time_msc,unit="ms",utc=True)
        if ts>pd.Timestamp(utc_now())+pd.Timedelta(seconds=5):raise ValueError("Future timestamp. Check MT5 and computer clocks.")
        if ts<pd.Timestamp(r["issued"]):raise ValueError("Position predates alert")
        rows.append(dict(id=str(d.ticket),at=ts.isoformat(),kind="IN" if incoming else "OUT",lot=positive(d.volume),
            price=positive(d.price),profit=number(d.profit),commission=number(d.commission),swap=number(d.swap),fee=number(d.fee)))
    ins=[d for d in rows if d["kind"]=="IN"]
    outs=[d for d in rows if d["kind"]=="OUT"]
    def vol(a):return sum(x["lot"] for x in a)
    def vwap(a):return round(sum(x["lot"]*x["price"] for x in a)/vol(a),6)
    if not ins or vol(outs)>vol(ins)+1e-7:raise ValueError("Incomplete deals")
    ex=dict(source="MT5 history / user-linked position",pid=pid,at=ins[0]["at"],entry=vwap(ins),
            lot=round(vol(ins),6),deals=rows,logged=utc_now().isoformat(),remaining=round(vol(ins)-vol(outs),6))
    ex["net"]=round(sum(sum(d[k] for k in ("profit","commission","swap","fee")) for d in rows),2)
    if abs(ex["remaining"])<1e-7:ex.update(exit=vwap(outs),closed=outs[-1]["at"])
    r["execution"]=ex

def execution_lines(r):
    ex=r.get("execution")
    if not ex:return ["No execution linked. The paper setup does not confirm an MT5 trade."]
    lag=(pd.Timestamp(ex["at"])-pd.Timestamp(r["issued"])).total_seconds()
    parts=[ex["source"]+"  |  recorded "+local(ex["logged"],True)+" IST",
        f"First fill {local(ex['at'],True)} IST  |  avg {ex['entry']:.4f}  |  {ex['lot']:g} lot  |  signal to fill {lag:.1f} s",
        f"Entry difference {ex['entry']-r['signal']['entry']:+.4f} vs model. Time includes delivery and execution."]
    if "closed" in ex:parts.append(f"Exit {local(ex['closed'],True)} IST  |  avg {ex['exit']:.4f}  |  recorded net USD {ex['net']:+.2f}")
    else:parts.append("Open or no exit linked. Refresh /link after close for MT5 history.")
    if "pid" in ex:
        parts.append("Position "+ex["pid"]+"  |  linked deals only, external charges may differ.")
        for d in ex["deals"]:
            parts.append(f"#{d['id']}  {local(d['at'],True)}  {d['kind']} {d['lot']:g} @ {d['price']:.5f}   P/L {d['profit']:+.2f}   commission {d['commission']:+.2f}   swap {d['swap']:+.2f}   fee {d['fee']:+.2f}")
    return parts



STATE=Path(os.environ.get("BOT_STATE_PATH") or "private/journal5.json")
CLOUD=os.getenv("GH_PERSIST")=="1"
cloud_sha=None
state_digest=None
branch="private-paper-journal-v2"
def gh(method,path,**kwargs):
    repo=os.environ["GITHUB_REPOSITORY"]
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+",repo):raise ValueError("Invalid repository")
    accept=kwargs.pop("accept","application/vnd.github+json")
    r=HTTP_SESSION.request(method,"https://api.github.com/repos/"+repo+path,
        headers={"Authorization":"Bearer "+os.environ["GH_TOKEN"],"Accept":accept},timeout=20,**kwargs)
    if r.status_code>=400 and not (method=="GET" and r.status_code==404):
        raise RuntimeError("Encrypted journal unavailable, GitHub status "+str(r.status_code))
    return r

def cipher():
    from cryptography.fernet import Fernet
    key=os.environ["STATE_KEY"]
    if len(key)<32:raise RuntimeError("Use a random STATE_KEY of at least 32 characters")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))

def cloud_read():
    global cloud_sha
    if gh("GET","").json().get("private") is not True:raise RuntimeError("Use a private repository")
    cipher()
    first=os.getenv("FIRST_RUN","false").lower()=="true"
    ref=gh("GET","/git/ref/heads/"+branch)
    if ref.status_code==404:
        if not first:raise RuntimeError("Journal branch missing. FIRST_RUN only for a new installation.")
        gh("POST","/git/refs",json={"ref":"refs/heads/"+branch,"sha":os.environ["GITHUB_SHA"]})
    p="/contents/journal5.enc"
    r=gh("GET",p,params={"ref":branch})
    if r.status_code==404:
        if not first:raise RuntimeError("Journal missing. Restore your previous state.")
        cloud_sha=None
        return None
    cloud_sha=r.json()["sha"]
    raw=gh("GET",p,params={"ref":branch},accept="application/vnd.github.raw+json").content
    return zlib.decompress(cipher().decrypt(raw))

def save_state(b):
    global state_digest,cloud_sha
    raw=json.dumps(b,allow_nan=False,default=lambda x:x.item(),separators=(",",":")).encode()
    digest=hashlib.sha256(raw).digest()
    if state_digest==digest:return
    try:
        if CLOUD:
            token=cipher().encrypt(zlib.compress(raw))
            obj={"branch":branch,"message":"Save encrypted paper journal [skip ci]",
                 "content":base64.b64encode(token).decode()}
            if cloud_sha:obj["sha"]=cloud_sha
            reply=gh("PUT","/contents/journal5.enc",json=obj)
            cloud_sha=reply.json()["content"]["sha"]
        else:
            STATE.parent.mkdir(parents=True,exist_ok=True)
            tmp=STATE.with_suffix(".new")
            with tmp.open("wb") as f:f.write(raw);f.flush();os.fsync(f.fileno())
            os.replace(tmp,STATE)
        state_digest=digest
    except Exception as e:
        # Never continue trading simulations with a stale or conflicting journal.
        send_tg_message("Journal save failed. Scanner stopped. Check disk or GitHub permissions before restart.")
        raise SystemExit("Journal write failed: "+type(e).__name__) from None

def load_state():
    if FEED=="mt5":init_specs()
    raw=cloud_read() if CLOUD else (STATE.read_bytes() if STATE.exists() else None)
    if raw:
        b=json.loads(raw)
        if b.get("version")!=2 or not opening_book().keys()<=b.keys() or not set(b["positions"])<=set(ACTIVE):
            raise ValueError("Invalid or old state. Keep your previous journal separate.")
        if b["feed"]!=FEED or b["account"]!=identity or b["symbols"]!={k:SYMBOL[k] for k in ACTIVE}:
            raise ValueError("Account, symbols or feed changed. Verify settings and existing positions.")
        for key in ("balance","equity","anchor"):positive(b[key])
    else:
        b=dict(opening_book(),version=2,records={},feed=FEED,account=identity,symbols={k:SYMBOL[k] for k in ACTIVE})
    if b.get("trailing")!=TRAIL_MODE and b["positions"]:raise ValueError("Wait for paper exits before changing TRAIL_MODE")
    b["trailing"]=TRAIL_MODE
    save_state(b)
    return b

def remaining(b,pk,t):
    budget,reason=available(b,pk,t)
    manual=b.get("manual")
    if manual:
        # A manual snapshot can reduce available risk. It cannot increase the paper limit.
        if manual["day"]!=b["day"]:
            return 0., "Refresh manual snapshot with /account"
        other=dict(b,anchor=manual["anchor"],balance=manual["balance"],equity=manual["equity"])
        limit,why=risk_budget(other)
        if other["daily_lock"]: b["daily_lock"]=True
        if other["total_lock"]: b["total_lock"]=True
        if limit<budget: return limit,"Manual snapshot: "+why
    return budget,reason



HELP="""MT5 journal | Telegram paper only
/chart gold  /chart btc   Latest closed M5 + levels
/chart ID   Original setup at signal time
/why   Last signal logic   /why btc   /why ID
/status   Current block reasons, paper limits
/list   Recent signal IDs   /stats   Paper results
/report last   /report ID   PDF with checks   /report today   /report 7d
/csv all   Journal   /archive   Detailed JSON with candles
/compare 65   Compare exits + costs on both markets
/backtest 65 retest2   /backtest 65 retest   MT5 replay
/backtest 1   Proxy (short history only)
/link ID POSITION_ID   Import matching MT5 deals, repeat after close
/fill ID PRICE LOT 2026-07-23T19:53:10
/exit ID PRICE NET_USD 2026-07-23T20:15:00
/note ID your reason   Use Hinglish for PDF
/account START_HIGH BALANCE EQUITY   Optional USD snapshot
Time inputs IST. No order, SL or account changes."""

def status_text(b):
    cap,why=risk_budget(b)
    manual=b.get("manual")
    if manual:
        if manual["day"]!=b["day"]:cap,why=0,"Refresh /account"
        else:
            c,w=risk_budget(dict(b,anchor=manual["anchor"],balance=manual["balance"],equity=manual["equity"]))
            if c<cap:cap,why=c,"Manual "+w
    open_p=", ".join(k+" "+p["direction"] for k,p in b["positions"].items()) or "none"
    return (f"{FEED.upper()} / {PROFILE} / {TRAIL_MODE} / paper only\nSignals {b['count']}/4 | losses {b['losses']}/{MAX_LOSSES_PER_DAY}\n"
        f"Paper equity USD {b['equity']:.2f}, day {b['equity']-b['anchor']:+.2f}\n"
        f"Risk cap USD {cap:.2f} ({why}) | open {open_p}\n"
        f"Model daily limit {daily_limit(b['anchor']):.2f}, pause {daily_stop(b['anchor']):.2f}. Total 500, pause 400.\n"
        f"Reset {RESET_CLOCK} {RESET_ZONE}. No account protection. Check dashboard.\n"+
        "\n".join(k+" | "+v for k,v in reasons.items()))

def export_job(records):
    try:
        for i in range(0,len(records),20):
            batch=records[i:i+20]
            send_file("Journal_"+batch[0]["id"]+".pdf",report_pdf(batch),"application/pdf",
                      f"Paper journal | {i+1}-{i+len(batch)} of {len(records)}. Review execution evidence separately.")
    except Exception as e:send_tg_message("Export failed. "+esc(read_error(e)))

def select_records(b,key):
    records=list(b["records"].values())
    if key in ("today","aaj"):records=[r for r in records if r["day"]==firm_day(utc_now()).isoformat()]
    elif re.fullmatch("[1-9][0-9]{0,2}d",key):
        start=pd.Timestamp(utc_now())-pd.Timedelta(days=int(key[:-1]))
        records=[r for r in records if pd.Timestamp(r["time"])>=start]
    elif key!="all":records=[get_record(b,key)]
    if not records:raise ValueError("No alerts in this range. Use /list")
    return records

def command(b,txt):
    global report_job
    parts=txt.strip().split()
    if not parts:return
    cmd=parts[0].split("@")[0].lstrip("/").lower()
    args=parts[1:]
    ref=args[0] if args else ""
    if cmd in ("start","help"):return send_tg_message(HELP)
    if cmd in ("status","scan","reset"):return send_tg_message(esc(status_text(b)))
    if cmd=="account":
        if len(args)!=3:raise ValueError("Use /account START_HIGH BALANCE EQUITY (USD). Refresh daily and after changes.")
        anchor,bal,eq=map(positive,args)
        if max(anchor,bal,eq)>50000:raise ValueError("Check USD amounts")
        b["manual"]=dict(day=firm_day(utc_now()).isoformat(),anchor=anchor,balance=bal,equity=eq,time=utc_now().isoformat())
        check=dict(b,anchor=anchor,balance=bal,equity=eq);risk_budget(check)
        b.update(daily_lock=check["daily_lock"],total_lock=check["total_lock"])
        save_state(b)
        return send_tg_message(esc(status_text(b)))
    if cmd in ("why","logic"):
        if not b["records"]:return send_tg_message(esc(status_text(b)))
        r=get_record(b,ref)
        return send_tg_message(esc(why_text(r)+"\nCurrent scan | "+reasons[r["symbol"]]))
    if cmd in ("gold","btc","xauusd","btcusd","chart","all","smc","ict"):
        key=cmd if asset(cmd) else ref
        if cmd=="chart" and not asset(key):
            r=get_record(b,key)
            return send_tg_photo(esc(r["id"]+" / frozen model chart / "+r["source"]),chart(r))
        for pk in ([asset(key)] if asset(key) else ACTIVE):
            try:
                if pk not in ACTIVE:raise ValueError("Disabled in SYMBOLS")
                try:
                    snap=market_snapshot(pk,get_market(pk,utc_now()))
                    mode="Latest closed M5"
                except Exception:
                    if pk not in ohlc_cache:raise
                    snap=market_snapshot(pk,ohlc_cache[pk][1]);mode="STALE / last cached M5"
                r=freeze(snap)
                levels=" | ".join(f"{n} {v:.2f}" for n,v,p in r["levels"] if p==1)
                note=f"{mode} / {pk} / {r['source']}\n{r['candle']}\nMajor levels | {levels}\n{reasons[pk]}\n/chart ID for the entry plan"
                send_tg_photo(esc(note),chart(r))
            except Exception as e:send_tg_message(esc(pk+" | "+read_error(e)))
        return
    if cmd=="list":
        lines=[r["id"]+"  "+r["symbol"]+" "+r["signal"]["direction"]+"  "+local(r["time"])+" IST" for r in list(b["records"].values())[-15:]]
        return send_tg_message("\n".join(lines[::-1]) or "No alerts yet.")
    if cmd=="stats":
        lines=["Paper outcomes / all saved signals, including delivery failures"]
        for route in sorted(set(r.get("profile","legacy") for r in b["records"].values())):
            lines.append(route.upper())
            for pk in ACTIVE:
                v=[r["paper_exit"]["pnl"] for r in b["records"].values() if r.get("paper_exit") and r["symbol"]==pk and r.get("profile","legacy")==route]
                if v:
                    won=[x for x in v if x>0]
                    lost=[x for x in v if x<0]
                    lines.append(f"{pk} | {len(won)}/{len(v)} profitable ({100*len(won)/len(v):.2f}%) | USD {sum(v):+.2f} | avg win {sum(won)/max(len(won),1):.2f}, avg loss {sum(lost)/max(len(lost),1):.2f}")
        counts=Counter(r["day"] for r in b["records"].values())
        lines.append(f"{sum(v>=4 for v in counts.values())} days with four signals. See /csv all")
        return send_tg_message("\n".join(lines))
    if cmd in ("report","csv","archive"):
        rec=select_records(b,(ref or ("7d" if cmd=="report" else "all")).lower())
        if cmd=="csv":return send_file("Journal.csv",signal_csv(rec),"text/csv")
        raw=json.dumps(rec,ensure_ascii=False,default=lambda x:x.item(),allow_nan=False)
        if cmd=="archive":return send_file("Signal_evidence.json",io.BytesIO(raw.encode()),"application/json")
        if report_job and not report_job.done():raise ValueError("One export or replay is already running")
        report_job=EXECUTOR.submit(export_job,json.loads(raw))
        return
    if cmd in ("link","fill","exit","note"):
        if not ref or ref.upper() not in b["records"]:raise ValueError("Use /list for the exact signal ID")
        r=b["records"][ref.upper()]
        if cmd=="link":
            if len(args)!=2:raise ValueError("Use /link ID MT5_POSITION_ID")
            link_deals(b,r,args[1])
        elif cmd=="fill":manual_entry(r,args[1:])
        elif cmd=="exit":manual_exit(r,args[1:])
        else:
            if len(args)<2:raise ValueError("Use /note ID your own reason")
            note=txt.split(None,2)[2].strip()
            if len(note)>900:raise ValueError("Use up to 900 characters per note.")
            r["notes"].append(dict(at=utc_now().isoformat(),text=note))
        save_state(b)
        return send_tg_message("Saved. Paper limits unchanged. /report "+r["id"])
    if cmd=="compare":return backtest(args,True)
    if cmd=="backtest":return backtest(args)
    send_tg_message("Use /help")

def poll(b):
    r=TELEGRAM_SESSION.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
        params={"offset":b.get("offset",0),"timeout":3},timeout=10).json()
    if not r.get("ok"):raise RuntimeError("Check Telegram. Use one polling process per token.")
    for upd in r["result"]:
        msg=upd.get("message",{});chat=msg.get("chat",{})
        b["offset"]=int(upd["update_id"])+1
        if chat.get("type")!="private" or str(chat.get("id"))!=CHAT_ID or str(msg.get("from",{}).get("id"))!=CHAT_ID:continue
        if abs(time.time()-msg.get("date",0))>180:continue
        try:command(b,msg.get("text",""))
        except Exception as e:send_tg_message("Command | "+esc(read_error(e)))
    if r["result"]:save_state(b)



def update_paper(b,markets):
    events={}
    for pk,p in list(b["positions"].items()):
        if pk not in markets:continue
        df,_,_,src,_=markets[pk]
        begin=pd.Timestamp(p["through"])
        if p["source"]!=src or begin<df.index[0]:raise ValueError("Open signal history incomplete or feed changed for "+pk)
        for ts,v in df.loc[begin:,["Open","High","Low","Close"]].iterrows():
            events.setdefault(ts,{})[pk]=v.to_numpy(dtype=float)
    alerts=[]
    for ts,group in sorted(events.items()):
        if not b["day"] or firm_day(ts).isoformat()>=b["day"]:roll_day(b,ts)
        for pk,bar in group.items():
            if pk not in b["positions"]:continue
            p=b["positions"][pk];r=b["records"][p["id"]]
            old=p["sl"]
            if FEED=="mt5":bar=bar+ASSETS[pk]["spread_cost"]/2
            # High and low of the first partial bar may predate a live alert.
            if ts==pd.Timestamp(p["opened"]):bar=np.repeat(bar[-1],4)
            px,why=bar_exit(p,bar,ASSETS[pk])
            p["through"]=(ts+FIVE).isoformat()
            if px is not None:
                x=close_paper(b,pk,px,why,ts+FIVE)
                r["paper_exit"]=x
                alerts.append(f"{r['id']} | Paper {why} at {px:.2f} | USD {x['pnl']:+.2f} | {local(ts+FIVE)} IST. /report {r['id']}")
            elif p["sl"]!=old:
                r["events"].append(dict(at=(ts+FIVE).isoformat(),event=f"Model trail SL to {p['sl']:.2f}"))
                if utc_now()-(ts+FIVE)<FIVE:alerts.append(f"{r['id']} | Paper SL now {p['sl']:.2f}. MT5 unchanged.")
        mark_book(b);risk_budget(b)
    mark_book(b)
    return alerts

def scan_markets(b):
    now=utc_now();bucket=pd.Timestamp(now).floor("5min")
    markets={}
    for pk in ACTIVE:
        if pk==GOLD and not is_gold_market_open(now) and pk not in b["positions"]:
            reasons[pk]="Closed / rollover"
            continue
        try:markets[pk]=get_market(pk,now)
        except Exception as e:reasons[pk]=read_error(e)
    # Fetch a longer broker history for a restart after several days away.
    if FEED=="mt5":
        for pk,p in b["positions"].items():
            if pk not in markets:continue
            begin=pd.Timestamp(p["through"])
            if markets[pk][0].index[0]>begin:
                full=mt_bars(pk,bucket,min(180,(bucket-begin).days+1))
                markets[pk]=(full,*markets[pk][1:])
    notices=update_paper(b,markets)
    roll_day(b,now);risk_budget(b);save_state(b)
    for msg in notices:send_tg_message(esc(msg))
    if any(k not in markets and (k!=GOLD or is_gold_market_open(now)) for k in b["positions"]):
        for k in markets:reasons[k]="Missing feed for open paper signal"
        return
    for pk,data in markets.items():
        cap,why=remaining(b,pk,bucket)
        if cap<=0:reasons[pk]=why;continue
        if recent.get(pk)==bucket:continue
        if not 0<=(utc_now()-bucket).total_seconds()<=90:
            reasons[pk]="Waiting for next M5 close"
            continue
        try:snap=market_snapshot(pk,data)
        except Exception as e:reasons[pk]=read_error(e);continue
        if FEED=="mt5":
            a=terminal().account_info()
            actual=min(positive(a.equity),positive(a.balance))
            # This secondary cap only reduces paper size. It cannot police manual trading.
            cap=min(cap,actual-4600,12 if actual<=4900 else 20)
            if b.get("manual"):cap=min(cap,actual-b["manual"]["anchor"]+daily_stop(b["manual"]["anchor"]))
            if cap<1:reasons[pk]="Terminal equity cushion too small";continue
        q,why=evaluate_master_smc_ict_signal(snap,cap)
        reasons[pk]=why
        recent[pk]=bucket
        if not q:continue
        if q["sl_dist"]-snap["spread"]<=ASSETS[pk].get("broker_min_stop",0):
            reasons[pk]="Broker minimum stop distance"
            continue
        ok,event=is_usd_news_clear()
        if not ok and event!="USD calendar unavailable":
            reasons[pk]="USD news +/-15 min | "+event
            continue
        news="USD calendar checked" if ok else "Calendar offline - verify news"
        if (utc_now()-bucket).total_seconds()>90:reasons[pk]="Signal stale";continue
        r=freeze(snap,q,utc_now(),news)
        book_details(r,b,cap)
        sid=r["id"]
        if sid in b["records"]:continue
        b["records"][sid]=r
        p=install_paper(b,pk,q,bucket,snap["feed_src"])
        p["id"]=sid
        mark_book(b);save_state(b)
        side="BUY / LONG" if q["direction"]=="BUY" else "SELL / SHORT"
        title=(f"PAPER RESEARCH / {PROFILE} | {pk} {side} | {sid}\n{local(bucket)} IST | {r['source']}\n"
            f"Model entry {q['entry']:.2f} | SL {q['sl']:.2f} | TP {q['tp2']:.2f}\n"
            f"{q['lot']:g} lots | est. risk USD {q['risk_usd']:.2f} | {q['actual_rr']:.2f}R gross\n"
            f"First trail check {q['tp1']:.2f}. {exit_description(q)}\n{r['candle']}\n{news}. Check your MT5 quote and limits. No orders.\n/why {sid}   /report {sid}")
        if (utc_now()-bucket).total_seconds()>90:
            r["delivery"]="expired before sending"
            save_state(b);continue
        delivered=send_tg_message(esc(title))
        r["delivery"]="text accepted" if delivered else "text unconfirmed"
        r["events"].append(dict(at=utc_now().isoformat(),event="Telegram "+r["delivery"]))
        save_state(b)
        try:
            send_tg_photo(esc(f"{sid} | {pk} {side} | {r['source']} | PAPER /why {sid}"),chart(r))
        except Exception as e:send_tg_message("Chart unavailable. Try /chart "+sid+" | "+esc(read_error(e)))

def main():
    ap=argparse.ArgumentParser(description="5K paper alerts. Reads MT5 locally or proxy markets. Never sends orders.")
    for key in ("gold","btc","start","until","out"):ap.add_argument("--"+key)
    ap.add_argument("--profile",choices=("duo","core","balanced","range","retest","retest2"),default=PROFILE)
    ap.add_argument("--cost-scale",type=float,default=1.)
    ap.add_argument("--mt5-replay",type=int,metavar="DAYS")
    ap.add_argument("--bid-csv",action="store_true",help="CSV holds Bid bars instead of midpoint proxy prices.")
    ap.add_argument("--self-test",action="store_true")
    ap.add_argument("--minutes",type=int,default=0,help="Optional clean exit after N minutes")
    a=ap.parse_args()
    if a.self_test:return self_test()
    if a.gold or a.btc or a.mt5_replay:
        if not .1<=a.cost_scale<=10:ap.error("Check cost scale")
        for v in ASSETS.values():
            for key in ("spread_cost","slip_cushion"):v[key]*=a.cost_scale
        if a.mt5_replay:
            if a.gold or a.btc or not 1<=a.mt5_replay<=180:ap.error("Use --mt5-replay DAYS (1-180) alone")
            init_specs();end=pd.Timestamp(utc_now()).floor("5min")
            data={pk:mt_bars(pk,end,a.mt5_replay) for pk in ACTIVE}
            start=end-pd.Timedelta(days=a.mt5_replay)
            source="MT5 historical Bid, assumed costs"
        else:
            data={k:read_bars(path) for k,path in ((GOLD,a.gold),(BTC,a.btc)) if path}
            if any(len(f)<=MIN_BARS for f in data.values()):ap.error("At least 241 valid rows per feed")
            start=max(f.index[MIN_BARS] for f in data.values())
            end=min(f.index[-1] for f in data.values())+FIVE
            source="Historical CSV / "+("Bid" if a.bid_csv else "mid proxy")
        if a.start:start=max(start,pd.to_datetime(a.start,utc=True))
        if a.until:end=min(end,pd.to_datetime(a.until,utc=True))
        if start>=end:ap.error("No overlapping histories after warm-up")
        m,rows=replay(data,a.profile,start,end,source,bool(a.mt5_replay or a.bid_csv))
        m.update(cost_scale=a.cost_scale,profile=a.profile,max_losses=MAX_LOSSES_PER_DAY)
        print(json.dumps({k:v for k,v in m.items() if k!="daily"},indent=2,default=float))
        if a.out:
            raw=simulation_zip(m,rows).getvalue() if a.out.endswith(".zip") else csv_bytes(rows)
            with open(a.out,"xb") as f:f.write(raw)
        return
    if a.start or a.until or a.out or a.profile!=PROFILE or a.cost_scale!=1 or a.bid_csv:ap.error("Use CSV or MT5 replay arguments")
    if not requests or plt is None:raise SystemExit("Install requirements.txt first")
    if not CHAT_ID.isdigit() or not BOT_TOKEN or BOT_TOKEN.startswith("YOUR_"):raise SystemExit("Configure BOT_TOKEN and your private CHAT_ID")
    if os.getenv("GITHUB_ACTIONS")=="true" and os.getenv("RUNNER_ENVIRONMENT")=="github-hosted" and not CLOUD:
        raise SystemExit("Use the supplied persistent workflow on GitHub-hosted runners.")
    b=load_state()
    if not send_tg_message(f"5K / {FEED.upper()} / {PROFILE} / Telegram paper only. No broker orders. /help /status"):
        raise SystemExit("Telegram connection failed. Check secrets and start the bot chat.")
    scan_at=0;warning=-1000;start=time.monotonic()
    while not a.minutes or time.monotonic()-start<a.minutes*60:
        try:
            if time.monotonic()>=scan_at:
                scan_at=time.monotonic()+18
                try:scan_markets(b)
                except Exception as e:
                    if time.monotonic()-warning>300:
                        send_tg_message("Scanner paused | "+esc(read_error(e)));warning=time.monotonic()
            poll(b)
        except KeyboardInterrupt:break
        except Exception as e:
            print("Connection issue",read_error(e),flush=True);time.sleep(10)
    save_state(b)
    if MT is not None:MT.shutdown()
    send_tg_message("Scanner session ended. Alerts paused until restart.")

def self_test():
    """Deterministic safety and replay checks. No sockets, files, tokens or Telegram."""
    checks=[]
    def check(name,condition):
        if not condition: raise AssertionError(name)
        checks.append(name)
    t=pd.Timestamp("2026-08-04 13:05",tz="UTC")
    b=opening_book()
    roll_day(b,t)
    check("paper only",not AUTO_TRADE_ENABLED)
    check("5K funding limits",STARTING_CAPITAL_USD==5000 and DAILY_STOP_LOSS_USD==200 and OVERALL_MAX_LOSS_USD==500)
    check("base budget available",risk_budget(b)[0]==20)
    check("no risk multiplication",risk_budget(dict(b,equity=5600,balance=5600))[0]<=20)
    check("loss defense",risk_budget(dict(b,losses=1))[0]==12)
    check("daily stop count",risk_budget(dict(b,losses=MAX_LOSSES_PER_DAY))[0]==0)
    check("four-signal stop",risk_budget(dict(b,count=4))[0]==0)
    check("floating loss pause",risk_budget(dict(b,equity=4880))[0]==0)
    check("total pause",risk_budget(dict(b,equity=4600,anchor=4600,balance=4600))[0]==0)
    check("pending pause",risk_budget(dict(b,pending={"x":1}))[0]==0)
    check("position budget",risk_budget(dict(b,positions={"x":{"risk_usd":35}}))[0]<=5)
    check("volume floor",mt_floor_volume(.02999)==.02 and mt_floor_volume(.009) is None)
    check("step multiple",mt_floor_volume(.049,.01,1,.02)==.04)
    check("min above max",mt_floor_volume(.09,.1,.05,.01) is None)
    for pk,price in [("XAU/USD",4200),("BTC/USD",70000)]:
        info=ASSETS[pk]
        for d in np.linspace(info["min_sl_dist"],info["max_sl_dist"],20):
            for cap in (2,12,20,40):
                lot,r=calc_lot_size_strict(pk,float(d),cap,entry=price)
                check("lot risk",0<=r<=min(20,cap) and (lot is None or lot>=.01))
    p={"entry":4000.,"initial_sl_dist":10.,"direction":"BUY","sl":3990.,"tp2":4023.,
       "lot":.01,"risk_usd":10.5,"setup_source":"test"}
    install_paper(b,"XAU/USD",p,t,"test")
    check("duplicate",available(b,"XAU/USD",t)[0]==0)
    value,why=bar_exit(p.copy(),(4000,4030,3980,3995),ASSETS["XAU/USD"])
    check("both prices stop first",why=="STOP" and value<3990)
    value,why=bar_exit(p.copy(),(3980,3999,3970,3992),ASSETS["XAU/USD"])
    check("gap stop",why=="STOP_GAP" and value<3980)
    row=close_paper(b,"XAU/USD",3996,"STOP",t+FIVE)
    check("small loss counted",row["pnl"]<0 and b["losses"]==1)
    check("cooldown",available(b,"XAU/USD",t+2*FIVE)[0]==0)
    check("trailing buy",proposed_stop(p,4015,3992,4016)>4000)
    q=dict(p,direction="SELL",sl=4010,tp2=3977)
    check("trailing sell",proposed_stop(q,3985,3984,4009)<4000)
    check("short stop first",bar_exit(q,(4000,4013,3970,4002),ASSETS["XAU/USD"])[1]=="STOP")
    b.update(total_lock=True,losses=2)
    roll_day(b,t+DAY)
    check("overall lock survives midnight",b["losses"]==0 and b["total_lock"])
    idx=pd.date_range(end=t+pd.Timedelta(hours=1),periods=370,freq="5min")
    z=np.arange(len(idx)); price=4100+np.sin(z/7)*12
    df=pd.DataFrame({"Open":price,"High":price+2,"Low":price-2,"Close":price+np.sin(z),"Volume":z+1},index=idx)
    snap=build_snapshot("XAU/USD",frames(df),t,price[-13],"test")
    check("only completed rows",snap["df_5m"].index[-1]==t-FIVE and
          snap["df_15m"].index[-1]+3*FIVE<=t and snap["df_1h"].index[-1]+12*FIVE<=t)
    df.loc[t:,"High"]=999999
    df.loc[t:,"Volume"]=999999
    altered=build_snapshot("XAU/USD",frames(df),t,price[-13],"test")
    check("no future leakage",all(snap[k]==altered[k] for k in ("amt","smc","ict","atr_5m")))
    check("missing last bar",build_snapshot("XAU/USD",frames(df.drop(t-FIVE)),t,4100,"test") is None)
    for profile in ("core","balanced"):
        snap["profile"]=profile
        evaluate_master_smc_ict_signal(snap,20,True)
    check("BTC quantity cap",calc_lot_size_strict("BTC/USD",400,20,entry=68000)[0] == .01)
    if TRAIL_MODE=="early":
        check("early lock",proposed_stop(p,4010,3992,4016)==4002.5)
        check("early sell lock",proposed_stop(q,3990,3980,4005)==3997.5)
    else:
        check("classic delay",proposed_stop(p,4010,3992,4016)==3990)
    check("no trail before close threshold",proposed_stop(p,4008,3992,4016)==3990)
    check("new report includes candles",len(freeze(snap)["bars"])==64)
    check("report bar precedes decision",pd.Timestamp(freeze(snap)["bars"][-1][0]) + FIVE==t)
    check("escape spreadsheet inputs",b"'=1+1" in csv_bytes([{"notes":"=1+1"}]))
    check("retest long 0.5R to 0.2R",proposed_stop(dict(p,trail_trigger=.5,trail_lock=.2),4005,3993,4006)==4002)
    check("retest short 0.5R to 0.2R",proposed_stop(dict(q,trail_trigger=.5,trail_lock=.2),3995,3994,4005)==3998)
    a=dict(atr=10.,high_age=3,high_line=4000.)
    check("retest qualifies",range_candidate(GOLD,(3999,4008,3998,4006),a))
    check("late retest rejected",not range_candidate(GOLD,(3999,4008,3998,4006),dict(a,high_age=7)))
    check("deep violation rejected",not range_candidate(GOLD,(3999,4008,3994,4006),a))
    check("no same candle retest",not range_candidate(GOLD,(3999,4008,3998,4006),dict(a,high_age=0)))
    check("small body rejected",not range_candidate(GOLD,(4005,4008,3998,4006),a))
    check("retest features are causal",range_features(df,"retest").loc[:t-FIVE].tail(1).equals(range_features(df.loc[:t-FIVE],"retest").tail(1)))
    pp=dict(p,trail_trigger=.75,trail_lock=.25,tp2=4020.)
    qq=dict(q,trail_trigger=.75,trail_lock=.25,tp2=3980.)
    check("retest2 waits",proposed_stop(pp,4007,3994,4008)==3990)
    check("retest2 long lock",proposed_stop(pp,4007.5,3994,4008)==4002.5)
    check("retest2 short lock",proposed_stop(qq,3992.5,3992,4002)==3997.5)
    check("retest2 second long stop",proposed_stop(pp,4018.5,4005,4019)==4009.5)
    check("retest2 second short stop",proposed_stop(qq,3981.5,3979,3993)==3990.5)
    check("tightened stop cannot loosen",proposed_stop(dict(pp,sl=4009.5),4010,4003,4018)==4009.5)
    check("retest2 2R target",bar_exit(pp.copy(),(4001,4021,3995,4020),ASSETS[GOLD])==(4020.,"TARGET"))
    check("retest2 causal features",range_features(df,"retest2").equals(range_features(df,"retest")))
    print(f"PASS · {len(checks)} offline checks · no orders or messages")


if __name__=="__main__":
    main()
