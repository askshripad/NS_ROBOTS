"""
Pipeline — Nifty daily: download Nifty (or configurable index) daily candles via Angel or Breeze.
Stores in same DB (data/ohlcv15.db) with interval="1d".

Run from project root:
  python -m data.pipeline.nifty_daily --broker angel
  python -m data.pipeline.nifty_daily --broker breeze --start 2025-01-01 --end 2025-12-31
  python -m data.pipeline.nifty_daily --broker angel --days 365

Env:
  NIFTY_DAILY_SYMBOL  Symbol to fetch (default NIFTY 50 for NSE index).
  Angel/Breeze credentials as per existing pipeline (.env).
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

if __name__ == "__main__":
    _root = Path(__file__).resolve().parent.parent.parent
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from zoneinfo import ZoneInfo

from data.pipeline import db
from data.pipeline.brokers.angel import fetch_angel
from data.pipeline.brokers.breeze import fetch_breeze

IST_TZ = ZoneInfo("Asia/Kolkata")
INTERVAL_1D = "1d"


def _default_symbol() -> str:
    return os.environ.get("NIFTY_DAILY_SYMBOL", "NIFTY 50").strip() or "NIFTY 50"


def run(
    broker: str,
    symbol: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    days: int | None = None,
) -> tuple[int, str]:
    """
    Fetch daily candles for symbol and upsert to DB (interval=1d).
    Returns (bars_written, source) or (0, "") on failure.
    """
    symbol = (symbol or _default_symbol()).strip()
    if not symbol:
        return 0, ""

    today = datetime.now(IST_TZ).date()
    if days is not None:
        end_d = today
        start_d = end_d - timedelta(days=days)
    elif start_date and end_date:
        start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_d = datetime.strptime(end_date, "%Y-%m-%d").date()
    else:
        # default: last 365 days
        end_d = today
        start_d = end_d - timedelta(days=365)

    from_datetime = datetime.combine(start_d, datetime.min.time(), tzinfo=IST_TZ).isoformat()
    to_datetime = datetime.combine(end_d, datetime.max.time().replace(microsecond=0), tzinfo=IST_TZ).isoformat()

    broker_lower = broker.strip().lower()
    if broker_lower == "angel":
        bars = fetch_angel(symbol, INTERVAL_1D, from_datetime, to_datetime)
        source = "angel"
    elif broker_lower == "breeze":
        bars = fetch_breeze(symbol, INTERVAL_1D, from_datetime, to_datetime)
        source = "breeze"
    else:
        print(f"Unsupported broker: {broker}. Use angel or breeze.")
        return 0, ""

    if not bars:
        print(f"No data from {broker} for {symbol} ({start_d} to {end_d}).")
        return 0, ""

    conn = db.get_connection()
    try:
        db.upsert_candles(symbol, INTERVAL_1D, bars, source, conn=conn)
        conn.commit()
    finally:
        conn.close()

    return len(bars), source


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download Nifty (or NIFTY_DAILY_SYMBOL) daily candles via Angel or Breeze into ohlcv15.db (interval=1d)."
    )
    parser.add_argument(
        "--broker",
        required=True,
        choices=["angel", "breeze"],
        help="Broker to use (angel or breeze)",
    )
    parser.add_argument(
        "--symbol",
        default=None,
        help="Symbol (default: NIFTY 50 or env NIFTY_DAILY_SYMBOL)",
    )
    parser.add_argument("--start", default=None, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="End date YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=None, help="Fetch last N days (overrides --start/--end if set)")
    args = parser.parse_args()

    if args.days is not None and (args.start or args.end):
        print("Using --days; --start/--end ignored.")
    if args.days is None and not (args.start and args.end):
        args.days = 365
        print(f"Defaulting to last {args.days} days (use --start/--end or --days to override).")

    count, source = run(
        broker=args.broker,
        symbol=args.symbol,
        start_date=args.start,
        end_date=args.end,
        days=args.days,
    )
    if count:
        print(f"Done: {count} daily bars written for {_default_symbol() if not args.symbol else args.symbol} (source={source}, interval=1d).")
    else:
        sys.exit(1)


if __name__ == "__main__":
    main()
