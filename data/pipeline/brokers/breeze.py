"""
Breeze (ICICI Direct) adapter. Fetches OHLCV via breeze-connect get_historical_data.
Supports 5m (5minute) and 15m (fetched as 5minute then resampled to 15m).
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any

from .. import config
from .base import Bar, filter_bars_to_range

IST = ZoneInfo("Asia/Kolkata")

BreezeConnect = None
try:
    from breeze_connect import BreezeConnect
except ImportError:
    pass

# Breeze: 100 calls/min, 5000/day. Throttle so 200 symbols (200 calls) stay under 100/min (~2 min total).
BREEZE_MIN_INTERVAL = 0.65  # seconds between API calls (60/100 = 0.6; use 0.65 to stay under 100/min)
_breeze_last_call_time: float = 0.0

# Breeze: 1minute, 5minute, 30minute, 1day (no 15m) -> we use 5minute and resample for 15m
BREEZE_INTERVAL_MAP = {
    "5m": "5minute",
    "15m": "5minute",  # fetch 5m then resample in code
    "1d": "1day",
}

# Last diagnostic when fetch returned no data (for pipeline to log)
_breeze_last_reason: str | None = None
# Cache NSE symbol -> ISEC code so we don't call get_names repeatedly per symbol
_breeze_isec_cache: dict[str, str | None] = {}
# Reuse one Breeze session per run instead of creating per symbol
_breeze_client: Any = None


def get_last_breeze_reason() -> str | None:
    """Return the last reason Breeze returned no data (Status/Error/Success empty)."""
    return _breeze_last_reason


def _set_breeze_diagnostic(msg: str | None) -> None:
    global _breeze_last_reason
    _breeze_last_reason = msg


def _breeze_rate_limit() -> None:
    """Enforce min interval between Breeze API calls (100/min limit)."""
    global _breeze_last_call_time
    now = time.time()
    elapsed = now - _breeze_last_call_time
    if elapsed < BREEZE_MIN_INTERVAL and _breeze_last_call_time > 0:
        time.sleep(BREEZE_MIN_INTERVAL - elapsed)
    _breeze_last_call_time = time.time()


def _ensure_dotenv() -> None:
    env_path = config.get_project_root() / ".env"
    if env_path.exists():
        try:
            from dotenv import load_dotenv
            load_dotenv(env_path)
        except ImportError:
            pass


def _get_client() -> Any:
    """Return cached Breeze session or create one (reuse per run)."""
    global _breeze_client
    if _breeze_client is not None:
        return _breeze_client
    _ensure_dotenv()
    if BreezeConnect is None:
        raise RuntimeError("Breeze requires breeze-connect. pip install breeze-connect")
    api_key = os.environ.get("BREEZE_API_KEY") or os.environ.get("BREEZE_APP_KEY")
    api_secret = os.environ.get("BREEZE_SECRET_KEY") or os.environ.get("BREEZE_API_SECRET")
    session_token = os.environ.get("BREEZE_SESSION_TOKEN") or os.environ.get("BREEZE_SESSION_KEY")
    if not all([api_key, api_secret, session_token]):
        raise ValueError(
            "Set BREEZE_API_KEY, BREEZE_SECRET_KEY, BREEZE_SESSION_TOKEN (or BREEZE_APP_KEY, BREEZE_API_SECRET, BREEZE_SESSION_KEY) in .env"
        )
    isec = BreezeConnect(api_key=api_key)
    isec.generate_session(api_secret=api_secret, session_token=session_token)
    _breeze_client = isec
    return _breeze_client


def _parse_breeze_datetime(s: str) -> str:
    """Convert Breeze 'YYYY-MM-DD HH:MM:SS' (IST) to IST ISO string."""
    try:
        dt = datetime.strptime(s.strip()[:19], "%Y-%m-%d %H:%M:%S")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.isoformat()
    except Exception:
        return s


def _breeze_historical_request(
    client: Any,
    breeze_interval: str,
    from_str: str,
    to_str: str,
    stock_code: str,
) -> dict | None:
    """Call get_historical_data_v2; return response dict or None on failure (sets diagnostic)."""
    _breeze_rate_limit()
    try:
        response = client.get_historical_data_v2(
            interval=breeze_interval,
            from_date=from_str,
            to_date=to_str,
            stock_code=stock_code,
            exchange_code="NSE",
            product_type="cash",
        )
    except Exception as e:
        _set_breeze_diagnostic(f"Exception: {e}")
        return None
    if not response:
        _set_breeze_diagnostic("No response from API")
        return None
    err = response.get("Error")
    status = response.get("Status")
    if err or status != 200:
        _set_breeze_diagnostic(f"Status={status} Error={err!r}")
        return None
    return response


def _resolve_breeze_isec_code(client: Any, nse_symbol: str) -> str | None:
    """Resolve NSE symbol to Breeze ISEC stock code via get_names (for symbols that need it). Returns None on failure. Cached per symbol."""
    key = nse_symbol.upper()
    if key in _breeze_isec_cache:
        return _breeze_isec_cache[key]
    _breeze_rate_limit()
    try:
        result = client.get_names(exchange_code="NSE", stock_code=nse_symbol)
    except Exception:
        _breeze_isec_cache[key] = None
        return None
    if not isinstance(result, dict) or result.get("Status") == 500:
        _breeze_isec_cache[key] = None
        return None
    isec = result.get("isec_stock_code") or result.get("exchange_stock_code")
    _breeze_isec_cache[key] = isec
    return isec


def _resample_5m_to_15m(bars: list[Bar]) -> list[Bar]:
    """
    Aggregate 5m bars to 15m by bucket (09:15, 09:30, 09:45, ...).
    Each 5m bar is assigned to the 15m candle it belongs to (e.g. 09:25 -> 09:15 bucket),
    so we get 09:15 as first bar even when Breeze returns 5m starting at 09:25.
    """
    if not bars:
        return []
    from collections import defaultdict
    buckets: dict[str, list[Bar]] = defaultdict(list)
    for b in bars:
        dt = datetime.fromisoformat(b["datetime"])
        # 15m bucket start: floor minute to 0, 15, 30, 45
        bucket_dt = dt.replace(minute=(dt.minute // 15) * 15, second=0, microsecond=0)
        bucket_str = bucket_dt.isoformat()
        buckets[bucket_str].append(b)
    out: list[Bar] = []
    for bucket_str in sorted(buckets.keys()):
        chunk = buckets[bucket_str]
        if not chunk:
            continue
        first, last = chunk[0], chunk[-1]
        out.append({
            "datetime": bucket_str,
            "open": first["open"],
            "high": max(b["high"] for b in chunk),
            "low": min(b["low"] for b in chunk),
            "close": last["close"],
            "volume": sum(b["volume"] for b in chunk),
        })
    return out


def fetch_breeze(
    symbol: str,
    interval: str,
    from_datetime: str,
    to_datetime: str,
) -> list[Bar]:
    """
    Fetch candles from Breeze for the given range (IST).
    Returns list of bars; empty list on failure or no data.
    """
    breeze_interval = BREEZE_INTERVAL_MAP.get(interval)
    if not breeze_interval:
        return []
    try:
        client = _get_client()
    except Exception:
        return []
    # Breeze API expects from_date, to_date (ISO with Z = UTC)
    from_dt = datetime.fromisoformat(from_datetime.replace("Z", "+00:00"))
    to_dt = datetime.fromisoformat(to_datetime.replace("Z", "+00:00"))
    if from_dt.tzinfo:
        from_dt = from_dt.astimezone(IST)
    if to_dt.tzinfo:
        to_dt = to_dt.astimezone(IST)
    from_utc = from_dt.astimezone(ZoneInfo("UTC"))
    to_utc = to_dt.astimezone(ZoneInfo("UTC"))
    from_str = from_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    to_str = to_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    # NSE cash equity: must use get_historical_data_v2 (v1 only supports F&O; v1 + product_type=cash -> "No Data Found")
    # Breeze uses two code formats: NSE symbol (e.g. RELIANCE) and ISEC code (e.g. RELIND). Some symbols need ISEC.
    stock_code = symbol.strip().upper()
    response = _breeze_historical_request(client, breeze_interval, from_str, to_str, stock_code)
    if response is None:
        return []
    raw = response.get("Success")
    if raw is None or (isinstance(raw, list) and len(raw) == 0):
        # Retry with ISEC stock code from get_names (e.g. AXISBANK -> different internal code)
        isec_code = _resolve_breeze_isec_code(client, stock_code)
        if isec_code and isec_code.upper() != stock_code:
            response = _breeze_historical_request(client, breeze_interval, from_str, to_str, isec_code.upper())
            if response is not None:
                raw = response.get("Success")
        if raw is None or (isinstance(raw, list) and len(raw) == 0):
            _set_breeze_diagnostic(
                "Success empty. Common causes: (1) Session token expired - regenerate at ICICI Breeze; "
                "(2) Date is non-trading (weekend/holiday); (3) stock_code not found."
            )
            return []
    if not isinstance(raw, list):
        _set_breeze_diagnostic(f"Success not a list: {type(raw)}")
        return []
    _set_breeze_diagnostic(None)  # clear on success path
    bars: list[Bar] = []
    for row in raw:
        if isinstance(row, dict):
            dt_str = _parse_breeze_datetime(str(row.get("datetime", "")))
            bars.append({
                "datetime": dt_str,
                "open": float(row.get("open", 0)),
                "high": float(row.get("high", 0)),
                "low": float(row.get("low", 0)),
                "close": float(row.get("close", 0)),
                "volume": float(row.get("volume", 0)),
            })
        else:
            continue
    if interval == "15m" and breeze_interval == "5minute":
        bars = _resample_5m_to_15m(bars)
    return filter_bars_to_range(bars, from_datetime, to_datetime)
