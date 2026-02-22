"""
List missing candles for a symbol (and optional date range). Use after validation
shows gaps so you can see the exact bar timestamps that are missing.

  python -m data.pipeline.list_missing_candles 360ONE 2026-01-01 2026-01-31
  python -m data.pipeline.list_missing_candles 360ONE 2026-01-01 2026-01-31 --interval 15m

Output: one line per missing candle (datetime IST).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

if __name__ == "__main__":
    _root = Path(__file__).resolve().parent.parent.parent
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from data.pipeline import config
from data.pipeline import db


def run(symbol: str, start_date: str, end_date: str, interval: str = "15m") -> list[str]:
    """
    Return list of missing bar datetimes (IST) for symbol in [start_date, end_date].
    """
    conn = db.get_connection()
    try:
        gaps_list = db.gaps(
            symbol, interval, start_date, end_date, conn=conn, include_weekends=False
        )
        missing: list[str] = []
        for from_dt, to_dt in gaps_list:
            bars = db.missing_bars_in_range(
                symbol, interval, from_dt, to_dt, conn=conn, include_weekends=False
            )
            missing.extend(bars)
        return sorted(missing)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="List missing candle datetimes for a symbol (run after validation shows gaps)."
    )
    parser.add_argument("symbol", help="Symbol e.g. 360ONE")
    parser.add_argument("start", help="Start date YYYY-MM-DD")
    parser.add_argument("end", help="End date YYYY-MM-DD")
    parser.add_argument("--interval", default="15m", choices=["5m", "15m"])
    args = parser.parse_args()

    missing = run(
        symbol=args.symbol.strip(),
        start_date=args.start.strip(),
        end_date=args.end.strip(),
        interval=args.interval,
    )

    if not missing:
        print(f"No missing candles for {args.symbol} ({args.start} to {args.end}, {args.interval}).")
        return

    print(f"Missing candles for {args.symbol} ({args.start} to {args.end}, {args.interval}): {len(missing)} bars")
    print("-" * 50)
    for dt in missing:
        show = dt[:16].replace("T", " ") if len(dt) >= 16 else dt
        print(show)


if __name__ == "__main__":
    main()
