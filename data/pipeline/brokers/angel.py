"""
Angel One SmartAPI adapter. Fetches OHLCV for (symbol, interval, from_datetime, to_datetime).
Returns list of bars; on failure returns [] so pipeline can try next broker.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from .. import config
from .base import normalize_bars, filter_bars_to_range, Bar

IST = ZoneInfo("Asia/Kolkata")

# Optional imports (pip install smartapi-python pyotp)
SmartConnect = None
pyotp = None
_angel_import_error: str | None = None
try:
    from SmartApi import SmartConnect
    import pyotp
except ImportError as e:
    _angel_import_error = str(e)

ANGEL_INTERVAL_MAP = {"5m": "FIVE_MINUTE", "15m": "FIFTEEN_MINUTE", "30m": "THIRTY_MINUTE", "60m": "ONE_HOUR", "1d": "ONE_DAY"}
ANGEL_MASTER_URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
ANGEL_MASTER_MAX_AGE_HOURS = 24
_token_cache: dict[tuple[str, str], tuple[str, str]] = {}

# Last reason when fetch returned no data (for pipeline to log)
_angel_last_reason: str | None = None
# Reuse one session per run (like backtest) instead of logging in per symbol
_angel_client: Any = None
# Rate limit: Angel Search Scrip = 1/sec; Candle Data = 10/sec. Throttle to avoid "exceeding access rate".
_angel_last_call_time: float = 0.0
ANGEL_MIN_INTERVAL = 2.0  # seconds between Angel API calls (conservative; backtest has no multi-gap load)
# When Angel returns TooManyRequests (AB1004), disable Angel until end of day IST so pipeline routes to Fyers.
_angel_disabled_until: Optional[datetime] = None


def get_last_angel_reason() -> str | None:
    """Return the last reason Angel returned no data (no token, no candles, or exception)."""
    return _angel_last_reason


def _set_angel_reason(msg: str | None) -> None:
    global _angel_last_reason
    _angel_last_reason = msg


def _angel_end_of_today_ist() -> datetime:
    """End of current day IST (23:59:59) so we can disable Angel until tomorrow."""
    now = datetime.now(IST)
    return now.replace(hour=23, minute=59, second=59, microsecond=0)


def _is_angel_disabled() -> bool:
    """True if Angel was disabled due to TooManyRequests and we're still in the same day (IST)."""
    global _angel_disabled_until
    if _angel_disabled_until is None:
        return False
    now = datetime.now(IST)
    if now > _angel_disabled_until:
        _angel_disabled_until = None
        return False
    return True


def _disable_angel_for_today() -> None:
    """Call when Angel returns TooManyRequests; subsequent fetch_angel() will return [] until end of day IST."""
    global _angel_disabled_until
    _angel_disabled_until = _angel_end_of_today_ist()


def _ensure_dotenv() -> None:
    env_path = config.get_project_root() / ".env"
    if env_path.exists():
        try:
            from dotenv import load_dotenv
            load_dotenv(env_path)
        except ImportError:
            pass


def _angel_datetime_to_request(iso_dt: str) -> str:
    """Convert ISO datetime to Angel format 'YYYY-MM-DD HH:MM'."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    dt = datetime.fromisoformat(iso_dt.replace("Z", "+00:00"))
    if dt.tzinfo:
        dt = dt.astimezone(ZoneInfo("Asia/Kolkata"))
    return dt.strftime("%Y-%m-%d %H:%M")


def _load_contract_master() -> list[dict]:
    """Load Angel contract master from project root. Download every 24h to keep updated."""
    root = config.get_project_root()
    master_file = root / "angel_contract_master.json"
    if master_file.exists() and (time.time() - master_file.stat().st_mtime) < ANGEL_MASTER_MAX_AGE_HOURS * 3600:
        try:
            return json.loads(master_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    try:
        import requests
        r = requests.get(ANGEL_MASTER_URL, timeout=30)
        r.raise_for_status()
        data = r.json()
        master_file.write_text(json.dumps(data), encoding="utf-8")
        return data
    except Exception:
        return []


def _find_token_in_master(exchange: str, search_text: str) -> tuple[Optional[str], Optional[str]]:
    target = "".join(c for c in search_text.upper() if c.isalnum())
    for row in _load_contract_master():
        if (row.get("exch_seg") or "").upper() != exchange.upper():
            continue
        ts = (row.get("tradingsymbol") or row.get("symbol") or "").strip()
        norm = "".join(c for c in ts.upper() if c.isalnum())
        if norm == target or (ts.endswith("-EQ") and norm.replace("EQ", "") == target.replace("EQ", "")):
            token = row.get("symboltoken") or row.get("token")
            if token:
                return str(token), ts
    return None, None


def _get_angel_token(smart_api: Any, ticker: str) -> tuple[Optional[str], Optional[str]]:
    exchange = "NSE"
    search_text = f"{ticker.strip().upper()}-EQ"
    cache_key = (exchange, search_text)
    if cache_key in _token_cache:
        return _token_cache[cache_key]
    try:
        resp = smart_api.searchScrip(exchange=exchange, searchscrip=search_text)
    except Exception as e:
        err = str(e).lower()
        if "rate" in err or "access" in err:
            time.sleep(2)
            try:
                resp = smart_api.searchScrip(exchange=exchange, searchscrip=search_text)
            except Exception:
                resp = {}
        else:
            resp = {}
    data = (resp or {}).get("data") or []
    if data:
        for row in data:
            if (row.get("tradingsymbol") or "").upper() == search_text:
                token, sym = row.get("symboltoken"), row.get("tradingsymbol")
                if token and sym:
                    _token_cache[cache_key] = (str(token), sym)
                    return str(token), sym
        first = data[0]
        token, sym = first.get("symboltoken"), first.get("tradingsymbol")
        if token and sym:
            _token_cache[cache_key] = (str(token), sym)
            return str(token), sym
    token, sym = _find_token_in_master(exchange, search_text)
    if token and sym:
        _token_cache[cache_key] = (token, sym)
        return token, sym
    _set_angel_reason(f"no token for {ticker} ({search_text}); ensure angel_contract_master.json in project root (refreshed daily)")
    return None, None


def _get_client() -> Any:
    """Return cached Angel session or create one (reuse per run like backtest)."""
    global _angel_client
    if _angel_client is not None:
        return _angel_client
    _ensure_dotenv()
    if SmartConnect is None or pyotp is None:
        msg = "Angel One requires smartapi-python and pyotp. pip install smartapi-python pyotp"
        if _angel_import_error:
            msg += f" (import error: {_angel_import_error})"
        raise RuntimeError(msg)
    api_key = os.environ.get("ANGEL_API_KEY")
    client_code = os.environ.get("ANGEL_CLIENT_CODE")
    password = os.environ.get("ANGEL_MPIN") or os.environ.get("ANGEL_PASSWORD")
    totp_secret = os.environ.get("ANGEL_TOTP_SECRET")
    if not all([api_key, client_code, password, totp_secret]):
        raise ValueError("Set ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_MPIN (or ANGEL_PASSWORD), ANGEL_TOTP_SECRET in .env")
    # Angel SmartApi SDK creates "logs/<date>/app.log" relative to cwd; use data/logs
    data_dir = config.get_project_root() / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chdir(data_dir)
    except OSError:
        pass
    # Avoid burst: wait before first login (e.g. if user ran pipeline twice in a row)
    time.sleep(2)
    smart_api = SmartConnect(api_key=api_key)
    totp_code = pyotp.TOTP(totp_secret).now()

    def _do_login() -> None:
        session = smart_api.generateSession(clientCode=client_code, password=password, totp=totp_code)
        if not session.get("status"):
            raise RuntimeError(session.get("message", "Angel login failed"))
        smart_api.getfeedToken()

    try:
        _do_login()
    except Exception as e:
        err = str(e).lower()
        if "rate" in err or "access" in err or "denied" in err:
            time.sleep(5)
            _do_login()
        else:
            raise
    _angel_client = smart_api
    return _angel_client


def _angel_rate_limit() -> None:
    """Enforce min interval between Angel API calls to avoid 'exceeding access rate'."""
    global _angel_last_call_time
    now = time.time()
    elapsed = now - _angel_last_call_time
    if elapsed < ANGEL_MIN_INTERVAL and _angel_last_call_time > 0:
        time.sleep(ANGEL_MIN_INTERVAL - elapsed)
    _angel_last_call_time = time.time()


def fetch_angel(
    symbol: str,
    interval: str,
    from_datetime: str,
    to_datetime: str,
) -> list[Bar]:
    """
    Fetch candles from Angel One for the given range (IST).
    Returns list of bars; empty list on failure or no data.
    On TooManyRequests (AB1004), Angel is disabled until end of day IST so pipeline routes to Fyers.
    """
    _set_angel_reason(None)
    if _is_angel_disabled():
        _set_angel_reason("Angel disabled for today (TooManyRequests); route to Fyers")
        return []
    interval_key = ANGEL_INTERVAL_MAP.get(interval)
    if not interval_key:
        _set_angel_reason(f"unsupported interval: {interval}")
        return []
    try:
        client = _get_client()
    except Exception as e:
        _set_angel_reason(f"login/session failed: {e}")
        return []
    _angel_rate_limit()
    symbol_token, _ = _get_angel_token(client, symbol)
    if not symbol_token:
        return []
    from_str = _angel_datetime_to_request(from_datetime)
    to_str = _angel_datetime_to_request(to_datetime)
    request_data = {
        "exchange": "NSE",
        "symboltoken": symbol_token,
        "interval": interval_key,
        "fromdate": from_str,
        "todate": to_str,
    }
    _angel_rate_limit()
    try:
        response = client.getCandleData(request_data)
    except Exception as e:
        err = str(e).lower()
        if "toomanyrequests" in err or "ab1004" in err:
            _disable_angel_for_today()
            _set_angel_reason("TooManyRequests; Angel disabled for today — route to Fyers")
            return []
        _set_angel_reason(f"getCandleData error: {e}")
        return []
    global _angel_last_call_time
    _angel_last_call_time = time.time()
    if not response.get("status") or not response.get("data"):
        msg = (response.get("message") or "").lower()
        if "toomanyrequests" in msg or response.get("errorcode") == "AB1004":
            _disable_angel_for_today()
            _set_angel_reason("TooManyRequests; Angel disabled for today — route to Fyers")
            return []
        _set_angel_reason(response.get("message") or "getCandleData returned no data")
        return []
    import pandas as pd
    df = pd.DataFrame(
        response["data"],
        columns=["Date", "Open", "High", "Low", "Close", "Volume"],
    )
    df["Date"] = pd.to_datetime(df["Date"])
    bars = normalize_bars(df)
    out = filter_bars_to_range(bars, from_datetime, to_datetime)
    if not out and bars:
        _set_angel_reason("getCandleData returned data but none in requested range (check date/tz)")
    elif out:
        _set_angel_reason(None)
    return out
