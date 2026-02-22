from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, time
from enum import Enum
from typing import Optional

import math
import os
import sqlite3

import pandas as pd
import pytz

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_SCRIPT_DIR)  # Backtest/
PROJECT_ROOT = os.path.dirname(_ROOT)  # repo root
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv
_env_path = os.path.join(PROJECT_ROOT, ".env")
if not os.path.isfile(_env_path):
    _env_path = os.path.join(_ROOT, ".env")
load_dotenv(dotenv_path=_env_path)

from fyers_apiv3 import fyersModel

# Use USE_DB=1 in .env to load candles from SQLite (data/ohlcv15.db from pipeline) instead of Fyers API
USE_DB = os.getenv("USE_DB", "0").strip().lower() in ("1", "true", "yes")

# Stock list: project root first, then Backtest/gtf folder
_STOCK_LIST_CANDIDATE = os.path.join(PROJECT_ROOT, "stock_list.txt")
if os.path.isfile(_STOCK_LIST_CANDIDATE):
    STOCK_LIST_FILE = _STOCK_LIST_CANDIDATE
else:
    STOCK_LIST_FILE = os.path.join(_SCRIPT_DIR, "stock_list.txt")

# =========================================================================
# STEP 0: CONFIG (same meaning as v3)
# =========================================================================
version = "v5"
START_DATE = "2025-01-01"
END_DATE = "2025-12-31"
START_DATE_FORMATTED = START_DATE.replace("-", "")
END_DATE_FORMATTED = END_DATE.replace("-", "")
TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M")
# Logs and reports under Backtest/gtf
LOG_DIR = os.path.join(_SCRIPT_DIR, "logs")
REPORTS_DIR = os.path.join(_SCRIPT_DIR, "Reports")
REPORT_FILE = os.path.join(REPORTS_DIR, f"Backtest_Report_{version}_{START_DATE_FORMATTED}_{END_DATE_FORMATTED}_{TIMESTAMP}.xlsx")
HTF_INTERVAL = "60m"
LTF_INTERVAL = "15m"

INITIAL_CAPITAL = 100000.0
RISK_PER_TRADE = 1000.0   # rupee risk per trade (used for qty when not using capital-based)
MAX_R_MULTIPLE = 3.0
# Quantity: False = risk-based (qty from risk_per_trade / |entry - sl|), True = capital-based (qty = INITIAL_CAPITAL / entry)
USE_CAPITAL_BASED_QTY = False
USE_PROXIMAL_PERCENT_SL = False
PROXIMAL_SL_PCT = 0.01

MAX_BASE_CANDLES = 3
BASE_CANDLE_RATIO = 0.33
STRONG_CANDLE_BODY_RATIO = 0.5
MIN_TRADE_SCORE = 5.0
MIN_WICK_TO_RANGE_RATIO = 0.4
# Require candle body (|close - open|) to be at least this fraction of open (e.g. 0.01 = 1%)
MIN_BODY_VS_OPEN_PCT = 0.01

EMA_6_PERIOD = 6
EMA_20_PERIOD = 20
EMA_50_PERIOD = 50
EMA_200_PERIOD = 200

# Brokerage (round trip): same model as ns_ilt_backtest — base + per lakh
BASE_BROKERAGE_ROUNDTRIP = 60.0      # fixed per trade (round trip)
BROKERAGE_PER_LAKH_ROUNDTRIP = 40.0   # per 1L notional (round trip)
ATR_LOOKBACK = 2
LEG_IN_MIN_PCT = 0.01
LEG_OUT_MIN_PCT = 0.0025
ALLOW_ANY_BASE_CANDLE = True
START_FROM_HTF_ZONE = True
USE_EMA20_FILTER = False
KEEP_LATEST_HTF_ZONE_PER_BAR = True
RELAX_BASE_FOR_GAP = True
GAP_BASE_RATIO = 0.75
USE_TIME_WINDOW = False
TRADE_START_TIME_IST = time(9, 0)
TRADE_END_TIME_IST = time(14, 0)
# No new trades placed after this time (IST)
ORDER_CUTOFF_TIME_IST = time(14, 30)

USE_LTF_ZONES = False  # same default as v3
REQUIRE_LEGOUT_BREAK = False
HTF_DIRECT_ENTRY_ON_PROXIMAL = True

# Only take trades when price has not hit the zone before (first touch since zone formed)
TRADE_ONLY_FRESH_HTF_ZONES = False

# Filter HTF zones by gap at leg-out: "all" | "gap_up" | "gap_down" | "gap_only"
# gap_up = only zones where leg-out opened above previous close
# gap_down = only zones where leg-out opened below previous close
# gap_only = only zones that have a gap (up or down); exclude zones with no gap
# all = take all zones (no filter)
HTF_ZONE_GAP_FILTER = "all"

# When True: only trade gap_up with demand (RBR, DBR) and gap_down with supply (DBD, RBD).
# No-gap zones and mismatched (e.g. gap_up + DBD) are excluded. Overrides HTF_ZONE_GAP_FILTER when True.
HTF_GAP_PATTERN_MATCH = False

utc_tz = pytz.utc
ist_tz = pytz.timezone("Asia/Kolkata")
EOD_CUTOFF_TIME_IST = time(15, 0)
IS_INTRADAY_STRATEGY = LTF_INTERVAL in ["5m", "15m", "30m", "60m"]

LOCAL_DB_PATH = os.path.join("data", "fyers_candles_ist.db")
USE_LOCAL_DB = True

ALLOWED_SCORES = {6,7,8}

# Global storage for reports
ALL_SUMMARY_RESULTS: list[dict] = []
ALL_COMPLETED_TRADES: list[dict] = []
ALL_HTF_ZONES: list[dict] = []

# =========================================================================
# STEP 1: DATA STRUCTURES
# =========================================================================
class Location(Enum):
    VERY_HIGH = 1
    HIGH = 2
    EQUILIBRIUM = 3
    LOW = 4
    VERY_LOW = 5

@dataclass
class GTFZone:
    index: int
    type: str
    proximal: float
    distal: float
    is_demand: bool
    base_count: int
    hit_count: int = 0
    consumed: bool = False
    gap_direction: Optional[str] = None  # "gap_up", "gap_down", or None (no gap at leg-out)

@dataclass
class Trade:
    index: int
    entry_date: datetime
    trade_type: str
    entry: float
    sl: float
    tp: float
    qty: int
    score: float
    risk_per_trade: float
    htf_zone_time: Optional[datetime] = None
    htf_zone_proximal: Optional[float] = None
    htf_zone_distal: Optional[float] = None
    htf_zone_type: Optional[str] = None
    pending_confirm_time: Optional[datetime] = None
    status: str = "OPEN"
    pnl: float = 0.0

# =========================================================================
# STEP 2: BASIC HELPERS (candles + scoring)
# =========================================================================
def is_base(candle:pd.Series) -> bool:
    """Base candle = small body vs range."""
    body = candle["Body"]
    rng = candle["Range"]
    if rng == 0:
        return False
    return (body / rng) < BASE_CANDLE_RATIO and body > 0

def is_strong_candle(open:float, close:float, body:float, range:float,direction:str) -> bool:
    """Strong candle = big body in direction of move."""
    if range == 0:
        return False
    if direction == "rally":
        return close > open and (body / range) >= STRONG_CANDLE_BODY_RATIO and (body / open) >= MIN_BODY_VS_OPEN_PCT
    if direction == "drop":
        return close < open and (body / range) >= STRONG_CANDLE_BODY_RATIO and (body / open) >= MIN_BODY_VS_OPEN_PCT
    raise ValueError("direction must be 'rally' or 'drop'")

def get_brokerage_roundtrip(entry: float, qty: int) -> float:
    """Brokerage in rupees for one round trip (entry+exit). Same as ns_ilt_backtest."""
    notional = entry * qty
    return BASE_BROKERAGE_ROUNDTRIP + (notional / 100_000.0) * BROKERAGE_PER_LAKH_ROUNDTRIP


def get_risk_per_trade(current_date: datetime) -> float:
    """
    Return fixed risk per trade.
    (v3 used monthly multipliers; v4 keeps it constant.)
    """
    return RISK_PER_TRADE

def get_dynamic_tp(entry_price: float, sl_price: float, zone_type: str) -> float:
    """
    Target price based on R-multiple and zone direction.
    """
    risk_distance = abs(entry_price - sl_price)
    if zone_type in ["DBR", "RBR"]:
        return entry_price + (risk_distance * MAX_R_MULTIPLE)
    return entry_price - (risk_distance * MAX_R_MULTIPLE)

def get_sl_from_proximal(entry_price: float, is_demand: bool) -> float:
    """
    Stop loss based on a fixed percent from proximal (entry).
    """
    if is_demand:
        return entry_price * (1 - PROXIMAL_SL_PCT)
    return entry_price * (1 + PROXIMAL_SL_PCT)

def interval_to_timedelta(interval: str) -> pd.Timedelta:
    if interval.endswith("m"):
        return pd.Timedelta(minutes=int(interval[:-1]))
    if interval.endswith("d"):
        return pd.Timedelta(days=int(interval[:-1]))
    if interval.endswith("mo"):
        return pd.Timedelta(days=30 * int(interval[:-2]))
    raise ValueError(f"Unsupported interval format: {interval}")

def get_zone_creation_time(
    zone: GTFZone,
    htf_data: pd.DataFrame,
    ltf_data: pd.DataFrame,
    use_ltf_zones: bool,
) -> pd.Timestamp:
    """
    Return the zone's candle **open** time (matches chart hover / candle label).
    Caller must use (zone_time + interval_delta) for "can enter after candle closes" logic.
    """
    if use_ltf_zones:
        zone_time = ltf_data.index[zone.index]
    else:
        zone_time = htf_data.index[zone.index]
    return zone_time


def format_htf_time_ist(ts) -> str:
    """Format timestamp as IST string for reports (no +05:30 suffix)."""
    if ts is None or pd.isna(ts):
        return ""
    t = ts.tz_convert(ist_tz) if hasattr(ts, "tz_convert") and getattr(ts, "tz", None) is not None else ts
    return t.strftime("%Y-%m-%d %H:%M:%S")


def price_hit_zone_before(
    ltf_data: pd.DataFrame,
    zone_time: pd.Timestamp,
    current_date: pd.Timestamp,
    proximal: float,
) -> bool:
    """
    True if any LTF bar after zone_time and before current_date had
    low <= proximal <= high (price already touched the zone before this bar).
    Used when TRADE_ONLY_FRESH_HTF_ZONES: only trade first touch.
    """
    mask = (ltf_data.index > zone_time) & (ltf_data.index < current_date)
    past = ltf_data.loc[mask]
    for _, row in past.iterrows():
        low, high = float(row["Low"]), float(row["High"])
        if low <= proximal <= high:
            return True
    return False


# =========================================================================
# =========================================================================
# STEP 3: ZONE BUILDING (HTF)
# =========================================================================

def get_base_extremes(
    data: pd.DataFrame,
    current_index: int,
    base_count: int,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """
    Get proximal/distal for demand and supply zones using the base candles.
    Same as v3: use last base candle body for proximal and base range for distal.
    """
    base_start = current_index - base_count
    base_range_data = data.iloc[base_start:current_index]
    last_open = float(base_range_data["Open"].iloc[-1])
    last_close = float(base_range_data["Close"].iloc[-1])
    dem_prox = max(last_open, last_close)
    dem_dist = float(base_range_data["Low"].min())
    sup_prox = min(last_open, last_close)
    sup_dist = float(base_range_data["High"].max())
    return (dem_prox, dem_dist), (sup_prox, sup_dist)

def build_htf_zones(htf_data: pd.DataFrame) -> list[GTFZone]:
    """
    Find leg-in → base → leg-out patterns on HTF and create zones.
    """
    zones: list[GTFZone] = []

    def upsert_zone(new_zone: GTFZone) -> None:
        if KEEP_LATEST_HTF_ZONE_PER_BAR:
            zones[:] = [z for z in zones if z.index != new_zone.index]
        zones.append(new_zone)

    htf_data = htf_data.copy()
    htf_data["Body"] = (htf_data["Close"] - htf_data["Open"]).abs()
    htf_data["Range"] = htf_data["High"] - htf_data["Low"]

    # We need at least (base + leg-in + leg-out) bars.
    start_bar = MAX_BASE_CANDLES + 2
    for i in range(start_bar, len(htf_data)):
        current = htf_data.iloc[i]
        current_close = float(current["Close"])
        current_open = float(current["Open"])
        current_body = float(current["Body"])
        current_range = float(current["Range"])

        if current_range == 0 or current_open == 0:
            continue

        # 1) Measure leg-out strength (gap-aware if enabled).
        leg_out_time = htf_data.index[i]
        prev_close_for_legout = (
            float(htf_data.iloc[i - 1]["Close"]) if i - 1 >= 0 else None
        )
        if (
            RELAX_BASE_FOR_GAP
            and leg_out_time.time() == time(9, 15)
            and prev_close_for_legout
            and prev_close_for_legout != 0
        ):
            leg_out_pct = abs(current_close - prev_close_for_legout) / prev_close_for_legout
            leg_out_gap_ok = True
        else:
            leg_out_pct = abs(current_close - current_open) / current_open
            leg_out_gap_ok = False

        pass_leg_out = leg_out_pct >= LEG_OUT_MIN_PCT

        # 2) Classify leg-out candle direction.
        is_current_rally = is_strong_candle(
            current_open, current_close, current_body, current_range, "rally"
        )
        is_current_drop = is_strong_candle(
            current_open, current_close, current_body, current_range, "drop"
        )

        # 3) Try base lengths from 1..MAX_BASE_CANDLES
        for base_count in range(1, MAX_BASE_CANDLES + 1):
            if i - base_count - 1 < 0:
                continue

            base_indices = list(range(i - base_count, i))
            base_checks = []
            any_base_pass = False

            for j in base_indices:
                base_candle = htf_data.iloc[j]
                body = float(base_candle["Body"])
                rng = float(base_candle["Range"])
                ratio = (body / rng) if rng != 0 else 0.0
                base_ratio_limit = (
                    GAP_BASE_RATIO if (RELAX_BASE_FOR_GAP and leg_out_gap_ok) else BASE_CANDLE_RATIO
                )
                pass_base = (rng != 0) and ((body / rng) < base_ratio_limit) and body > 0
                gap_pct = None
                if RELAX_BASE_FOR_GAP and leg_out_gap_ok and j - 1 >= 0:
                    prev_close = float(htf_data.iloc[j - 1]["Close"])
                    if prev_close != 0:
                        gap_pct = abs(float(base_candle["Open"]) - prev_close) / prev_close
                base_checks.append(
                    {
                        "Time": htf_data.index[j],
                        "Body": body,
                        "Range": rng,
                        "Body_Range": ratio,
                        "Base_Ratio_Limit": base_ratio_limit,
                        "Gap_Pct": gap_pct,
                        "Pass_Base": pass_base,
                    }
                )
                if pass_base:
                    any_base_pass = True

            is_valid_base = (
                any_base_pass if ALLOW_ANY_BASE_CANDLE else all(row["Pass_Base"] for row in base_checks)
            )
            if not is_valid_base:                
                continue


        # 4) Evaluate leg-in candle strength.
        entry_move = htf_data.iloc[i - base_count - 1]
        entry_body = float(entry_move["Body"])
        entry_range = float(entry_move["Range"])
        if entry_range == 0:
            continue

        entry_open = float(entry_move["Open"])
        entry_close = float(entry_move["Close"])
        if i - base_count - 2 < 0:
            continue

        prev_close = float(htf_data.iloc[i - base_count - 2]["Close"])
        if prev_close == 0:
            continue
        if entry_open == 0:
            continue
        leg_in_pct_body = abs(entry_close - entry_open) / entry_open
        leg_in_pct = leg_in_pct_body
        pass_leg_in = leg_in_pct >= LEG_IN_MIN_PCT

        if not pass_leg_out or not pass_leg_in:
            continue
        entry_high = float(entry_move["High"])
        entry_low = float(entry_move["Low"])

        is_entry_rally = is_strong_candle(
            entry_open, entry_close, entry_body, entry_range, "rally"
        )
        is_entry_drop = is_strong_candle(
            entry_open, entry_close, entry_body, entry_range, "drop"
        )

        (dem_prox, dem_dist), (sup_prox, sup_dist) = get_base_extremes(htf_data, i, base_count)
        # 5) Optional legout break check
        legout_break_ok = True
        if REQUIRE_LEGOUT_BREAK:
            if is_current_rally:
                legout_break_ok = current_close > entry_high
            elif is_current_drop:
                legout_break_ok = current_close < entry_low
        # 6) Gap direction at leg-out (for HTF_ZONE_GAP_FILTER)
        if leg_out_gap_ok and prev_close_for_legout is not None and prev_close_for_legout != 0:
            gap_direction = "gap_up" if current_open > prev_close_for_legout else "gap_down"
        else:
            gap_direction = None

        # 7) Create zone type based on leg-in/leg-out directions.
        # 8) DBD/RBD must form under 6 EMA; DBR/RBR must form above 6 EMA.
        ema_6_i = htf_data["EMA_6"].iloc[i] if "EMA_6" in htf_data.columns else None
        if ema_6_i is not None and pd.isna(ema_6_i):
            ema_6_i = None
        if is_current_rally and (is_entry_drop or is_entry_rally) and legout_break_ok:
            zone_type = "DBR" if is_entry_drop else "RBR"
            if ema_6_i is not None and current_close <= ema_6_i:
                pass  # DBR/RBR must form above 6 EMA
            else:
                upsert_zone(GTFZone(i, zone_type, dem_prox, dem_dist, True, base_count, gap_direction=gap_direction))
        elif is_current_drop and (is_entry_rally or is_entry_drop) and legout_break_ok:
            zone_type = "RBD" if is_entry_rally else "DBD"
            if ema_6_i is not None and current_close >= ema_6_i:
                pass  # DBD/RBD must form under 6 EMA
            else:
                upsert_zone(GTFZone(i, zone_type, sup_prox, sup_dist, False, base_count, gap_direction=gap_direction))
        
    # Filter by gap and optionally by gap+pattern match
    if HTF_GAP_PATTERN_MATCH:
        # gap_up → only RBR/DBR (demand); gap_down → only DBD/RBD (supply)
        zones[:] = [
            z for z in zones
            if (z.gap_direction == "gap_up" and z.type in ("RBR", "DBR"))
            or (z.gap_direction == "gap_down" and z.type in ("DBD", "RBD"))
        ]
    elif HTF_ZONE_GAP_FILTER == "gap_up":
        zones[:] = [z for z in zones if z.gap_direction == "gap_up"]
    elif HTF_ZONE_GAP_FILTER == "gap_down":
        zones[:] = [z for z in zones if z.gap_direction == "gap_down"]
    elif HTF_ZONE_GAP_FILTER == "gap_only":
        zones[:] = [z for z in zones if z.gap_direction in ("gap_up", "gap_down")]
    # "all" or any other value: keep all zones

    return zones

# =========================================================================
# STEP 4: INDICATORS
# =========================================================================
def prepare_htf_indicators(htf_data: pd.DataFrame) -> pd.DataFrame:
    data = htf_data.copy()
    data["Body"] = (data["Close"] - data["Open"]).abs()
    data["Range"] = data["High"] - data["Low"]
    data["ATR"] = data["Range"].rolling(ATR_LOOKBACK).mean()
    data["EMA_6"] = data["Close"].ewm(span=EMA_6_PERIOD, adjust=False).mean()
    data["EMA_20"] = data["Close"].ewm(span=EMA_20_PERIOD, adjust=False).mean()
    data["EMA_50"] = data["Close"].ewm(span=EMA_50_PERIOD, adjust=False).mean()
    return data


def prepare_ltf_indicators(ltf_data: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    data = ltf_data.copy()
    data["Body"] = (data["Close"] - data["Open"]).abs()
    data["Range"] = data["High"] - data["Low"]
    body_max = data[["Open", "Close"]].max(axis=1)
    body_min = data[["Open", "Close"]].min(axis=1)
    data["Upper_Wick"] = data["High"] - body_max
    data["Lower_Wick"] = body_min - data["Low"]
    data["ATR"] = data["Range"].rolling(ATR_LOOKBACK).mean()
    data["EMA_20"] = data["Close"].ewm(span=EMA_20_PERIOD, adjust=False).mean()
    data["EMA_50"] = data["Close"].ewm(span=EMA_50_PERIOD, adjust=False).mean()
    data["EMA_200"] = data["Close"].ewm(span=EMA_200_PERIOD, adjust=False).mean()
    warmup_bars = max(MAX_BASE_CANDLES + 2, EMA_20_PERIOD + ATR_LOOKBACK + 2)
    return data, warmup_bars

# =========================================================================
# STEP 5: TRADE FILTERS + SCORING
# =========================================================================
def check_trade_score(data: pd.DataFrame, zone: GTFZone, current_index: int) -> float:
    """
    Score a zone using the same logic as v3.
    Higher score = higher confidence.
    """
    score = 0.0
    # 1) Freshness: first hit is best.
    if zone.hit_count == 0:
        score += 3.0
    elif zone.hit_count == 1:
        score += 1.5
    
    # 2) Base count: 1–3 base candles is ideal.
    if 1 <= zone.base_count <= 3:
        score += 2.0

    # 3) Leg-out strength: gap or two strong candles.
    legout_index = zone.index
    is_gap_open = False
    is_two_exciting_candles = False
    if 0 < legout_index < len(data):
        legout = data.iloc[legout_index]
        prev_close = data.iloc[legout_index - 1]["Close"]
        is_gap_open = abs(legout["Open"] - prev_close) > legout["ATR"]
        if legout_index + 1 < len(data):
            legout_body = legout["Body"]
            legout_range = legout["Range"]
            next_body = data.iloc[legout_index + 1]["Body"]
            next_range = data.iloc[legout_index + 1]["Range"]
            if legout_range > 0 and next_range > 0:
                legout_body_ratio = legout_body / legout_range
                next_candle_body_ratio = next_body / next_range
                if legout_body_ratio > STRONG_CANDLE_BODY_RATIO and next_candle_body_ratio > STRONG_CANDLE_BODY_RATIO:
                    is_two_exciting_candles = True
    if is_gap_open or is_two_exciting_candles:
        score += 2.0
    else:
        score += 1.0

    # 4) EMA confluence: EMA20 or EMA50 inside the zone.
    try:
        current_ema_20 = data["EMA_20"].iloc[current_index]
        current_ema_50 = data["EMA_50"].iloc[current_index]
        if (zone.distal < current_ema_20 < zone.proximal) or (zone.distal < current_ema_50 < zone.proximal):
            score += 1.0
    except (ValueError, IndexError, KeyError):
        pass
    return score

def check_wick_rejection(current_bar: pd.Series, zone_type: str) -> bool:
    rng = current_bar["Range"]
    if rng == 0:
        return True
    if zone_type in ["DBR", "RBR"]:
        return (current_bar["Lower_Wick"] / rng) >= MIN_WICK_TO_RANGE_RATIO
    if zone_type in ["RBD", "DBD"]:
        return (current_bar["Upper_Wick"] / rng) >= MIN_WICK_TO_RANGE_RATIO
    return False

# =========================================================================
# STEP 6: DATA FETCH (Fyers + cache, or pipeline DB when USE_DB=1)
# =========================================================================
def _df_from_pipeline_result(df: pd.DataFrame) -> pd.DataFrame:
    """Convert pipeline df (datetime, open, high, low, close, volume) to GTF shape (Date index, Open..Volume)."""
    if df is None or df.empty or "datetime" not in df.columns:
        return pd.DataFrame()
    df = df.copy()
    df = df.rename(columns={
        "open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume",
    })
    df["Date"] = pd.to_datetime(df["datetime"])
    df = df.drop(columns=["datetime"])
    df = df.set_index("Date")
    if df.index.tz is None:
        df.index = df.index.tz_localize(ist_tz)
    else:
        df.index = df.index.tz_convert(ist_tz)
    return df[["Open", "High", "Low", "Close", "Volume"]]


def _resample_to_60m(df: pd.DataFrame) -> pd.DataFrame:
    """Resample 15m OHLCV to 60m (bars at 9:15, 10:15, ...): open=first, high=max, low=min, close=last, volume=sum."""
    if df.empty or len(df) < 2:
        return df
    # Group so 60m bars start at :15 (9:15, 10:15, 11:15, ...)
    bar_start = (df.index - pd.Timedelta(minutes=15)).floor("60min") + pd.Timedelta(minutes=15)
    resampled = df.groupby(bar_start).agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    })
    return resampled


def get_data_from_db(
    ticker_symbol: str,
    interval: str,
    start_date: str,
    end_date: str,
) -> pd.DataFrame:
    """
    Load candles from pipeline SQLite (data/ohlcv15.db). Returns same shape as get_fyers_data:
    DataFrame with Date index (IST) and columns Open, High, Low, Close, Volume.
    Pipeline often has only 15m: we load 15m and resample to 60m when interval=60m;
    when interval=5m we try 5m then fall back to 15m so LTF can run.
    """
    try:
        from data.pipeline.db import load_candles_from_db as _load
    except ImportError:
        return pd.DataFrame()

    # Requested interval: try exact first
    result = _load([ticker_symbol], start_date, end_date, interval=interval)
    r = result.get(ticker_symbol, {})
    df = r.get("df")
    if df is not None and not df.empty:
        return _df_from_pipeline_result(df)

    # 60m: pipeline usually has 15m only — load 15m and resample to 60m
    if interval == "60m":
        result = _load([ticker_symbol], start_date, end_date, interval="15m")
        r = result.get(ticker_symbol, {})
        df = r.get("df")
        if df is not None and not df.empty:
            base = _df_from_pipeline_result(df)
            if not base.empty:
                return _resample_to_60m(base)
        return pd.DataFrame()

    # 5m: try 15m as fallback (pipeline may only have 15m; use as LTF)
    if interval == "5m":
        result = _load([ticker_symbol], start_date, end_date, interval="15m")
        r = result.get(ticker_symbol, {})
        df = r.get("df")
        if df is not None and not df.empty:
            return _df_from_pipeline_result(df)

    return pd.DataFrame()


def get_fyers_data(
    fyers: fyersModel.FyersModel,
    ticker_symbol: str,
    interval: str,
    start_date: str,
    end_date: str,
) -> pd.DataFrame:
    """
    Fetch historical candles from Fyers (with optional local DB cache), or from pipeline DB when USE_DB=1.
    """
    if USE_DB:
        return get_data_from_db(ticker_symbol, interval, start_date, end_date)

    def resolve_fyers_symbol(symbol: str) -> str:
        if ":" in symbol:
            return symbol
        return f"NSE:{symbol}-EQ"

    def init_local_db(db_path: str) -> None:
        db_dir = os.path.dirname(db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS candles (
                    symbol TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    ts_ist TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    PRIMARY KEY (symbol, interval, ts_ist)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_candles_symbol_interval_ts
                ON candles(symbol, interval, ts_ist)
                """
            )
    def get_cache_schema(conn: sqlite3.Connection) -> set[str]:
        cursor = conn.execute("PRAGMA table_info(candles)")
        return {row[1] for row in cursor.fetchall()}

    def load_cached_candles(
        db_path: str,
        symbol: str,
        interval_key: str,
        start_ist: pd.Timestamp,
        end_ist: pd.Timestamp,
    ) -> pd.DataFrame:
        with sqlite3.connect(db_path) as conn:
            columns = get_cache_schema(conn)
            if "ts_ist" in columns:
                start_ist_str = start_ist.tz_convert(ist_tz).strftime("%Y-%m-%d %H:%M:%S")
                end_ist_str = end_ist.tz_convert(ist_tz).strftime("%Y-%m-%d %H:%M:%S")
                query = """
                    SELECT ts_ist, open, high, low, close, volume
                    FROM candles
                    WHERE symbol = ? AND interval = ? AND ts_ist BETWEEN ? AND ?
                    ORDER BY ts_ist
                """
                df = pd.read_sql_query(
                    query,
                    conn,
                    params=(symbol, interval_key, start_ist_str, end_ist_str),
                )
                if df.empty:
                    return df
                df["Date"] = pd.to_datetime(df["ts_ist"]).dt.tz_localize(ist_tz)
                df.drop(columns=["ts_ist"], inplace=True)
            elif "ts_utc" in columns:
                start_utc = int(start_ist.tz_convert(utc_tz).timestamp())
                end_utc = int(end_ist.tz_convert(utc_tz).timestamp())
                query = """
                    SELECT ts_utc, open, high, low, close, volume
                    FROM candles
                    WHERE symbol = ? AND interval = ? AND ts_utc BETWEEN ? AND ?
                    ORDER BY ts_utc
                """
                df = pd.read_sql_query(
                    query,
                    conn,
                    params=(symbol, interval_key, start_utc, end_utc),
                )
                if df.empty:
                    return df
                df["Date"] = (
                    pd.to_datetime(df["ts_utc"], unit="s", utc=True).dt.tz_convert(ist_tz)
                )
                df.drop(columns=["ts_utc"], inplace=True)
            else:
                return pd.DataFrame()

        if df.empty:
            return df
        
        df.rename(
            columns={
                "open": "Open",
                "high": "High",
                "low": "Low",
                "close": "Close",
                "volume": "Volume",
            },
            inplace=True,
        )
        df.set_index("Date", inplace=True)
        df.drop(columns=["ts_ist"], inplace=True, errors="ignore")
        return df

    def store_candles(
        db_path: str,
        symbol: str,
        interval_key: str,
        data: pd.DataFrame,
    ) -> None:
        if data.empty:
            return
        with sqlite3.connect(db_path) as conn:
            columns = get_cache_schema(conn)
            if "ts_ist" in columns:
                insert_rows = []
                for ts, row in data.iterrows():
                    ts_ist = ts.tz_convert(ist_tz).strftime("%Y-%m-%d %H:%M:%S")
                    insert_rows.append(
                        (
                            symbol,
                            interval_key,
                            ts_ist,
                            float(row["Open"]),
                            float(row["High"]),
                            float(row["Low"]),
                            float(row["Close"]),
                            float(row["Volume"]),
                        )
                    )
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO candles
                    (symbol, interval, ts_ist, open, high, low, close, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    insert_rows,
                )
            elif "ts_utc" in columns:
                insert_rows = []
                for ts, row in data.iterrows():
                    ts_utc = int(ts.tz_convert(utc_tz).timestamp())
                    insert_rows.append(
                        (
                            symbol,
                            interval_key,
                            ts_utc,
                            float(row["Open"]),
                            float(row["High"]),
                            float(row["Low"]),
                            float(row["Close"]),
                            float(row["Volume"]),
                        )
                    )
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO candles
                    (symbol, interval, ts_utc, open, high, low, close, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    insert_rows,
                )

    fyers_symbol = resolve_fyers_symbol(ticker_symbol)
    interval_mapper = {
        "5m": "5",
        "15m": "15",
        "30m": "30",
        "60m": "60",
        "1d": "D",
        "1mo": "M",
    }
    if interval not in interval_mapper:
        print(f"Interval {interval} not supported.")
        return pd.DataFrame()

    start_ist = pd.Timestamp(start_date, tz=ist_tz)
    end_ist = pd.Timestamp(end_date, tz=ist_tz) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)

    if USE_LOCAL_DB:
        try:
            init_local_db(LOCAL_DB_PATH)
            cached_df = load_cached_candles(LOCAL_DB_PATH, fyers_symbol, interval, start_ist, end_ist)
            if ( not cached_df.empty and cached_df.index.min() <= start_ist and cached_df.index.max() >= end_ist):
                print(f"Using cached data for {ticker_symbol} ({interval}) {start_date} -> {end_date}")
                return cached_df

        except Exception as exc:
            print(f"Local DB error (cache read). Falling back to API: {exc}")


    data = {
        "symbol": fyers_symbol,
        "resolution": interval_mapper[interval],
        "date_format": "1",
        "range_from": start_date,
        "range_to": end_date,
        "cont_flag": "1",
    }
    try:
        response = fyers.history(data=data)
    except Exception as exc:
        print(f"Fyers data error for {ticker_symbol}: {exc}")
        return pd.DataFrame()

    if response.get("code") != 200 or not response.get("candles"):
        message = response.get("message", "No candles data")
        if "-INDEX" in fyers_symbol and "valid symbol" in message.lower():
            print(f"Fyers API Error for {ticker_symbol} ({fyers_symbol}): {message}. Fyers history API does not support index symbols.")
        else:
            print(f"Fyers API Error for {ticker_symbol} ({fyers_symbol}): {message}")
        return pd.DataFrame()

    df = pd.DataFrame(response["candles"])
    df.rename(
        columns={
            0: "Date",
            1: "Open",
            2: "High",
            3: "Low",
            4: "Close",
            5: "Volume",
        },
        inplace=True,
    )
    df["Date"] = pd.to_datetime(df["Date"], unit="s", utc=True).dt.tz_convert(ist_tz)
    df.set_index("Date", inplace=True)

    if USE_LOCAL_DB:
        try:
            store_candles(LOCAL_DB_PATH, fyers_symbol, interval, df)
            refreshed_df = load_cached_candles(
                LOCAL_DB_PATH, fyers_symbol, interval, start_ist, end_ist
            )
            if not refreshed_df.empty:
                return refreshed_df
        except Exception as exc:
            print(f"Local DB error (cache write). Continuing with API data: {exc}")

    return df

# =========================================================================
# STEP 7 : MAIN BACKTEST LOOP
# =========================================================================
def run_backtest(fyers: Optional[fyersModel.FyersModel], ticker: str, start_date: str, end_date: str) -> dict | None:
    """
    1) fetch HTF + LTF
    2) build zones + indicators
    3) iterate LTF bars and generate trades
    4) manage exits and log results
    """
    # TODO: port run_backtest in small chunks:
    #  - load data
    #  - build zones
    #  - prepare indicators + warmup
    #  - main LTF loop (entries)
    #  - trade management (exits)
    htf_data = get_fyers_data(fyers, ticker, HTF_INTERVAL, start_date, end_date)
    ltf_data = get_fyers_data(fyers, ticker, LTF_INTERVAL, start_date, end_date)

    if htf_data.empty or ltf_data.empty:
        print(f"Skipping {ticker}: missing LTF or HTF data.")
        return

    htf_prepared = prepare_htf_indicators(htf_data)
    htf_zones = build_htf_zones(htf_prepared)
    htf_scoring_data = htf_prepared
    ltf_data, start_bar = prepare_ltf_indicators(ltf_data)

    current_capital = INITIAL_CAPITAL
    trade_id_counter = 0
    open_trades: list[Trade] = []
    closed_trades: list[Trade] = []


    use_ltf_zones = USE_LTF_ZONES
    all_zones: list[GTFZone] = [] if use_ltf_zones else htf_zones

    prev_day = None
    prev_close_price = None
    prev_bar_time = None

    print(
        f"Fetched data for {ticker} | "
        f"LTF bars: {len(ltf_data)} | HTF bars: {len(htf_data)} | "
        f"HTF zones: {len(htf_zones)} | Warmup bars: {start_bar}"
    )
    print(
        f"HTF range (IST): {htf_data.index.min()} -> {htf_data.index.max()} | "
        f"LTF range (IST): {ltf_data.index.min()} -> {ltf_data.index.max()}"
    )

    os.makedirs(LOG_DIR, exist_ok=True)
    htf_zone_rows = []
    for zone in htf_zones:
        zone_time = get_zone_creation_time(zone, htf_data, ltf_data, False)
        htf_zone_rows.append(
            {
                "Ticker": ticker,
                "Zone_Index": zone.index,
                "Zone_Time_IST": format_htf_time_ist(zone_time),
                "Zone_Type": zone.type,
                "Is_Demand": zone.is_demand,
                "Base_Count": zone.base_count,
                "Proximal": zone.proximal,
                "Distal": zone.distal,
                "Hit_Count": zone.hit_count,
                "Consumed": zone.consumed,
                "Is_Fresh": zone.hit_count == 0 and not zone.consumed,
            }
        )
    if htf_zone_rows:
        ALL_HTF_ZONES.extend(htf_zone_rows)

    for i in range(start_bar, len(ltf_data)):
        current_bar = ltf_data.iloc[i]
        current_date = current_bar.name
        opened_trade_ids: set[int] = set()

        if prev_day is not None and current_date.date() != prev_day:
            for trade in list(open_trades):
                if (
                    IS_INTRADAY_STRATEGY
                    and trade.entry_date.date() == prev_day
                    and prev_close_price is not None
                ):
                    trade.status = "FORCED_EOD_CLOSE"
                    trade_exit_price = prev_close_price
                    brokerage_eod = get_brokerage_roundtrip(trade.entry, trade.qty)
                    gross_pnl_eod = (
                        trade.qty * (trade_exit_price - trade.entry)
                        if trade.trade_type == "BUY"
                        else trade.qty * (trade.entry - trade_exit_price)
                    )
                    trade.pnl = gross_pnl_eod - brokerage_eod
                    current_capital += trade.pnl
                    ALL_COMPLETED_TRADES.append(
                        {
                            "Ticker": ticker,
                            "ID": trade.index,
                            "HTF Zone Time": format_htf_time_ist(trade.htf_zone_time),
                            "HTF Zone Type": trade.htf_zone_type or "",
                            "HTF Proximal": trade.htf_zone_proximal
                            if trade.htf_zone_proximal is not None
                            else "",
                            "HTF Distal": trade.htf_zone_distal
                            if trade.htf_zone_distal is not None
                            else "",
                            "Entry Date": trade.entry_date.astimezone(ist_tz).strftime("%Y-%m-%d %H:%M:%S"),
                            "Exit Date": prev_bar_time.astimezone(ist_tz).strftime("%Y-%m-%d %H:%M:%S")
                            if prev_bar_time is not None
                            else "",
                            "Type": trade.trade_type,
                            "Entry Price": trade.entry,
                            "Exit Price": trade_exit_price,
                            "Stop Loss": trade.sl,
                            "Take Profit": trade.tp,
                            "Qty": trade.qty,
                            "Gross PnL": round(gross_pnl_eod, 2),
                            "Brokerage": round(brokerage_eod, 2),
                            "Status": "FORCED_EOD_CLOSE",
                            "Score": trade.score,
                            "PnL": round(trade.pnl, 2),
                            "Capital After": current_capital,
                        }
                    )
                    open_trades.remove(trade)
                    closed_trades.append(trade)

        current_open = float(current_bar["Open"])
        current_high = float(current_bar["High"])
        current_low = float(current_bar["Low"])
        current_close = float(current_bar["Close"])
        current_body = float(current_bar["Body"])
        current_range = float(current_bar["Range"])
        current_atr = float(current_bar["ATR"])

        if current_range == 0 or pd.isna(current_atr) or current_open == 0:
            continue

        # ------------------------------------------------------------
        # STEP B: Entry logic using HTF zones (limit-touch fill)
        # ------------------------------------------------------------
        current_time_ist = current_date.astimezone(ist_tz).time() if hasattr(current_date, "astimezone") else current_date.time()
        if current_time_ist >= ORDER_CUTOFF_TIME_IST:
            pass  # do not place new trades after cutoff
        else:
            for zone in all_zones:
                if zone.consumed:
                    continue
                zone_time = get_zone_creation_time(zone, htf_data, ltf_data, use_ltf_zones)
                interval_delta = interval_to_timedelta(LTF_INTERVAL) if use_ltf_zones else interval_to_timedelta(HTF_INTERVAL)
                zone_eligible_time = zone_time + interval_delta
                if pd.isna(zone_time) or current_date <= zone_eligible_time:
                    continue
                in_zone = current_low <= zone.proximal <= current_high
                if not in_zone:
                    continue
                if TRADE_ONLY_FRESH_HTF_ZONES and price_hit_zone_before(
                    ltf_data, zone_eligible_time, current_date, zone.proximal
                ):
                    continue  # price already hit this zone before → skip (not first touch)
                score_index = htf_scoring_data.index.get_indexer([current_date], method="ffill")[0]
                if score_index < 0:
                    score_index = 0
                score = check_trade_score(htf_scoring_data, zone, score_index)
                zone.hit_count += 1
                if score < MIN_TRADE_SCORE:
                    continue
                if ALLOWED_SCORES and score not in ALLOWED_SCORES:
                    continue

                if HTF_DIRECT_ENTRY_ON_PROXIMAL:
                    trade_type = "BUY" if zone.is_demand else "SELL"
                    entry = zone.proximal
                    sl = (
                        get_sl_from_proximal(entry, zone.is_demand)
                        if USE_PROXIMAL_PERCENT_SL
                        else zone.distal
                    )
                    tp = get_dynamic_tp(entry, sl, zone.type)
                    risk_per_trade = get_risk_per_trade(current_date)
                    if entry == sl:
                        continue
                    if USE_CAPITAL_BASED_QTY:
                        qty = max(1, int(INITIAL_CAPITAL / entry))
                    else:
                        qty = max(1, int(risk_per_trade / abs(entry - sl)))
                    trade_id_counter += 1
                    trade = Trade(
                        trade_id_counter,
                        current_date,
                        trade_type,
                        entry,
                        sl,
                        tp,
                        qty,
                        score,
                        risk_per_trade,
                        htf_zone_time=zone_time,
                        htf_zone_proximal=zone.proximal,
                        htf_zone_distal=zone.distal,
                        htf_zone_type=zone.type,
                    )
                    open_trades.append(trade)
                    opened_trade_ids.add(trade_id_counter)
                    zone.consumed = True
                    break
            

        # ------------------------------------------------------------
        # STEP C: Manage exits for open trades (TP/SL)
        # ------------------------------------------------------------
        for trade in list(open_trades):
            if trade.status != "OPEN":
                continue
            if trade.index in opened_trade_ids:
                continue

            if trade.trade_type == "BUY":
                hit_sl = current_low <= trade.sl
                hit_tp = current_high >= trade.tp
            else:  # SELL
                hit_sl = current_high >= trade.sl
                hit_tp = current_low <= trade.tp

            if hit_sl and hit_tp:
                # if both hit same bar, assume SL first (conservative)
                hit_tp = False

            if hit_sl:
                trade.status = "SL"
                exit_price_sl = trade.sl
                brokerage_sl = get_brokerage_roundtrip(trade.entry, trade.qty)
                gross_pnl_sl = (
                    trade.qty * (exit_price_sl - trade.entry)
                    if trade.trade_type == "BUY"
                    else trade.qty * (trade.entry - exit_price_sl)
                )
                trade.pnl = gross_pnl_sl - brokerage_sl
                current_capital += trade.pnl
                ALL_COMPLETED_TRADES.append(
                    {
                        "Ticker": ticker,
                        "ID": trade.index,
                        "HTF Zone Time": format_htf_time_ist(trade.htf_zone_time),
                        "HTF Zone Type": trade.htf_zone_type or "",
                        "HTF Proximal": trade.htf_zone_proximal
                        if trade.htf_zone_proximal is not None
                        else "",
                        "HTF Distal": trade.htf_zone_distal
                        if trade.htf_zone_distal is not None
                        else "",
                        "Entry Date": trade.entry_date.astimezone(ist_tz).strftime("%Y-%m-%d %H:%M:%S"),
                        "Exit Date": current_date.astimezone(ist_tz).strftime("%Y-%m-%d %H:%M:%S"),
                        "Type": trade.trade_type,
                        "Entry Price": trade.entry,
                        "Exit Price": exit_price_sl,
                        "Stop Loss": trade.sl,
                        "Take Profit": trade.tp,
                        "Qty": trade.qty,
                        "Gross PnL": round(gross_pnl_sl, 2),
                        "Brokerage": round(brokerage_sl, 2),
                        "Status": "SL",
                        "Score": trade.score,
                        "PnL": round(trade.pnl, 2),
                        "Capital After": current_capital,
                    }
                )
                open_trades.remove(trade)
                closed_trades.append(trade)
                continue

            if hit_tp:
                trade.status = "TP"
                exit_price_tp = trade.tp
                brokerage_tp = get_brokerage_roundtrip(trade.entry, trade.qty)
                gross_pnl_tp = (
                    trade.qty * (exit_price_tp - trade.entry)
                    if trade.trade_type == "BUY"
                    else trade.qty * (trade.entry - exit_price_tp)
                )
                trade.pnl = gross_pnl_tp - brokerage_tp
                current_capital += trade.pnl
                ALL_COMPLETED_TRADES.append(
                    {
                        "Ticker": ticker,
                        "ID": trade.index,
                        "HTF Zone Time": format_htf_time_ist(trade.htf_zone_time),
                        "HTF Zone Type": trade.htf_zone_type or "",
                        "HTF Proximal": trade.htf_zone_proximal
                        if trade.htf_zone_proximal is not None
                        else "",
                        "HTF Distal": trade.htf_zone_distal
                        if trade.htf_zone_distal is not None
                        else "",
                        "Entry Date": trade.entry_date.astimezone(ist_tz).strftime("%Y-%m-%d %H:%M:%S"),
                        "Exit Date": current_date.astimezone(ist_tz).strftime("%Y-%m-%d %H:%M:%S"),
                        "Type": trade.trade_type,
                        "Entry Price": trade.entry,
                        "Exit Price": exit_price_tp,
                        "Stop Loss": trade.sl,
                        "Take Profit": trade.tp,
                        "Qty": trade.qty,
                        "Gross PnL": round(gross_pnl_tp, 2),
                        "Brokerage": round(brokerage_tp, 2),
                        "Status": "TP",
                        "Score": trade.score,
                        "PnL": round(trade.pnl, 2),
                        "Capital After": current_capital,
                    }
                )
                open_trades.remove(trade)
                closed_trades.append(trade)

        prev_day = current_date.date()
        prev_close_price = current_close
        prev_bar_time = current_date
    total_trades = len(closed_trades)
    total_pnl = sum(trade.pnl for trade in closed_trades)
    win_trades = sum(1 for trade in closed_trades if trade.pnl > 0)
    win_rate = (win_trades / total_trades * 100.0) if total_trades > 0 else 0.0
    result = {
        "Ticker": ticker,
        "Total Trades": total_trades,
        "Win Rate": win_rate,
        "Total P&L": total_pnl,
        "Final Capital": current_capital,
        "Status": "COMPLETED",
    }
    ALL_SUMMARY_RESULTS.append(result)
    print(
        f"{ticker} completed: Trades={total_trades} | "
        f"WinRate={win_rate:.2f}% | PnL={total_pnl:.2f}"
    )
    return result



# =========================================================================
# STEP 8: MAIN FUNCTION
# =========================================================================
def main() -> None:
    fyers = None
    if not USE_DB:
        client_id = os.getenv("CLIENT_ID")
        access_token = os.getenv("ACCESS_TOKEN")
        if not client_id or not access_token:
            raise ValueError(
                "Missing CLIENT_ID or ACCESS_TOKEN in .env. Set USE_DB=1 to use SQLite (data/ohlcv15.db) instead."
            )
        clean_token = access_token.split(":", 1)[1] if ":" in access_token else access_token
        fyers = fyersModel.FyersModel(
            client_id=client_id,
            token=clean_token,
            is_async=False,
            log_path=os.getcwd(),
        )
    else:
        print("Data source: SQLite (data/ohlcv15.db from pipeline)")

    if not os.path.isfile(STOCK_LIST_FILE):
        raise FileNotFoundError(f"Stock list not found: {STOCK_LIST_FILE}")

    tickers = []
    with open(STOCK_LIST_FILE, "r", encoding="utf-8") as handle:
        tickers = [line.strip() for line in handle if line.strip() and not line.strip().startswith("#")]

    for ticker in tickers:
        run_backtest(fyers, ticker, START_DATE, END_DATE)

    if not ALL_SUMMARY_RESULTS:
        print("\nNo completed backtests to report.")
        return

    summary_df = pd.DataFrame(ALL_SUMMARY_RESULTS)
    summary_df = summary_df.sort_values(by="Total P&L", ascending=False).reset_index(drop=True)
    trades_df = pd.DataFrame(ALL_COMPLETED_TRADES)
    total_portfolio_pnl = summary_df["Total P&L"].sum()
    portfolio_capital_after = INITIAL_CAPITAL + total_portfolio_pnl

    # Detailed_Trades "Capital After" is per-ticker running capital (each ticker starts at INITIAL_CAPITAL).
    # Add PORTFOLIO row so report shows (Initial Capital + total P&L) in one place.
    total_trades_count = len(trades_df)
    portfolio_win_rate = (
        (trades_df["PnL"] > 0).sum() / total_trades_count * 100.0 if total_trades_count else 0.0
    )
    portfolio_row = {
        "Ticker": "PORTFOLIO",
        "Total Trades": total_trades_count,
        "Win Rate": portfolio_win_rate,
        "Total P&L": total_portfolio_pnl,
        "Final Capital": portfolio_capital_after,
        "Status": "Initial + P&L",
    }
    summary_df["Portfolio Capital After"] = pd.NA
    summary_df = pd.concat(
        [summary_df, pd.DataFrame([portfolio_row])],
        ignore_index=True,
    )
    summary_df.loc[summary_df["Ticker"] == "PORTFOLIO", "Portfolio Capital After"] = (
        portfolio_capital_after
    )

    print("\n" + "=" * 80)
    print("CONSOLIDATED MULTI-ASSET BACKTEST REPORT")
    print(f"Total Portfolio P&L (Sum of all stocks): ₹{total_portfolio_pnl:,.2f}")
    print(f"Portfolio Capital After (Initial {INITIAL_CAPITAL:,.0f} + P&L): ₹{portfolio_capital_after:,.2f}")
    print("=" * 80)

    summary_df["Total P&L"] = summary_df["Total P&L"].apply(
        lambda x: f"₹{x:,.2f}" if isinstance(x, (int, float)) else x
    )
    summary_df["Win Rate"] = summary_df["Win Rate"].apply(
        lambda x: f"{x:.2f}%" if isinstance(x, (int, float)) else x
    )
    summary_df["Portfolio Capital After"] = summary_df["Portfolio Capital After"].apply(
        lambda x: f"₹{x:,.2f}" if pd.notna(x) and isinstance(x, (int, float)) else ""
    )
    summary_df = summary_df.drop(columns=["Final Capital"], errors="ignore")
    print(summary_df.to_string(index=True))
    print("=" * 80)

    os.makedirs(LOG_DIR, exist_ok=True)
    summary_csv = os.path.join(LOG_DIR, "summary_report.csv")
    trades_csv = os.path.join(LOG_DIR, "detailed_trades.csv")
    htf_zones_csv = os.path.join(LOG_DIR, "htf_zones.csv")
    summary_df.to_csv(summary_csv, index=False)
    trades_df.to_csv(trades_csv, index=False)
    print(f"\nSummary CSV saved: {os.path.abspath(summary_csv)}")
    print(f"Trades CSV saved: {os.path.abspath(trades_csv)}")
    if ALL_HTF_ZONES:
        htf_zone_df = pd.DataFrame(ALL_HTF_ZONES)
        htf_zone_df.to_csv(htf_zones_csv, index=False)
        print(f"HTF zones CSV saved: {os.path.abspath(htf_zones_csv)}")

    try:
        os.makedirs(REPORTS_DIR, exist_ok=True)
        with pd.ExcelWriter(REPORT_FILE, engine="openpyxl") as writer:
            summary_df.to_excel(writer, sheet_name="Summary_Report", index=False)
            trades_df.to_excel(writer, sheet_name="Detailed_Trades", index=False)
        print(f"\nDetailed Excel Report Saved: {os.path.abspath(REPORT_FILE)}")
    except Exception as exc:
        print(f"\nFATAL ERROR SAVING EXCEL: {exc}")
        print("Please ensure 'openpyxl' is installed: pip install openpyxl")

if __name__ == "__main__":
    main()

