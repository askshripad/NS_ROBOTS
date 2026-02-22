"""
Broker adapter contract and normalization.
Input: symbol, interval, from_datetime, to_datetime (IST, ISO).
Output: list of bars, each { datetime, open, high, low, close, volume } (datetime = IST ISO, rest float).
"""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")

# Bar dict: datetime (str ISO IST), open, high, low, close, volume (float)
Bar = dict[str, Any]


def normalize_bars(
    rows: list[tuple] | pd.DataFrame,
    *,
    datetime_col: str = "datetime",
    source_tz: ZoneInfo | None = IST,
) -> list[Bar]:
    """
    Convert broker response (list of (ts, o, h, l, c, v) or DataFrame) to list of bar dicts.
    Each bar: { datetime: str (IST ISO), open, high, low, close, volume: float }.
    """
    if isinstance(rows, pd.DataFrame):
        return _normalize_df(rows, source_tz=source_tz)
    out: list[Bar] = []
    for r in rows:
        if len(r) < 6:
            continue
        ts, o, h, l, c, v = r[0], r[1], r[2], r[3], r[4], r[5]
        dt_str = _to_ist_iso(ts, source_tz=source_tz)
        out.append({
            "datetime": dt_str,
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
            "volume": float(v) if v is not None else 0.0,
        })
    return out


def _to_ist_iso(ts: Any, *, source_tz: ZoneInfo | None = IST) -> str:
    """
    Convert timestamp to IST ISO string, canonical form without microseconds.
    Must match db._expected_bar_datetimes format (e.g. 2026-01-30T09:15:00+05:30)
    so gap detection finds stored bars.
    """
    if isinstance(ts, (int, float)):
        dt = pd.Timestamp(ts, unit="s", tz="UTC").tz_convert(IST)
    elif isinstance(ts, str):
        dt = pd.to_datetime(ts)
        if dt.tzinfo is None and source_tz:
            dt = dt.tz_localize(source_tz)
        elif dt.tzinfo:
            dt = dt.tz_convert(IST)
        else:
            dt = dt.tz_localize(IST)
    else:
        dt = pd.Timestamp(ts)
        if dt.tzinfo is None and source_tz:
            dt = dt.tz_localize(source_tz)
        else:
            dt = dt.tz_convert(IST)
    # Strip microseconds so stored keys match gaps() expected format
    dt = dt.replace(microsecond=0)
    return dt.isoformat()


def _normalize_df(df: pd.DataFrame, *, source_tz: ZoneInfo | None = IST) -> list[Bar]:
    """DataFrame with Date index or datetime column and Open/High/Low/Close/Volume (or lowercase)."""
    if df.empty:
        return []
    df = df.copy()
    # If index is Date-like, bring to column
    if df.index.name in ("Date", "date") or (hasattr(df.index, "name") and (df.index.name or "").lower() == "date"):
        df = df.reset_index()
    # Unify column names to lowercase
    col_map = {c: c.lower() for c in df.columns if c in ("Open", "High", "Low", "Close", "Volume", "Date")}
    df = df.rename(columns=col_map)
    if "date" in df.columns and "datetime" not in df.columns:
        df["datetime"] = df["date"]
    if "datetime" not in df.columns:
        return []
    # Ensure OHLCV
    for key in ("open", "high", "low", "close", "volume"):
        if key not in df.columns:
            df[key] = 0.0 if key == "volume" else None
    out: list[Bar] = []
    for _, row in df.iterrows():
        dt = row["datetime"]
        dt_str = _to_ist_iso(dt, source_tz=source_tz)
        out.append({
            "datetime": dt_str,
            "open": float(row.get("open") or 0),
            "high": float(row.get("high") or 0),
            "low": float(row.get("low") or 0),
            "close": float(row.get("close") or 0),
            "volume": float(row.get("volume") or 0),
        })
    return out


def filter_bars_to_range(bars: list[Bar], from_dt: str, to_dt: str) -> list[Bar]:
    """Keep only bars with datetime in [from_dt, to_dt] (inclusive)."""
    return [b for b in bars if from_dt <= b["datetime"] <= to_dt]
