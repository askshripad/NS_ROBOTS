"""
Level-Based Intraday Trading — Backtest (step by step).

Single source of truth: NB_ILT/LEVEL_BASED_INTRADAY_TRADING.md
All strategy logic (levels, patterns, 8 blocks, SL/target) is from that document.
Data fetch: set BROKER=fyers or BROKER=angel in .env to use Fyers API or Angel One SmartAPI.

Steps:
  1. Fetch historical 5m data and current price (stock list, start–end date).
  2. Add 5C EMA and 15C EMA (doc §2.1).
  3. Find important levels (doc §4: Savitzky–Golay, peaks/troughs, grouping).
  4. From levels → imp_level, next_buy, next_sell (doc §2, §6).
  5+. Candle patterns (doc §5) and 8 condition blocks (doc §7), then exit (doc §8).
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime, time as dt_time
from typing import Any, Optional

import numpy as np
import pandas as pd
import pytz
import requests
from scipy.signal import find_peaks, savgol_filter

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_SCRIPT_DIR)
PROJECT_ROOT = os.path.dirname(_ROOT)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv

# Load .env before reading USE_DB and other config (project root first, then Backtest)
_env_path = os.path.join(PROJECT_ROOT, ".env")
if not os.path.isfile(_env_path):
    _env_path = os.path.join(_ROOT, ".env")
load_dotenv(dotenv_path=_env_path)

# Fyers (optional import)
fyersModel = None
FYERS_IMPORT_ERROR = None
try:
    from fyers_apiv3 import fyersModel as _fyersModel
    fyersModel = _fyersModel
except ImportError as exc:
    FYERS_IMPORT_ERROR = str(exc)

# Angel One SmartAPI (optional import)
SmartConnect = None
pyotp = None
ANGEL_IMPORT_ERROR = None
try:
    from SmartApi import SmartConnect  # smartapi-python
    import pyotp
except ImportError as exc:
    ANGEL_IMPORT_ERROR = str(exc)
ANGEL_AVAILABLE = SmartConnect is not None and pyotp is not None

# -----------------------------------------------------------------------------
# Config: dates/symbols (backtest run); strategy constants from doc §9
# -----------------------------------------------------------------------------
# Stock list: project root (same as pipeline). Fallback to Backtest/ if not in root.
STOCK_LIST_FILE = os.path.join(PROJECT_ROOT, "stock_list.txt")
if not os.path.isfile(STOCK_LIST_FILE):
    STOCK_LIST_FILE = os.path.join(_ROOT, "stock_list.txt")
START_DATE = "2026-02-19"
END_DATE = "2026-02-19"
INTERVAL_5M = "15m"
# Data source: "db" = SQLite (data/ohlcv15.db from pipeline); "broker" = Fyers/Angel API.
# Use USE_DB=1 when running backtest in parallel with pipeline/algo to avoid broker rate limits.
USE_DB = os.getenv("USE_DB", "0").strip().lower() in ("1", "true", "yes")

INITIAL_CAPITAL = 100000.0
RISK_PER_TRADE = 1000.0   # rupee risk per trade (used to size quantity)
# Brokerage model (round trip, BUY+SELL together) calibrated from your examples:
#  - ~₹150 for ~₹3L notional
#  - ~₹120 for ~₹2L notional
# Solving gives: base ≈ 60 + 30 × (notional / 1L).
BASE_BROKERAGE_ROUNDTRIP = 60.0      # fixed per trade (round trip)
BROKERAGE_PER_LAKH_ROUNDTRIP = 40.0  # per 1L notional (round trip)

# Level finding — doc §4 (Savitzky–Golay, find_peaks, group width)
SAVGOL_WINDOW = 21
SAVGOL_ORDER = 3
MAX_GROUP_WIDTH_MULTIPLIER = 0.006  # doc §9: group width = CP × this

# 8 blocks — doc §9
IMP_LEVEL_PROXIMITY_CONST = 0.002     # near level: |CP - imp| < CP × this
BUY_STOPLOSS_MULTIPLIER = 0.9975
SELL_STOPLOSS_MULTIPLIER = 1.0025
AVG_VOLUME_MULTIPLIER = 1.5          # breakout/breakdown: volume >= this × 5-bar avg
MIN_BUY_TARGET_MULTIPLIER = 1.0025   # when CP < 15C EMA (normal buy)
MIN_SELL_TARGET_MULTIPLIER = 0.9975  # when CP > 15C EMA (normal sell)
BREAKOUT_ENTRY_ABOVE_MULT = 1.002    # entry for breakout buy = imp_level × this
BREAKDOWN_ENTRY_BELOW_MULT = 0.998   # entry for breakdown sell = imp_level × this
STRONG_SIZE_MULTIPLIER = 1.5         # strong signals use 1.5× base risk
MAX_RR = 3.0                         # cap risk-reward at 3 (target so RR ≤ 3)
# Doji: body/range must be <= this (0.1 = 10%). Candle with body 33% of range (e.g. O=1057, C=1057.30, range=0.9) is NOT doji.
DOJI_BODY_RATIO_MAX = 0.1

# SignalType filter: only take trades for these (None = all). Substring match, e.g. ["STRONG BUY"]
TRADE_SIGNAL_TYPES = None  # e.g. ["STRONG BUY"] to trade only STRONG BUY; ["STRONG BUY", "STRONG SELL"] for both strong
#TRADE_SIGNAL_TYPES = ["STRONG BUY", "STRONG SELL"]

# Profitability filters (from backtest analysis; see NB_ILT/TRADE_ANALYSIS_11Feb26_SBIN.md):
# ALLOWED_TICKERS: if set, only these symbols (e.g. ["PETRONET", "PAGEIND"]). None = all.
ALLOWED_TICKERS = None
# TRADE_AFTER_TIME: no entry before this time (IST). "10:00" avoids noisy 9:xx entries (biggest PnL gain in SBIN Jan 2026). None = no filter.
TRADE_AFTER_TIME = None
# TRADE_BEFORE_TIME: no new entry at or after this time (IST), e.g. "14:30" so all entries are before 2:30 PM. None = no filter.
TRADE_BEFORE_TIME = "14:30"
# MARKET_CLOSE_TIME: force-close any open position at this time (IST), e.g. "15:00" for intraday. None = no forced close.
MARKET_CLOSE_TIME = "15:00"
# ONE_TRADE_PER_SYMBOL_PER_DAY: at most one new position per symbol per calendar day. Reduces overtrading and same-day SL chains.
ONE_TRADE_PER_SYMBOL_PER_DAY = False
# MIN_TARGET_PCT: skip trade if target is less than this % of entry (e.g. 0.5 = 0.5%). Trades with tiny target hit SL easily. None = no filter.
MIN_TARGET_PCT = 0.5
# MIN_CANDLE_RANGE_PCT: for doji/hammer/shooting star etc., candle range (H-L) must be >= this % of close, else pattern is ignored. None or 0 = disabled.
# E.g. 0.5 => range must be >= 0.5% of close (CYIENT 10:30: range 3.40 < 0.5% of 1011.70 => excluded).
MIN_CANDLE_RANGE_PCT = 0

ist_tz = pytz.timezone("Asia/Kolkata")

# Angel One: contract master cache and symbol-token cache
ANGEL_MASTER_URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
ANGEL_MASTER_FILE = os.path.join(_ROOT, "angel_contract_master.json")
ANGEL_MASTER_MAX_AGE_HOURS = 24
ANGEL_SYMBOL_TOKEN_CACHE: dict[tuple[str, str], tuple[str, str]] = {}

ANGEL_INTERVAL_MAP = {
    "5m": "FIVE_MINUTE",
    "15m": "FIFTEEN_MINUTE",
    "30m": "THIRTY_MINUTE",
    "60m": "ONE_HOUR",
    "1d": "ONE_DAY",
}

# Fyers resolution codes
FYERS_INTERVAL_MAP = {
    "5m": "5",
    "15m": "15",
    "30m": "30",
    "60m": "60",
    "1d": "D",
}


def resolve_fyers_symbol(symbol: str) -> str:
    """Convert ticker to Fyers symbol (e.g. SBIN -> NSE:SBIN-EQ)."""
    if ":" in symbol:
        return symbol
    return f"NSE:{symbol}-EQ"


def get_fyers_data(
    fyers: Any,
    ticker: str,
    interval: str,
    start_date: str,
    end_date: str,
) -> pd.DataFrame:
    """
    Fetch historical candles from Fyers API for one symbol.
    Returns DataFrame with index = Date (IST), columns = Open, High, Low, Close, Volume.
    """
    fyers_symbol = resolve_fyers_symbol(ticker)
    if interval not in FYERS_INTERVAL_MAP:
        print(f"Unsupported interval for Fyers: {interval}")
        return pd.DataFrame()
    data = {
        "symbol": fyers_symbol,
        "resolution": FYERS_INTERVAL_MAP[interval],
        "date_format": "1",
        "range_from": start_date,
        "range_to": end_date,
        "cont_flag": "1",
    }
    try:
        response = fyers.history(data=data)
    except Exception as e:
        print(f"Fyers API error for {ticker}: {e}")
        return pd.DataFrame()
    if response.get("code") != 200 or not response.get("candles"):
        print(f"Fyers error for {ticker} ({fyers_symbol}): {response.get('message', 'No candles')}")
        return pd.DataFrame()
    df = pd.DataFrame(response["candles"])
    df.rename(columns={0: "Date", 1: "Open", 2: "High", 3: "Low", 4: "Close", 5: "Volume"}, inplace=True)
    df["Date"] = pd.to_datetime(df["Date"], unit="s", utc=True).dt.tz_convert(ist_tz)
    df.set_index("Date", inplace=True)
    return df


def init_angel() -> Any:
    """Initialize Angel One SmartAPI session (requires ANGEL_* in .env)."""
    if not ANGEL_AVAILABLE:
        raise ImportError(
            "smartapi-python and pyotp required. "
            f"pip install smartapi-python pyotp. Error: {ANGEL_IMPORT_ERROR or 'unknown'}"
        )
    _env_path = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.isfile(_env_path):
        _env_path = os.path.join(_ROOT, ".env")
    load_dotenv(dotenv_path=_env_path)
    api_key = os.getenv("ANGEL_API_KEY")
    client_code = os.getenv("ANGEL_CLIENT_CODE")
    password = os.getenv("ANGEL_MPIN") or os.getenv("ANGEL_PASSWORD")
    totp_secret = os.getenv("ANGEL_TOTP_SECRET")
    if not all([api_key, client_code, password, totp_secret]):
        raise ValueError(
            "Set ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_MPIN (or ANGEL_PASSWORD), "
            "and ANGEL_TOTP_SECRET in .env"
        )
    smart_api = SmartConnect(api_key=api_key)
    totp_code = pyotp.TOTP(totp_secret).now()
    session = smart_api.generateSession(clientCode=client_code, password=password, totp=totp_code)
    if not session.get("status"):
        raise RuntimeError(session.get("message", "Angel login failed"))
    smart_api.getfeedToken()
    return smart_api


def _normalize_symbol(value: str) -> str:
    return "".join(ch for ch in value.upper() if ch.isalnum())


def load_contract_master() -> list[dict]:
    """Load Angel contract master (cache or download)."""
    if os.path.exists(ANGEL_MASTER_FILE):
        if time.time() - os.path.getmtime(ANGEL_MASTER_FILE) < ANGEL_MASTER_MAX_AGE_HOURS * 3600:
            try:
                with open(ANGEL_MASTER_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    try:
        r = requests.get(ANGEL_MASTER_URL, timeout=30)
        r.raise_for_status()
        data = r.json()
        with open(ANGEL_MASTER_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return data
    except Exception as e:
        print(f"Angel master load failed: {e}")
        return []


def find_token_in_master(exchange: str, search_text: str) -> tuple[Optional[str], Optional[str]]:
    """Find symboltoken and tradingsymbol in contract master (NSE equity: SBIN -> SBIN-EQ)."""
    master = load_contract_master()
    if not master:
        return None, None
    target = _normalize_symbol(search_text)
    exchange_upper = exchange.upper()
    for row in master:
        if (row.get("exch_seg") or "").upper() != exchange_upper:
            continue
        ts = (row.get("tradingsymbol") or row.get("symbol") or "").strip()
        if _normalize_symbol(ts) == target or (ts.endswith("-EQ") and _normalize_symbol(ts.replace("-EQ", "")) == target):
            token = row.get("symboltoken") or row.get("token")
            if token:
                return str(token), ts
    return None, None


def get_angel_symbol_token(smart_api: Any, ticker: str) -> tuple[Optional[str], Optional[str]]:
    """Resolve NSE equity ticker (e.g. SBIN) to symboltoken and tradingsymbol (SBIN-EQ)."""
    exchange = "NSE"
    search_text = f"{ticker.strip().upper()}-EQ"
    cache_key = (exchange, search_text)
    if cache_key in ANGEL_SYMBOL_TOKEN_CACHE:
        return ANGEL_SYMBOL_TOKEN_CACHE[cache_key]
    # Try searchScrip first
    try:
        resp = smart_api.searchScrip(exchange=exchange, searchscrip=search_text)
    except Exception as e:
        err = str(e).lower()
        if "rate" in err or "access" in err:
            time.sleep(2)
            resp = smart_api.searchScrip(exchange=exchange, searchscrip=search_text)
        else:
            print(f"Angel searchScrip error for {ticker}: {e}")
            resp = {}
    data = (resp or {}).get("data") or []
    if data:
        for row in data:
            if (row.get("tradingsymbol") or "").upper() == search_text:
                token, sym = row.get("symboltoken"), row.get("tradingsymbol")
                if token and sym:
                    ANGEL_SYMBOL_TOKEN_CACHE[cache_key] = (str(token), sym)
                    return str(token), sym
        first = data[0]
        token, sym = first.get("symboltoken"), first.get("tradingsymbol")
        if token and sym:
            ANGEL_SYMBOL_TOKEN_CACHE[cache_key] = (str(token), sym)
            return str(token), sym
    # Fallback to master file
    token, sym = find_token_in_master(exchange, search_text)
    if token and sym:
        ANGEL_SYMBOL_TOKEN_CACHE[cache_key] = (token, sym)
        return token, sym
    print(f"Angel: no token found for {ticker} ({search_text})")
    return None, None


def get_angel_data(
    smart_api: Any,
    ticker: str,
    interval: str,
    start_date: str,
    end_date: str,
) -> pd.DataFrame:
    """
    Fetch historical candles from Angel One SmartAPI for one NSE equity symbol.
    Returns DataFrame with index = Date (IST), columns = Open, High, Low, Close, Volume.
    """
    interval_key = ANGEL_INTERVAL_MAP.get(interval)
    if not interval_key:
        print(f"Unsupported interval for Angel: {interval}")
        return pd.DataFrame()
    symbol_token, trading_symbol = get_angel_symbol_token(smart_api, ticker)
    if not symbol_token:
        return pd.DataFrame()
    from_date = f"{start_date} 09:15"
    to_date = f"{end_date} 15:30"
    request_data = {
        "exchange": "NSE",
        "symboltoken": symbol_token,
        "interval": interval_key,
        "fromdate": from_date,
        "todate": to_date,
    }
    try:
        response = smart_api.getCandleData(request_data)
    except Exception as e:
        print(f"Angel getCandleData error for {ticker}: {e}")
        return pd.DataFrame()
    if not response.get("status") or not response.get("data"):
        print(f"Angel error for {ticker}: {response.get('message', 'No candles')}")
        return pd.DataFrame()
    df = pd.DataFrame(
        response["data"],
        columns=["Date", "Open", "High", "Low", "Close", "Volume"],
    )
    df["Date"] = pd.to_datetime(df["Date"])
    if df["Date"].dt.tz is None:
        df["Date"] = df["Date"].dt.tz_localize(ist_tz)
    else:
        df["Date"] = df["Date"].dt.tz_convert(ist_tz)
    df.set_index("Date", inplace=True)
    return df


def load_stock_list(path: str) -> list[str]:
    """Load ticker symbols from file (one per line, skip empty and # comments)."""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Stock list not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return [
            line.strip()
            for line in f
            if line.strip() and not line.strip().startswith("#")
        ]


def step1_load_from_db(
    tickers: list[str],
    start_date: str,
    end_date: str,
    interval: str = INTERVAL_5M,
    range_end_override: str | None = None,
) -> dict[str, dict]:
    """
    Load candles from pipeline SQLite (data/ohlcv15.db). Same return shape as step1_fetch_historical_and_current_price.
    Use USE_DB=True or env USE_DB=1 for validation against pipeline data.
    range_end_override: if set (e.g. live algo using current bar 3 min in), load only up to this ISO datetime.
    """
    from data.pipeline.db import load_candles_from_db as _load
    return _load(tickers, start_date, end_date, interval=interval, range_end_override=range_end_override)


def step1_fetch_historical_and_current_price(
    broker: str,
    api_client: Any,
    tickers: list[str],
    start_date: str,
    end_date: str,
    interval: str = INTERVAL_5M,
) -> dict[str, dict]:
    """
    For each ticker: fetch 5m historical data from the configured broker (Fyers or Angel One).
    broker: "fyers" or "angel". api_client: Fyers session or Angel smart_api.
    Returns: { ticker: { "df": DataFrame, "current_price": float, "rows": int, "from": str, "to": str } }
    """
    results = {}
    for ticker in tickers:
        if broker == "fyers":
            df = get_fyers_data(api_client, ticker, interval, start_date, end_date)
        else:
            df = get_angel_data(api_client, ticker, interval, start_date, end_date)
        if df.empty:
            results[ticker] = {"df": df, "current_price": None, "rows": 0, "from": None, "to": None}
            continue
        last_close = float(df["Close"].iloc[-1])
        results[ticker] = {
            "df": df,
            "current_price": last_close,
            "rows": len(df),
            "from": df.index.min().strftime("%Y-%m-%d %H:%M"),
            "to": df.index.max().strftime("%Y-%m-%d %H:%M"),
        }
    return results


# -----------------------------------------------------------------------------
# Step 2: Add 5C EMA and 15C EMA (level-based intraday)
# -----------------------------------------------------------------------------
def ema(series: pd.Series, period: int) -> pd.Series:
    """Exponential moving average."""
    return series.ewm(span=period, adjust=False).mean()


def add_emas(df_5m: pd.DataFrame) -> pd.DataFrame:
    """
    Add ema5_5c (5-period EMA on 5m close) and ema5_15c (5-period EMA on 15m close, mapped to 5m).
    Expects df with columns: datetime, open, high, low, close, volume (lowercase).
    """
    df = df_5m.copy()
    df["ema5_5c"] = ema(df["close"], 5).round(2)
    df5 = df.set_index("datetime")
    df15 = df5.resample("15min", label="left").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum",
    }).dropna()
    df15["ema5_15c"] = ema(df15["close"], 5).round(2)
    try:
        key_15 = df5.index.floor("15min")
    except Exception:
        key_15 = df5.index
    ema15_at_5m = key_15.map(df15["ema5_15c"])
    if ema15_at_5m.isna().any():
        ema15_at_5m = ema15_at_5m.ffill().bfill()
    df5["ema5_15c"] = ema15_at_5m.round(2).values
    return df5.reset_index()


def _df_to_standard_5m(df_raw: pd.DataFrame) -> pd.DataFrame:
    """Convert broker df (index=Date, Open/High/...) to standard 5m (datetime, open/close/...)."""
    df = df_raw.reset_index()
    df = df.rename(columns={
        "Date": "datetime",
        "Open": "open", "High": "high", "Low": "low", "Close": "close", "Volume": "volume",
    })
    return df


# -----------------------------------------------------------------------------
# Step 3: Find important levels (peaks/troughs on smoothed close, then group)
# -----------------------------------------------------------------------------
def find_important_levels(
    close_series: pd.Series,
    current_price: float,
    max_group_width_mult: float = MAX_GROUP_WIDTH_MULTIPLIER,
) -> list[float]:
    """
    Return sorted list of important price levels (support/resistance).
    Uses Savitzky–Golay smooth → peaks + troughs → group nearby prices (CP × 0.006).
    """
    close = np.asarray(close_series, dtype=float)
    n = len(close)
    if n < SAVGOL_WINDOW:
        return []
    smoothed = savgol_filter(close, SAVGOL_WINDOW, SAVGOL_ORDER)
    peak_idx, _ = find_peaks(smoothed, distance=5, prominence=current_price * 0.002)
    trough_idx, _ = find_peaks(-smoothed, distance=5, prominence=current_price * 0.002)
    temp_prices = list(smoothed[peak_idx]) + list(smoothed[trough_idx])
    if not temp_prices:
        return []
    temp_prices = sorted(set(round(p, 2) for p in temp_prices))
    max_width = current_price * max_group_width_mult
    levels = []
    i = 0
    while i < len(temp_prices):
        group = [temp_prices[i]]
        while i + 1 < len(temp_prices) and (temp_prices[i + 1] - group[0]) <= max_width:
            i += 1
            group.append(temp_prices[i])
        levels.append(round(float(np.mean(group)), 2))
        i += 1
    return sorted(levels)


def step3_find_important_levels(step2_results: dict[str, dict]) -> dict[str, dict]:
    """
    For each symbol: compute important levels from close series and current price.
    Adds "levels" (list of floats) to each result.
    """
    out = {}
    for ticker, r in step2_results.items():
        if r["df"].empty or r.get("current_price") is None:
            out[ticker] = {**r, "levels": []}
            continue
        df = r["df"]
        cp = r["current_price"]
        levels = find_important_levels(df["close"], cp)
        out[ticker] = {**r, "levels": levels}
    return out


# -----------------------------------------------------------------------------
# Step 4: From levels → imp_level, next_buy, next_sell
# -----------------------------------------------------------------------------
def get_level_refs(
    levels: list[float],
    cp: float,
) -> tuple[float | None, float, float]:
    """
    Nearest level to CP, next level above (buy target), next level below (sell target).
    Returns: (imp_level, next_buy, next_sell).
    """
    if not levels:
        return None, round(cp * 1.005, 2), round(cp * 0.995, 2)
    imp_level = min(levels, key=lambda l: abs(l - cp))
    next_buy = min((l for l in levels if l > cp), default=round(cp * 1.005, 2))
    next_sell = max((l for l in levels if l < cp), default=round(cp * 0.995, 2))
    return imp_level, next_buy, next_sell


def step4_get_level_refs(step3_results: dict[str, dict]) -> dict[str, dict]:
    """
    For each symbol: from levels and current_price compute imp_level, next_buy, next_sell.
    Adds "imp_level", "next_buy", "next_sell" to each result.
    """
    out = {}
    for ticker, r in step3_results.items():
        levels = r.get("levels") or []
        cp = r.get("current_price")
        if cp is None:
            out[ticker] = {**r, "imp_level": None, "next_buy": None, "next_sell": None}
            continue
        imp_level, next_buy, next_sell = get_level_refs(levels, cp)
        out[ticker] = {
            **r,
            "imp_level": imp_level,
            "next_buy": next_buy,
            "next_sell": next_sell,
        }
    return out


# -----------------------------------------------------------------------------
# Step 5: Candle patterns (doc §5 — reversal + continuation)
# -----------------------------------------------------------------------------
def is_bullish_candle(row: pd.Series) -> bool:
    """Simple bullish candle: close > open."""
    return float(row["close"]) > float(row["open"])


def is_bearish_candle(row: pd.Series) -> bool:
    """Simple bearish candle: close < open."""
    return float(row["close"]) < float(row["open"])


def candle_meets_min_range(row: pd.Series, min_pct: float | None) -> bool:
    """
    True if candle range (high - low) is >= min_pct% of close. Use for doji/hammer/shooting star etc.
    If min_pct is None or 0, returns True (check disabled). E.g. min_pct=0.5 => range >= 0.5% of close.
    """
    if min_pct is None or min_pct <= 0:
        return True
    h = float(row["high"])
    l = float(row["low"])
    c = float(row["close"])
    if c <= 0:
        return False
    rng = h - l
    return rng >= c * (min_pct / 100.0)


def is_doji(row: pd.Series, body_ratio_max: float | None = None) -> bool:
    """
    Doji: very small body relative to range (open ≈ close).
    body_ratio_max: body/range must be <= this (default DOJI_BODY_RATIO_MAX = 10% of range).
    Candle with body 33% of range (e.g. O=1057, C=1057.30, H=1057.5, L=1056.60) is NOT doji.
    """
    if body_ratio_max is None:
        body_ratio_max = DOJI_BODY_RATIO_MAX
    o = float(row["open"])
    h = float(row["high"])
    l = float(row["low"])
    c = float(row["close"])
    body = abs(c - o)
    rng = h - l
    if rng <= 0:
        return False
    return (body / rng) <= body_ratio_max


def is_hammer(row: pd.Series, wick_factor: float = 2.0, max_upper_vs_body: float = 0.3) -> bool:
    """
    Hammer (bullish reversal shape) — doc §5.1:
    Long lower wick, small body, tiny upper wick. Trend context (downtrend) is
    checked separately via 5C EMA.
    """
    o = float(row["open"])
    h = float(row["high"])
    l = float(row["low"])
    c = float(row["close"])
    body = abs(c - o)
    rng = h - l
    if rng <= 0 or body <= 0:
        return False
    lower_wick = min(o, c) - l
    upper_wick = h - max(o, c)
    return (
        lower_wick > wick_factor * body
        and upper_wick <= max_upper_vs_body * body
    )


def is_shooting_star(row: pd.Series, wick_factor: float = 1.8, max_lower_vs_body: float = 0.3) -> bool:
    """
    Shooting star (bearish reversal shape) — doc §5.1:
    Long upper wick, small body, tiny lower wick. Trend context (uptrend) is
    checked separately via 5C EMA.
    Default wick_factor=1.8: upper wick must be >= 1.8× body (e.g. O=1020,H=1029.6,L=1014.5,C=1015 qualifies).
    Uses >= so borderline floats (9.60 vs 1.8*5) always qualify.
    """
    o = float(row["open"])
    h = float(row["high"])
    l_ = float(row["low"])
    c = float(row["close"])
    body = abs(c - o)
    rng = h - l_
    if rng <= 0 or body <= 0:
        return False
    upper_wick = h - max(o, c)
    lower_wick = min(o, c) - l_
    return (
        upper_wick >= wick_factor * body
        and lower_wick <= max_lower_vs_body * body
    )


def is_bullish_engulfing(prev: pd.Series, curr: pd.Series) -> bool:
    """
    Bullish engulfing — doc §5.1:
    Downtrend; current green body fully wraps prior red body.
    Trend context (price below 5C EMA) is checked outside this helper.
    """
    po, pc = float(prev["open"]), float(prev["close"])
    co, cc = float(curr["open"]), float(curr["close"])
    # prior bearish, current bullish
    if not (pc < po and cc > co):
        return False
    return co < pc and cc > po


def is_bearish_engulfing(prev: pd.Series, curr: pd.Series) -> bool:
    """
    Bearish engulfing — doc §5.1:
    Uptrend; current red body fully wraps prior green body.
    Trend context (price above 5C EMA) is checked outside this helper.
    """
    po, pc = float(prev["open"]), float(prev["close"])
    co, cc = float(curr["open"]), float(curr["close"])
    # prior bullish, current bearish
    if not (pc > po and cc < co):
        return False
    return co > pc and cc < po


def is_bullish_piercing(prev: pd.Series, curr: pd.Series) -> bool:
    """
    Bullish piercing line — doc §5.1:
    Prior candle bearish; current opens below prior close and closes above
    midpoint of prior body.
    """
    po, pc = float(prev["open"]), float(prev["close"])
    co, cc = float(curr["open"]), float(curr["close"])
    if not (pc < po and cc > co):  # prior bearish, current bullish-ish
        return False
    midpoint = (po + pc) / 2.0
    return co < pc and cc > midpoint


def is_bearish_piercing(prev: pd.Series, curr: pd.Series) -> bool:
    """
    Bearish piercing line — doc §5.1:
    Prior candle bullish; current opens above prior close and closes below
    midpoint of prior body.
    """
    po, pc = float(prev["open"]), float(prev["close"])
    co, cc = float(curr["open"]), float(curr["close"])
    if not (pc > po and cc < co):  # prior bullish, current bearish-ish
        return False
    midpoint = (po + pc) / 2.0
    return co > pc and cc < midpoint


def is_bullish_marubozu(row: pd.Series, body_ratio: float = 0.85) -> bool:
    """
    Bullish marubozu — doc §5.2:
    Long green body, very small wicks. Typically used when closing above imp level.
    """
    o = float(row["open"])
    h = float(row["high"])
    l = float(row["low"])
    c = float(row["close"])
    if c <= o:
        return False
    body = c - o
    rng = h - l
    if rng <= 0:
        return False
    lower_wick = o - l
    upper_wick = h - c
    return (
        body / rng >= body_ratio
        and lower_wick <= body * 0.1
        and upper_wick <= body * 0.1
    )


def is_bearish_marubozu(row: pd.Series, body_ratio: float = 0.85) -> bool:
    """
    Bearish marubozu — doc §5.2:
    Long red body, very small wicks. Typically used when closing below imp level.
    """
    o = float(row["open"])
    h = float(row["high"])
    l = float(row["low"])
    c = float(row["close"])
    if c >= o:
        return False
    body = o - c
    rng = h - l
    if rng <= 0:
        return False
    upper_wick = h - o
    lower_wick = c - l
    return (
        body / rng >= body_ratio
        and upper_wick <= body * 0.1
        and lower_wick <= body * 0.1
    )


# -----------------------------------------------------------------------------
# Step 6: Evaluate signals — 8 condition blocks (doc §7)
# -----------------------------------------------------------------------------
def evaluate_signals(
    df: pd.DataFrame,
    levels: list[float],
    i: int,
    cp: float,
    ema5_5c: pd.Series,
    ema5_15c: pd.Series,
    imp_level: float | None,
    next_buy: float,
    next_sell: float,
    avg_vol_5c: float,
) -> list[tuple[str, float, float, str, str]]:
    """
    Evaluate the 8 condition blocks at bar index i. First match wins.
    Returns list of (signal_type, sl, target, logic, candlestick); usually 0 or 1 element.
    """
    signals: list[tuple[str, float, float, str, str]] = []
    if not levels or imp_level is None or i < 1:
        return signals

    row = df.iloc[i]
    prev = df.iloc[i - 1]
    # Trend context on 15C EMA (block strength) and 5C EMA (for reversal patterns)
    ema15 = ema5_15c.iloc[i] if hasattr(ema5_15c, "iloc") else ema5_15c
    if pd.isna(ema15) and hasattr(ema5_15c, "ffill"):
        ema15 = ema5_15c.ffill().iloc[i]
    if pd.isna(ema15):
        ema15 = cp
    ema15 = float(ema15)
    ema5 = ema5_5c.iloc[i] if hasattr(ema5_5c, "iloc") else ema5_5c
    ema5 = float(ema5) if not pd.isna(ema5) else cp
    downtrend_5c = cp < ema5
    uptrend_5c = cp > ema5
    prox = IMP_LEVEL_PROXIMITY_CONST * cp
    near_level = abs(cp - imp_level) <= prox

    # SL based on entry (cp), not imp_level
    buy_sl = round(cp * BUY_STOPLOSS_MULTIPLIER, 2)
    sell_sl = round(cp * SELL_STOPLOSS_MULTIPLIER, 2)
    risk_buy = cp - buy_sl
    risk_sell = sell_sl - cp
    rr_buy = (next_buy - cp) / risk_buy if risk_buy > 0 else 0.0
    rr_sell = (cp - next_sell) / risk_sell if risk_sell > 0 else 0.0
    # Cap RR at MAX_RR: use capped target so effective RR ≤ MAX_RR
    next_buy_capped = min(next_buy, round(cp + MAX_RR * risk_buy, 2)) if risk_buy > 0 else next_buy
    next_sell_capped = max(next_sell, round(cp - MAX_RR * risk_sell, 2)) if risk_sell > 0 else next_sell
    rr_buy_capped = min(rr_buy, MAX_RR)
    rr_sell_capped = min(rr_sell, MAX_RR)

    vol_ok = float(row["volume"]) >= AVG_VOLUME_MULTIPLIER * avg_vol_5c if avg_vol_5c else True
    last_below_level = float(prev["low"]) < imp_level
    last_above_level = float(prev["high"]) > imp_level

    # Candlestick names for Candlestick column. No generic fallback: only named patterns (blocks 1,2,5,6 require one).
    ALLOWED_BULLISH = ("hammer", "bullish_engulfing", "bullish_piercing", "doji")
    ALLOWED_BEARISH = ("shooting_star", "bearish_engulfing", "bearish_piercing", "doji")
    candlestick_bullish = (
        "hammer" if is_hammer(row) else
        "bullish_engulfing" if is_bullish_engulfing(prev, row) else
        "bullish_piercing" if is_bullish_piercing(prev, row) else
        "doji" if is_doji(row) else
        ""
    )
    candlestick_bearish = (
        "shooting_star" if is_shooting_star(row) else
        "bearish_engulfing" if is_bearish_engulfing(prev, row) else
        "bearish_piercing" if is_bearish_piercing(prev, row) else
        "doji" if is_doji(row) else
        ""
    )

    # Block 1 & 2: only take trade when a specific bullish pattern is present (no trade on generic bullish); RR capped at MAX_RR
    if cp > ema15 and near_level and candlestick_bullish in ALLOWED_BULLISH and rr_buy > 1:
        logic = (
            f"Block1 STRONG BUY: CP>{ema15:.2f}, near imp_level {imp_level}, "
            f"{candlestick_bullish}, RR_buy={rr_buy_capped:.2f}>1"
        )
        signals.append(("STRONG BUY (1.5×)", buy_sl, next_buy_capped, logic, candlestick_bullish))
        return signals
    if cp < ema15 and near_level and candlestick_bullish in ALLOWED_BULLISH and rr_buy > 1:
        tgt = min(next_buy_capped, round(cp * MIN_BUY_TARGET_MULTIPLIER, 2))
        logic = (
            f"Block2 NORMAL BUY: CP<{ema15:.2f}, near imp_level {imp_level}, "
            f"{candlestick_bullish}, RR_buy={rr_buy_capped:.2f}>1, target capped"
        )
        signals.append(("NORMAL BUY", buy_sl, tgt, logic, candlestick_bullish))
        return signals
    # Block 3 & 4: Last below level, bullish marubozu, vol_ok, RR(entry imp×1.002) > 1 → Normal buy (breakout)
    if last_below_level and is_bullish_marubozu(row) and vol_ok:
        entry = imp_level * BREAKOUT_ENTRY_ABOVE_MULT
        r_break = (next_buy - entry) / (entry - buy_sl) if (entry - buy_sl) > 0 else 0.0
        if r_break > 1:
            logic = (
                f"Block3/4 BUY breakout: last_below_level, bullish marubozu, vol>1.5×avg, "
                f"entry≈imp×{BREAKOUT_ENTRY_ABOVE_MULT}, RR_break={r_break:.2f}>1"
            )
            signals.append(("NORMAL BUY (breakout)", buy_sl, next_buy, logic, "bullish_marubozu"))
            return signals
    # Block 5 & 6: only take trade when a specific bearish pattern is present (no trade on generic bearish); RR capped at MAX_RR
    if cp < ema15 and near_level and candlestick_bearish in ALLOWED_BEARISH and rr_sell > 1:
        logic = (
            f"Block5 STRONG SELL: CP<{ema15:.2f}, near imp_level {imp_level}, "
            f"{candlestick_bearish}, RR_sell={rr_sell_capped:.2f}>1"
        )
        signals.append(("STRONG SELL (1.5×)", sell_sl, next_sell_capped, logic, candlestick_bearish))
        return signals
    if cp > ema15 and near_level and candlestick_bearish in ALLOWED_BEARISH and rr_sell > 1:
        tgt = max(next_sell_capped, round(cp * MIN_SELL_TARGET_MULTIPLIER, 2))
        logic = (
            f"Block6 NORMAL SELL: CP>{ema15:.2f}, near imp_level {imp_level}, "
            f"{candlestick_bearish}, RR_sell={rr_sell_capped:.2f}>1, target floored"
        )
        signals.append(("NORMAL SELL", sell_sl, tgt, logic, candlestick_bearish))
        return signals
    # Block 7 & 8: Last above level, bearish marubozu, vol_ok, RR(sell imp×0.998) > 1 → Normal sell (breakdown)
    if last_above_level and is_bearish_marubozu(row) and vol_ok:
        entry = imp_level * BREAKDOWN_ENTRY_BELOW_MULT
        r_break = (entry - next_sell) / (sell_sl - entry) if (sell_sl - entry) > 0 else 0.0
        if r_break > 1:
            logic = (
                f"Block7/8 SELL breakdown: last_above_level, bearish marubozu, vol>1.5×avg, "
                f"entry≈imp×{BREAKDOWN_ENTRY_BELOW_MULT}, RR_break={r_break:.2f}>1"
            )
            signals.append(("NORMAL SELL (breakdown)", sell_sl, next_sell, logic, "bearish_marubozu"))
            return signals

    return signals


def step6_evaluate_signals(step4_results: dict[str, dict]) -> dict[str, dict]:
    """
    For each symbol: evaluate 8 blocks on the last bar. Adds "signals", "signal_type", "sl", "target".
    """
    out = {}
    for ticker, r in step4_results.items():
        df = r.get("df")
        if df is None or df.empty or len(df) < 2:
            out[ticker] = {**r, "signals": [], "signal_type": None, "sl": None, "target": None}
            continue
        levels = r.get("levels") or []
        cp = r.get("current_price")
        imp_level = r.get("imp_level")
        next_buy = r.get("next_buy")
        next_sell = r.get("next_sell")
        if cp is None or imp_level is None or next_buy is None or next_sell is None:
            out[ticker] = {**r, "signals": [], "signal_type": None, "sl": None, "target": None}
            continue
        avg_vol_5c = float(df["volume"].rolling(5).mean().iloc[-1]) if len(df) >= 5 else float(df["volume"].mean())
        i_last = len(df) - 1
        signals = evaluate_signals(
            df, levels, i_last, cp,
            df["ema5_5c"], df["ema5_15c"],
            imp_level, next_buy, next_sell, avg_vol_5c,
        )
        if signals:
            sig_type, sl, tgt, logic, candlestick = signals[0]
            out[ticker] = {
                **r,
                "signals": signals,
                "signal_type": sig_type,
                "sl": sl,
                "target": tgt,
                "logic": logic,
                "candlestick": candlestick,
            }
        else:
            out[ticker] = {**r, "signals": [], "signal_type": None, "sl": None, "target": None, "logic": None, "candlestick": None}
    return out


# -----------------------------------------------------------------------------
# Step 7: Simple backtest loop (entry/exit & PnL on 5m bars) — doc §8
# -----------------------------------------------------------------------------
def _run_backtest_for_symbol(ticker: str, df: pd.DataFrame) -> list[dict]:
    """
    Simulate entries/exits for ONE symbol using the 8 blocks on each 5m bar.
    - One open position at a time (long or short).
    - Entry at CP (close of signal bar), SL/Target from evaluate_signals.
    - Exit when bar's high/low hits SL or Target (SL checked first).
    - Position size from RISK_PER_TRADE and distance to SL; strong signals use 1.5× risk.
    Returns list of trade dicts.
    Brokerage model (round trip, BUY+SELL together):
      total_charges ≈ BASE_BROKERAGE_ROUNDTRIP + BROKERAGE_PER_LAKH_ROUNDTRIP × (notional / 1L)
    calibrated from your examples (~150 for 3L, ~120 for 2L).
    """
    trades: list[dict] = []
    if df is None or df.empty or len(df) < SAVGOL_WINDOW + 5:
        return trades

    position: dict | None = None
    traded_dates: set = set()  # for ONE_TRADE_PER_SYMBOL_PER_DAY
    trade_after_time: dt_time | None = None
    trade_before_time: dt_time | None = None
    market_close_time: dt_time | None = None
    if TRADE_AFTER_TIME:
        trade_after_time = datetime.strptime(TRADE_AFTER_TIME, "%H:%M").time()
    if TRADE_BEFORE_TIME:
        trade_before_time = datetime.strptime(TRADE_BEFORE_TIME, "%H:%M").time()
    if MARKET_CLOSE_TIME:
        market_close_time = datetime.strptime(MARKET_CLOSE_TIME, "%H:%M").time()

    def get_brokerage_roundtrip(entry: float, qty: int) -> float:
        notional = entry * qty
        return BASE_BROKERAGE_ROUNDTRIP + (notional / 100_000.0) * BROKERAGE_PER_LAKH_ROUNDTRIP

    for i in range(SAVGOL_WINDOW + 5, len(df)):
        row = df.iloc[i]
        cp = float(row["close"])
        bar_ts = pd.Timestamp(row["datetime"])
        if bar_ts.tz is None:
            bar_ts = bar_ts.tz_localize(ist_tz)
        else:
            bar_ts = bar_ts.tz_convert(ist_tz)
        bar_time = bar_ts.time()

        # Build levels and refs from history up to this bar
        close_hist = df["close"].iloc[: i + 1]
        levels = find_important_levels(close_hist, cp)
        if not levels:
            # no levels → no level-based trade
            if position is not None:
                # still manage exits based on SL/Target while open
                pass
        imp_level, next_buy, next_sell = get_level_refs(levels, cp)
        avg_vol_5c = float(df["volume"].iloc[: i + 1].rolling(5).mean().iloc[-1])

        # Manage existing position first (doc §8)
        high = float(row["high"])
        low = float(row["low"])
        if position is not None:
            exit_price = None
            exit_reason = None
            # Intraday: force-close at market close (all positions closed by MARKET_CLOSE_TIME)
            if market_close_time is not None and bar_time >= market_close_time:
                exit_price = cp
                exit_reason = "EOD"
            else:
                if position["direction"] == "BUY":
                    # check SL then Target inside the bar
                    if low <= position["sl"]:
                        exit_price = position["sl"]
                        exit_reason = "SL"
                    elif high >= position["target"]:
                        exit_price = position["target"]
                        exit_reason = "TARGET"
                else:  # SELL
                    if high >= position["sl"]:
                        exit_price = position["sl"]
                        exit_reason = "SL"
                    elif low <= position["target"]:
                        exit_price = position["target"]
                        exit_reason = "TARGET"

            if exit_price is not None:
                qty = position["qty"]
                if position["direction"] == "BUY":
                    pnl = (exit_price - position["entry"]) * qty
                else:
                    pnl = (position["entry"] - exit_price) * qty
                # subtract brokerage for one round trip (entry+exit)
                brokerage = get_brokerage_roundtrip(position["entry"], qty)
                net_pnl = pnl - brokerage
                trades.append(
                    {
                        "Ticker": ticker,
                        "Direction": position["direction"],
                        "EntryTime": position["time"],
                        "ExitTime": row["datetime"],
                        "Entry": round(position["entry"], 2),
                        "Exit": round(exit_price, 2),
                        "SL": position["sl"],
                        "Target": position["target"],
                        "Qty": qty,
                        "GrossPnL": round(pnl, 2),
                        "Brokerage": round(brokerage, 2),
                        "PnL": round(net_pnl, 2),
                        "SignalType": position["signal_type"],
                        "Logic": position.get("logic"),
                        "Candlestick": position.get("candlestick"),
                        "ExitReason": exit_reason,
                    }
                )
                if ONE_TRADE_PER_SYMBOL_PER_DAY:
                    t = position["time"]
                    traded_dates.add(t.date() if hasattr(t, "date") else pd.Timestamp(t).date())
                position = None

        # If a position is open, do not open a new one on same bar
        if position is not None or not levels or imp_level is None:
            continue

        # Evaluate fresh signals on this bar
        signals = evaluate_signals(
            df, levels, i, cp,
            df["ema5_5c"], df["ema5_15c"],
            imp_level, next_buy, next_sell, avg_vol_5c,
        )
        if not signals:
            continue
        signal_type, sl, tgt, logic, candlestick = signals[0]

        # Debug log: SBIN 2026-02-06 13:45 when candlestick is doji (to verify OHLC vs chart)
        if ticker == "SBIN" and candlestick == "doji":
            bar_dt = pd.Timestamp(row["datetime"])
            if bar_dt.tzinfo is not None:
                bar_dt = bar_dt.tz_convert(ist_tz)
            if bar_dt.date() == date(2026, 2, 6) and bar_dt.hour == 13 and bar_dt.minute == 45:
                o = float(row["open"])
                h = float(row["high"])
                l_ = float(row["low"])
                c = float(row["close"])
                body = abs(c - o)
                rng = h - l_
                ratio = (body / rng * 100.0) if rng > 0 else float("nan")
                doji_result = is_doji(row)
                print("\n[DEBUG] SBIN 2026-02-06 13:45 bar (candlestick=doji):")
                print(f"  open={o}, high={h}, low={l_}, close={c}")
                print(f"  body=|close-open|={body}, range=high-low={rng}, body/range%={ratio:.2f}%")
                print(f"  DOJI_BODY_RATIO_MAX={DOJI_BODY_RATIO_MAX} (doji if body/range<={DOJI_BODY_RATIO_MAX*100}%)")
                print(f"  is_doji(row)={doji_result}")
                print()

        # Optional filter: only trade allowed SignalTypes (e.g. STRONG BUY only)
        if TRADE_SIGNAL_TYPES is not None:
            if not any(allow in signal_type for allow in TRADE_SIGNAL_TYPES):
                continue

        # No entry before TRADE_AFTER_TIME (IST)
        if trade_after_time is not None and bar_time < trade_after_time:
            continue

        # No new entry at or after TRADE_BEFORE_TIME (IST), e.g. 14:30
        if trade_before_time is not None and bar_time >= trade_before_time:
            continue

        # At most one new position per symbol per day
        if ONE_TRADE_PER_SYMBOL_PER_DAY:
            bar_date = row["datetime"].date() if hasattr(row["datetime"], "date") else pd.Timestamp(row["datetime"]).date()
            if bar_date in traded_dates:
                continue

        # Skip if target is less than MIN_TARGET_PCT % of entry (tiny targets hit SL easily)
        if MIN_TARGET_PCT is not None and cp > 0:
            is_buy = "BUY" in signal_type.upper()
            target_pct = ((tgt - cp) / cp * 100.0) if is_buy else ((cp - tgt) / cp * 100.0)
            if target_pct < MIN_TARGET_PCT:
                continue

        # Quantity: capital / stock price, then int (at least 1)
        if cp <= 0:
            continue
        qty = max(1, int(INITIAL_CAPITAL / cp))

        direction = "BUY" if "BUY" in signal_type.upper() else "SELL"
        position = {
            "direction": direction,
            "entry": cp,
            "sl": sl,
            "target": tgt,
            "qty": qty,
            "time": row["datetime"],
            "signal_type": signal_type,
            "logic": logic,
            "candlestick": candlestick,
        }

    return trades


def step7_run_backtest(step6_results: dict[str, dict]) -> list[dict]:
    """
    Run bar-by-bar backtest for all symbols and collect trades.
    """
    all_trades: list[dict] = []
    for ticker, r in step6_results.items():
        if ALLOWED_TICKERS is not None and ticker not in ALLOWED_TICKERS:
            continue
        df = r.get("df")
        if df is None or df.empty:
            continue
        trades = _run_backtest_for_symbol(ticker, df)
        all_trades.extend(trades)
    return all_trades


def step2_standardize_only(step1_results: dict[str, dict]) -> dict[str, dict]:
    """
    For each symbol: convert to standard 5m format (datetime, open, high, low, close, volume).
    No EMAs. Use for day-extreme backtest / live algo (they don't use EMAs).
    """
    out = {}
    for ticker, r in step1_results.items():
        if r["df"].empty:
            out[ticker] = r
            continue
        df = r["df"]
        if "datetime" in df.columns and "close" in df.columns:
            df_std = df.copy()
        else:
            df_std = _df_to_standard_5m(df)
        out[ticker] = {**r, "df": df_std}
    return out


def step2_add_emas(step1_results: dict[str, dict]) -> dict[str, dict]:
    """
    For each symbol: add 5C and 15C EMA to 5m data.
    Updates each result's "df" to standard 5m format with ema5_5c, ema5_15c.
    Accepts df from broker (Date index, Open/Close...) or from DB (datetime, open, close...).
    """
    out = {}
    for ticker, r in step1_results.items():
        if r["df"].empty:
            out[ticker] = r
            continue
        df = r["df"]
        if "datetime" in df.columns and "close" in df.columns:
            df_std = df.copy()
        else:
            df_std = _df_to_standard_5m(df)
        df_with_ema = add_emas(df_std)
        out[ticker] = {
            **r,
            "df": df_with_ema,
        }
    return out


def main() -> None:
    _env_path = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.isfile(_env_path):
        _env_path = os.path.join(_ROOT, ".env")
    load_dotenv(dotenv_path=_env_path)
    tickers = load_stock_list(STOCK_LIST_FILE)
    print(f"Stock list: {len(tickers)} symbols from {STOCK_LIST_FILE}")
    print(f"Date range: {START_DATE} to {END_DATE} ({INTERVAL_5M} candles)")
    if USE_DB:
        print("Data source: SQLite (data/ohlcv15.db from pipeline)")
        print()
        results = step1_load_from_db(tickers, START_DATE, END_DATE, INTERVAL_5M)
    else:
        broker = (os.getenv("BROKER") or "fyers").strip().lower()
        if broker not in ("fyers", "angel"):
            raise ValueError("BROKER must be 'fyers' or 'angel'. Check your .env file.")
        api_client = None
        if broker == "angel":
            if not ANGEL_AVAILABLE:
                raise RuntimeError("Angel One not available. Install smartapi-python and pyotp.")
            api_client = init_angel()
        else:
            if fyersModel is None:
                raise RuntimeError("Fyers not available. Install fyers-apiv3.")
            client_id = os.getenv("CLIENT_ID") or os.getenv("FYERS_CLIENT_ID")
            access_token = os.getenv("ACCESS_TOKEN") or os.getenv("FYERS_ACCESS_TOKEN")
            if not client_id or not access_token:
                raise ValueError("For Fyers set CLIENT_ID and ACCESS_TOKEN (or FYERS_CLIENT_ID, FYERS_ACCESS_TOKEN) in .env")
            api_client = fyersModel.FyersModel(client_id=client_id, token=access_token, log_path=os.path.join(_ROOT, "logs"))
        print(f"Data source: {broker.upper()}")
        print()
        results = step1_fetch_historical_and_current_price(
            broker, api_client, tickers, START_DATE, END_DATE, INTERVAL_5M
        )
    print()

    # --- Step 1 print ---
    rows = []
    for ticker, r in results.items():
        rows.append({
            "Ticker": ticker,
            "Rows": r["rows"],
            "From": r["from"] or "-",
            "To": r["to"] or "-",
            "Current price": r["current_price"] if r["current_price"] is not None else "-",
        })
    summary = pd.DataFrame(rows)
    print(summary.to_string(index=False))
    print()
    print("Step 1 done: historical data and current price (last close) per symbol.")
    print()

    # --- Step 2: Add EMAs ---
    results = step2_add_emas(results)

    # --- Step 2 print: last 5 rows (Close, ema5_5c, ema5_15c) for first 3 symbols with data ---
    print("=" * 60)
    print("Step 2: 5C EMA and 15C EMA added. Sample (last 5 bars) for first 3 symbols:")
    print("=" * 60)
    count = 0
    for ticker, r in results.items():
        if r["df"].empty or count >= 3:
            if count >= 3:
                break
            continue
        df = r["df"]
        show = df[["datetime", "close", "ema5_5c", "ema5_15c"]].tail(5).copy()
        show["datetime"] = pd.to_datetime(show["datetime"]).dt.strftime("%Y-%m-%d %H:%M")
        print(f"\n--- {ticker} (rows={len(df)}) ---")
        print(show.to_string(index=False))
        count += 1
    print()
    print("Step 2 done: ema5_5c and ema5_15c added to 5m data per symbol.")
    print()

    # --- Step 3: Find important levels ---
    results = step3_find_important_levels(results)

    # --- Step 3 print: levels and CP for first 3 symbols with data ---
    print("=" * 60)
    print("Step 3: Important levels (Savitzky–Golay + peaks/troughs + grouping). Sample:")
    print("=" * 60)
    count = 0
    for ticker, r in results.items():
        if r["df"].empty or count >= 3:
            if count >= 3:
                break
            continue
        levels = r.get("levels") or []
        cp = r.get("current_price")
        print(f"\n--- {ticker} ---")
        print(f"  Current price: {cp}")
        print(f"  Levels ({len(levels)}): {levels[:15]}{'...' if len(levels) > 15 else ''}")
        count += 1
    print()
    print("Step 3 done: important levels computed per symbol.")
    print()

    # --- Step 4: imp_level, next_buy, next_sell ---
    results = step4_get_level_refs(results)

    # --- Step 4 print: imp_level, next_buy, next_sell for first 3 symbols ---
    print("=" * 60)
    print("Step 4: imp_level, next_buy (buy target), next_sell (sell target). Sample:")
    print("=" * 60)
    count = 0
    for ticker, r in results.items():
        if r["df"].empty or count >= 3:
            if count >= 3:
                break
            continue
        cp = r.get("current_price")
        imp = r.get("imp_level")
        nb = r.get("next_buy")
        ns = r.get("next_sell")
        print(f"\n--- {ticker} ---")
        print(f"  CP: {cp}  |  imp_level: {imp}  |  next_buy: {nb}  |  next_sell: {ns}")
        count += 1
    print()
    print("Step 4 done: imp_level, next_buy, next_sell computed per symbol.")
    print()

    # --- Step 6: Evaluate 8 blocks on last bar ---
    results = step6_evaluate_signals(results)

    # --- Step 6 print: signal (if any) for first 5 symbols with data ---
    print("=" * 60)
    print("Step 6: Signals (8 condition blocks, last bar). Sample:")
    print("=" * 60)
    count = 0
    for ticker, r in results.items():
        if r["df"].empty or count >= 5:
            if count >= 5:
                break
            continue
        sig = r.get("signal_type")
        sl = r.get("sl")
        tgt = r.get("target")
        cp = r.get("current_price")
        logic = r.get("logic")
        candlestick = r.get("candlestick")
        if sig:
            print(f"\n--- {ticker} ---  {sig}  |  Entry≈{cp}  SL={sl}  Target={tgt}")
            if candlestick:
                print(f"  Candlestick: {candlestick}")
            if logic:
                print(f"  Logic: {logic}")
        else:
            print(f"\n--- {ticker} ---  No signal")
        count += 1
    print()
    print("Step 6 done: signals evaluated per symbol (last bar).")
    print()

    # --- Step 7: Full backtest (entries/exits & PnL) ---
    if TRADE_SIGNAL_TYPES is not None:
        print("SignalType filter active: only", TRADE_SIGNAL_TYPES)
    if ALLOWED_TICKERS is not None:
        print("Ticker filter active: only", ALLOWED_TICKERS)
    if TRADE_AFTER_TIME is not None:
        print("Time filter: no entry before", TRADE_AFTER_TIME, "IST")
    if TRADE_BEFORE_TIME is not None:
        print("Time filter: no new entry at or after", TRADE_BEFORE_TIME, "IST")
    if MARKET_CLOSE_TIME is not None:
        print("Intraday: force-close all positions by", MARKET_CLOSE_TIME, "IST")
    if ONE_TRADE_PER_SYMBOL_PER_DAY:
        print("One trade per symbol per day: enabled")
    if MIN_TARGET_PCT is not None:
        print("Min target filter: only trades with target >=", MIN_TARGET_PCT, "% of entry")
    trades = step7_run_backtest(results)
    trades_df = pd.DataFrame(trades)
    if trades_df.empty:
        print("Step 7: No trades generated in backtest window.")
    else:
        total_pnl = trades_df["PnL"].sum()
        print("=" * 60)
        print("Step 7: Backtest trades summary")
        print("=" * 60)
        print(f"Total trades: {len(trades_df)}  |  Total PnL (net, after brokerage): {total_pnl:.2f}")
        print("\nSample trades (first 10):")
        print(trades_df.head(10).to_string(index=False))

        # Save trades to CSV and Excel in NB_ILT directory (DDMMMYY_HHMM naming)
        now = datetime.now()
        ts = now.strftime("%d") + now.strftime("%b").capitalize() + now.strftime("%y") + "_" + now.strftime("%H%M")
        csv_path = os.path.join(_SCRIPT_DIR, f"nb_ilt_trades_{ts}.csv")
        xlsx_path = os.path.join(_SCRIPT_DIR, f"nb_ilt_trades_{ts}.xlsx")
        trades_df.to_csv(csv_path, index=False)
        try:
            # Excel does not support timezone-aware datetimes; convert to naive (keep local time)
            df_for_excel = trades_df.copy()
            for col in df_for_excel.columns:
                if pd.api.types.is_datetime64_any_dtype(df_for_excel[col]):
                    ser = df_for_excel[col]
                    if hasattr(ser.dtype, "tz") and ser.dtype.tz is not None:
                        df_for_excel[col] = ser.apply(
                            lambda t: t.replace(tzinfo=None) if pd.notna(t) and getattr(t, "tzinfo", None) else t
                        )
            with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
                df_for_excel.to_excel(writer, sheet_name="Trades", index=False)
            print(f"\nTrades CSV saved to:   {csv_path}")
            print(f"Trades Excel saved to: {xlsx_path}")
        except Exception as exc:
            print(f"\nError saving Excel report: {exc}")
            print("You can still use the CSV file at:", csv_path)

    print()
    print("Step 7 done: backtest loop (entries/exits) completed.")


if __name__ == "__main__":
    main()
