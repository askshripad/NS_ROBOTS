"""
Fyers API adapter. Fetches OHLCV for (symbol, interval, from_datetime, to_datetime).
Returns list of bars; on failure returns [] so pipeline can try next broker.
"""

from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import config
from .base import normalize_bars, filter_bars_to_range, Bar

IST = ZoneInfo("Asia/Kolkata")

FyersModel = None
try:
    from fyers_apiv3 import fyersModel as _FyersModel
    FyersModel = _FyersModel
except ImportError:
    pass

FYERS_INTERVAL_MAP = {"5m": "5", "15m": "15", "30m": "30", "60m": "60", "1d": "D"}


def _resolve_fyers_symbol(symbol: str) -> str:
    if ":" in symbol:
        return symbol
    return f"NSE:{symbol}-EQ"


# Reuse one Fyers client per run instead of creating per symbol
_fyers_client = None
# Last reason when fetch failed (for pipeline to log)
_fyers_last_reason: str | None = None


def get_last_fyers_reason() -> str | None:
    """Return the last reason Fyers returned no data (e.g. 401 token expired)."""
    return _fyers_last_reason


def _ensure_dotenv() -> None:
    env_path = config.get_project_root() / ".env"
    if env_path.exists():
        try:
            from dotenv import load_dotenv
            load_dotenv(env_path)
        except ImportError:
            pass


def _get_client():
    """Return cached Fyers client or create one (reuse per run)."""
    global _fyers_client
    if _fyers_client is not None:
        return _fyers_client
    _ensure_dotenv()
    if FyersModel is None:
        raise RuntimeError("Fyers requires fyers-apiv3. pip install fyers-apiv3")
    client_id = os.environ.get("CLIENT_ID") or os.environ.get("FYERS_CLIENT_ID")
    access_token = os.environ.get("ACCESS_TOKEN") or os.environ.get("FYERS_ACCESS_TOKEN")
    if not client_id or not access_token:
        raise ValueError("Set CLIENT_ID and ACCESS_TOKEN (or FYERS_*) in .env")
    # Use pipeline logs dir (data/logs/) so Fyers SDK logs sit with pipeline_historical_*.log
    log_path = config.get_logs_dir()
    log_path.mkdir(parents=True, exist_ok=True)
    _fyers_client = FyersModel.FyersModel(client_id=client_id, token=access_token, log_path=str(log_path))
    return _fyers_client


def _iso_to_date(iso_dt: str) -> str:
    """Return YYYY-MM-DD from ISO datetime string."""
    dt = datetime.fromisoformat(iso_dt.replace("Z", "+00:00"))
    if dt.tzinfo:
        dt = dt.astimezone(IST)
    return dt.strftime("%Y-%m-%d")


def fetch_fyers(
    symbol: str,
    interval: str,
    from_datetime: str,
    to_datetime: str,
) -> list[Bar]:
    """
    Fetch candles from Fyers for the given range (IST).
    Returns list of bars; empty list on failure or no data.
    """
    res = FYERS_INTERVAL_MAP.get(interval)
    if not res:
        return []
    try:
        fyers = _get_client()
    except Exception:
        return []
    fyers_symbol = _resolve_fyers_symbol(symbol)
    range_from = _iso_to_date(from_datetime)
    range_to = _iso_to_date(to_datetime)
    data = {
        "symbol": fyers_symbol,
        "resolution": res,
        "date_format": "1",
        "range_from": range_from,
        "range_to": range_to,
        "cont_flag": "1",
    }
    global _fyers_last_reason
    try:
        response = fyers.history(data=data)
    except Exception as e:
        _fyers_last_reason = str(e)
        return []
    if response.get("code") == 401:
        _fyers_last_reason = "401 Unauthorized - access token expired or invalid; run auth/fyers_auth.py to regenerate"
        return []
    if response.get("code") != 200 or not response.get("candles"):
        _fyers_last_reason = response.get("message") or f"code={response.get('code')}"
        return []
    _fyers_last_reason = None
    import pandas as pd
    df = pd.DataFrame(response["candles"])
    df.rename(columns={0: "Date", 1: "Open", 2: "High", 3: "Low", 4: "Close", 5: "Volume"}, inplace=True)
    df["Date"] = pd.to_datetime(df["Date"], unit="s", utc=True).dt.tz_convert(IST)
    df.set_index("Date", inplace=True)
    bars = normalize_bars(df)
    return filter_bars_to_range(bars, from_datetime, to_datetime)
