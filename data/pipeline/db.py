"""
DB layer for OHLCV candles. SQLite at data/ohlcv15.db.
Schema: candles(symbol, interval, datetime, open, high, low, close, volume, source, createdtime).
All datetimes IST (Asia/Kolkata), stored as ISO strings. createdtime = when row was first inserted (IST).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from typing import Any

import pandas as pd

from . import config

IST = ZoneInfo("Asia/Kolkata")

# Table and index
TABLE = "candles"
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS candles (
    symbol      TEXT NOT NULL,
    interval    TEXT NOT NULL,
    datetime    TEXT NOT NULL,
    open        REAL NOT NULL,
    high        REAL NOT NULL,
    low         REAL NOT NULL,
    close       REAL NOT NULL,
    volume      REAL NOT NULL,
    source      TEXT,
    createdtime TEXT,
    UNIQUE(symbol, interval, datetime)
);
"""
INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_candles_symbol_interval_datetime
ON candles(symbol, interval, datetime);
"""
# Add createdtime to existing DBs that were created before this column existed
ALTER_CREATEDTIME_SQL = """
ALTER TABLE candles ADD COLUMN createdtime TEXT;
"""


def get_connection() -> sqlite3.Connection:
    """Open SQLite at config.DB_PATH; create DB and table/index if missing."""
    path = config.get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA_SQL + INDEX_SQL)
    # Add createdtime to existing DBs (no-op if column already exists)
    try:
        conn.execute(ALTER_CREATEDTIME_SQL.strip())
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e).lower():
            raise
    return conn


def _expected_bar_datetimes(
    start_date: str,
    end_date: str,
    interval: str,
    *,
    include_weekends: bool = False,
    holidays: set[str] | None = None,
) -> list[str]:
    """
    Generate expected bar start datetimes (IST) for market hours 09:15–15:30.
    Each bar is identified by its start time; the last bar of the day starts at 15:15
    (15m) or 15:25 (5m) and ends at 15:30, so there is no bar starting at 15:30.
    When include_weekends is False (default), Saturday and Sunday are skipped.
    Dates in holidays (set of 'YYYY-MM-DD') are skipped; if None, loaded from config.
    Returns list of ISO datetime strings with +05:30.
    """
    from . import config as _config
    if holidays is None:
        holidays = _config.load_holidays()

    minutes = 15 if interval == "15m" else 5
    start_time = time(9, 15)
    last_bar_start = time(15, 15) if interval == "15m" else time(15, 25)

    start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_date, "%Y-%m-%d").date()

    out: list[str] = []
    d = start_d
    while d <= end_d:
        if not include_weekends and d.weekday() in (5, 6):  # Saturday=5, Sunday=6
            d += timedelta(days=1)
            continue
        if d.strftime("%Y-%m-%d") in holidays:
            d += timedelta(days=1)
            continue
        bar_start = datetime.combine(d, start_time, tzinfo=IST)
        day_last = datetime.combine(d, last_bar_start, tzinfo=IST)
        while bar_start <= day_last:
            out.append(bar_start.isoformat())
            bar_start += timedelta(minutes=minutes)
        d += timedelta(days=1)
    return out


def get_expected_bar_datetimes(
    start_date: str,
    end_date: str,
    interval: str,
    *,
    include_weekends: bool = False,
    holidays: set[str] | None = None,
) -> list[str]:
    """
    Public wrapper: expected bar start datetimes (IST) for [start_date, end_date].
    Holidays from data/holidays.txt are excluded if holidays is None.
    """
    return _expected_bar_datetimes(
        start_date, end_date, interval,
        include_weekends=include_weekends,
        holidays=holidays,
    )


def _canonical_bar_datetime(dt_str: str) -> str:
    """Strip microseconds so DB values match _expected_bar_datetimes format for gap detection."""
    if "." in dt_str and "+" in dt_str:
        return dt_str.split(".")[0] + dt_str[dt_str.index("+"):]
    if "." in dt_str and "Z" in dt_str:
        return dt_str.split(".")[0] + "+00:00"
    if "." in dt_str and "-" in dt_str[20:]:  # timezone like -05:30
        idx_plus = dt_str.find("-", 20)
        return dt_str.split(".")[0] + dt_str[idx_plus:]
    return dt_str


def _range_end_include_microseconds(range_end: str) -> str:
    """
    Return range_end that is >= any bar datetime with microseconds.
    SQLite string compare: '2026-02-02T15:30:00.000000+05:30' > '2026-02-02T15:30:00+05:30',
    so we must use a cap like '2026-02-02T15:30:00.999999+05:30' in WHERE datetime <= cap.
    """
    if "." in range_end or len(range_end) < 19:
        return range_end
    tz_part = ""
    if "+" in range_end:
        tz_part = range_end[range_end.index("+"):]
    elif "Z" in range_end:
        tz_part = "+00:00"
    elif len(range_end) > 20 and range_end[19] == "-":
        tz_part = range_end[19:]
    else:
        return range_end
    return range_end[:19] + ".999999" + tz_part


def gaps(
    symbol: str,
    interval: str,
    start_date: str,
    end_date: str,
    *,
    conn: sqlite3.Connection | None = None,
    include_weekends: bool = False,
) -> list[tuple[str, str]]:
    """
    True missing ranges: contiguous (from_dt, to_dt) where no bars exist in DB.
    start_date/end_date are YYYY-MM-DD. Returns list of (from_dt, to_dt) as ISO strings.
    When include_weekends is False (default), Saturday and Sunday are excluded.

    Pipelines use this for both historical and intraday: one broker API call per gap
    (fetch from_dt to to_dt). No need to enumerate individual missing bars — saves API trips.
    """
    own = conn is None
    if conn is None:
        conn = get_connection()
    try:
        expected = _expected_bar_datetimes(start_date, end_date, interval, include_weekends=include_weekends)
        if not expected:
            return []

        # First/last expected for range bounds; cap end so bars with microseconds are included
        range_start = expected[0]
        range_end = expected[-1]
        range_end_cap = _range_end_include_microseconds(range_end)

        cur = conn.execute(
            """SELECT datetime FROM candles
               WHERE symbol = ? AND interval = ? AND datetime >= ? AND datetime <= ?
               ORDER BY datetime""",
            (symbol, interval, range_start, range_end_cap),
        )
        # Normalize so "2026-02-02T09:15:00.000000+05:30" matches expected "2026-02-02T09:15:00+05:30"
        existing = {_canonical_bar_datetime(row[0]) for row in cur.fetchall()}

        missing = [dt for dt in expected if dt not in existing]
        if not missing:
            return []

        # Group into contiguous ranges (from first missing to last missing in each run)
        ranges: list[tuple[str, str]] = []
        run_start = missing[0]
        run_end = missing[0]
        for dt in missing[1:]:
            # Parse and check if adjacent (one bar step)
            prev = datetime.fromisoformat(run_end)
            curr = datetime.fromisoformat(dt)
            step = 15 if interval == "15m" else 5
            if (curr - prev).total_seconds() == step * 60:
                run_end = dt
            else:
                ranges.append((run_start, run_end))
                run_start = dt
                run_end = dt
        ranges.append((run_start, run_end))
        return ranges
    finally:
        if own:
            conn.close()


def ranges_where_all_source_fyers(
    symbol: str,
    interval: str,
    start_date: str,
    end_date: str,
    *,
    conn: sqlite3.Connection | None = None,
    include_weekends: bool = False,
) -> list[tuple[str, str]]:
    """
    Contiguous ranges in [start_date, end_date] where every bar has source = 'fyers'.
    Returns list of (from_dt, to_dt) as ISO strings.
    When include_weekends is False (default), Saturday and Sunday are excluded.
    """
    own = conn is None
    if conn is None:
        conn = get_connection()
    try:
        expected = _expected_bar_datetimes(start_date, end_date, interval, include_weekends=include_weekends)
        if not expected:
            return []

        range_start = expected[0]
        range_end = expected[-1]
        range_end_cap = _range_end_include_microseconds(range_end)

        cur = conn.execute(
            """SELECT datetime, source FROM candles
               WHERE symbol = ? AND interval = ? AND datetime >= ? AND datetime <= ?
               ORDER BY datetime""",
            (symbol, interval, range_start, range_end_cap),
        )
        rows = cur.fetchall()

        # Normalize datetime keys so they match expected (no microseconds)
        by_dt: dict[str, str] = {_canonical_bar_datetime(r[0]): r[1] for r in rows}

        # Build contiguous ranges where every expected bar in that range is present and fyers
        ranges: list[tuple[str, str]] = []
        i = 0
        while i < len(expected):
            dt = expected[i]
            if by_dt.get(dt) != "fyers":
                i += 1
                continue
            run_start = dt
            run_end = dt
            j = i + 1
            while j < len(expected):
                next_dt = expected[j]
                if by_dt.get(next_dt) != "fyers":
                    break
                run_end = next_dt
                j += 1
            ranges.append((run_start, run_end))
            i = j
        return ranges
    finally:
        if own:
            conn.close()


def missing_bars_in_range(
    symbol: str,
    interval: str,
    range_start: str,
    range_end: str,
    *,
    conn: sqlite3.Connection | None = None,
    include_weekends: bool = False,
) -> list[str]:
    """
    Bar datetimes expected in [range_start, range_end] that are missing in DB.
    range_start/range_end are ISO datetime strings (IST).
    When include_weekends is False (default), Saturday and Sunday are excluded.
    Optional: pipelines use gaps() for broker calls (one trip per range); use this only if
    you need the exact list of missing bar timestamps (e.g. for logging or diagnostics).
    """
    own = conn is None
    if conn is None:
        conn = get_connection()
    try:
        # Parse to get date part for expected bars
        start_dt = datetime.fromisoformat(range_start)
        end_dt = datetime.fromisoformat(range_end)
        start_date = start_dt.strftime("%Y-%m-%d")
        end_date = end_dt.strftime("%Y-%m-%d")
        expected = _expected_bar_datetimes(start_date, end_date, interval, include_weekends=include_weekends)
        expected = [dt for dt in expected if range_start <= dt <= range_end]
        if not expected:
            return []

        range_end_cap = _range_end_include_microseconds(range_end)
        cur = conn.execute(
            """SELECT datetime FROM candles
               WHERE symbol = ? AND interval = ? AND datetime >= ? AND datetime <= ?""",
            (symbol, interval, range_start, range_end_cap),
        )
        existing = {_canonical_bar_datetime(row[0]) for row in cur.fetchall()}
        return [dt for dt in expected if dt not in existing]
    finally:
        if own:
            conn.close()


def has_any_bars_in_range(
    symbol: str,
    interval: str,
    range_start: str,
    range_end: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """
    True if there is at least one bar in candles for symbol/interval in [range_start, range_end].
    Used by historical pipeline to skip refetch when data already exists.
    Uses range_end cap so bars stored with microseconds (e.g. .000000) are included.
    """
    own = conn is None
    if conn is None:
        conn = get_connection()
    try:
        range_end_cap = _range_end_include_microseconds(range_end)
        cur = conn.execute(
            """SELECT 1 FROM candles
               WHERE symbol = ? AND interval = ? AND datetime >= ? AND datetime <= ?
               LIMIT 1""",
            (symbol, interval, range_start, range_end_cap),
        )
        return cur.fetchone() is not None
    finally:
        if own:
            conn.close()


def _now_ist_iso() -> str:
    """Current time in IST as ISO string for createdtime."""
    return datetime.now(IST).isoformat()


def upsert_candles(
    symbol: str,
    interval: str,
    bars: list[dict[str, Any]],
    source: str,
    *,
    conn: sqlite3.Connection | None = None,
    skip_existing: bool = False,
) -> tuple[int, int] | None:
    """
    Insert or replace bars. bars = list of {datetime, open, high, low, close, volume}.
    source = 'angel' | 'breeze' | 'fyers'.

    When skip_existing=False (default): ON CONFLICT DO UPDATE (replace OHLC; createdtime stays first insert).
    When skip_existing=True: ON CONFLICT DO NOTHING — do not overwrite existing rows. First write wins;
    createdtime then shows when we first received that bar (use DB query to confirm when Fyers/data arrived).
    Returns (inserted_count, skipped_count) when skip_existing=True, else None.
    """
    own = conn is None
    if conn is None:
        conn = get_connection()
    inserted, skipped = 0, 0
    try:
        now_ist = _now_ist_iso()
        for b in bars:
            row = (
                symbol,
                interval,
                b["datetime"],
                float(b["open"]),
                float(b["high"]),
                float(b["low"]),
                float(b["close"]),
                float(b.get("volume", 0)),
                source,
                now_ist,
            )
            if skip_existing:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO candles
                       (symbol, interval, datetime, open, high, low, close, volume, source, createdtime)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    row,
                )
                if cur.rowcount > 0:
                    inserted += 1
                else:
                    skipped += 1
            else:
                conn.execute(
                    """INSERT INTO candles
                       (symbol, interval, datetime, open, high, low, close, volume, source, createdtime)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(symbol, interval, datetime) DO UPDATE SET
                         open = excluded.open,
                         high = excluded.high,
                         low = excluded.low,
                         close = excluded.close,
                         volume = excluded.volume,
                         source = excluded.source""",
                    row,
                )
        if own:
            conn.commit()
        return (inserted, skipped) if skip_existing else None
    finally:
        if own:
            conn.close()


def load_candles_from_db(
    tickers: list[str],
    start_date: str,
    end_date: str,
    interval: str = "15m",
    conn: sqlite3.Connection | None = None,
    range_end_override: str | None = None,
) -> dict[str, dict]:
    """
    Load candles for backtest/algos. Same contract as step1_fetch_historical_and_current_price.
    Returns: { ticker: { "df": DataFrame, "current_price": float, "rows": int, "from": str, "to": str } }.
    DataFrame has columns: datetime, open, high, low, close, volume (lowercase).
    Uses last bar of day: 15:15 (15m) or 15:25 (5m), matching pipeline.
    range_end_override: if set (e.g. for live algo), load only up to this ISO datetime (IST).
    """
    range_start = f"{start_date}T09:15:00+05:30"
    last_bar = "15:15:00" if interval == "15m" else "15:25:00"
    range_end = range_end_override if range_end_override else f"{end_date}T{last_bar}+05:30"
    range_end_cap = _range_end_include_microseconds(range_end)

    own = conn is None
    if conn is None:
        conn = get_connection()
    try:
        results: dict[str, dict] = {}
        for ticker in tickers:
            cur = conn.execute(
                """SELECT datetime, open, high, low, close, volume FROM candles
                   WHERE symbol = ? AND interval = ? AND datetime >= ? AND datetime <= ?
                   ORDER BY datetime""",
                (ticker, interval, range_start, range_end_cap),
            )
            rows = cur.fetchall()
            if not rows:
                results[ticker] = {
                    "df": pd.DataFrame(),
                    "current_price": None,
                    "rows": 0,
                    "from": None,
                    "to": None,
                }
                continue
            df = pd.DataFrame(
                rows,
                columns=["datetime", "open", "high", "low", "close", "volume"],
            )
            df["datetime"] = pd.to_datetime(df["datetime"])
            last_close = float(df["close"].iloc[-1])
            results[ticker] = {
                "df": df,
                "current_price": last_close,
                "rows": len(df),
                "from": df["datetime"].min().strftime("%Y-%m-%d %H:%M"),
                "to": df["datetime"].max().strftime("%Y-%m-%d %H:%M"),
            }
        return results
    finally:
        if own:
            conn.close()


if __name__ == "__main__":
    # Step 2 validation: run from project root: python -m data.pipeline.db
    print("Step 2 - DB layer validation")
    conn = get_connection()
    print("  DB created/opened:", config.get_db_path())
    cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [r[0] for r in cur.fetchall()]
    print("  Tables:", tables)

    # Expected bars for one day
    expected_one_day = _expected_bar_datetimes("2026-02-14", "2026-02-14", "15m")
    print("  Expected bars 2026-02-14 15m:", len(expected_one_day), "first:", expected_one_day[0] if expected_one_day else None)

    # Gaps on empty DB = one big range
    g = gaps("SBIN", "15m", "2026-02-01", "2026-02-03", conn=conn)
    print("  gaps(SBIN, 15m, 2026-02-01..02-03) [empty DB]:", len(g), "range(s), first:", g[0] if g else None)

    # Upsert a few bars then gaps should shrink
    bars = [
        {"datetime": expected_one_day[0], "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1000},
        {"datetime": expected_one_day[1], "open": 100.5, "high": 102.0, "low": 100.0, "close": 101.0, "volume": 1200},
    ]
    upsert_candles("SBIN", "15m", bars, "angel", conn=conn)
    conn.commit()

    g2 = gaps("SBIN", "15m", "2026-02-14", "2026-02-14", conn=conn)
    print("  gaps(SBIN, 15m, 2026-02-14) after 2 bars:", len(g2), "range(s)")

    loaded = load_candles_from_db(["SBIN"], "2026-02-14", "2026-02-14", "15m")
    r = loaded["SBIN"]
    print("  load_candles_from_db(SBIN): rows=", r["rows"], "current_price=", r["current_price"], "from=", r["from"], "to=", r["to"])

    conn.close()
    print("  Done.")
