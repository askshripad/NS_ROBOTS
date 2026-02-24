"""
Print when each candle was first written to the DB (createdtime).
Use this to confirm when Fyers/broker data actually arrived (e.g. if 09:30 bar has createdtime 13:00, data arrived late).

Run from project root:
  python -m data.pipeline.check_when_candles_arrived TECHM 2026-02-23
  python -m data.pipeline.check_when_candles_arrived TECHM 2026-02-23 --interval 15m
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from data.pipeline import db


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Show datetime and createdtime for candles (when each bar was first received/written)"
    )
    parser.add_argument("symbol", help="Symbol (e.g. TECHM)")
    parser.add_argument("date", help="Date YYYY-MM-DD")
    parser.add_argument("--interval", default="15m", choices=["5m", "15m"], help="Candle interval")
    args = parser.parse_args()

    range_start = f"{args.date}T09:15:00+05:30"
    range_end = f"{args.date}T15:15:00+05:30" if args.interval == "15m" else f"{args.date}T15:25:00+05:30"

    conn = db.get_connection()
    try:
        cur = conn.execute(
            """SELECT datetime, createdtime, open, high, low, close
               FROM candles
               WHERE symbol = ? AND interval = ? AND datetime >= ? AND datetime <= ?
               ORDER BY datetime""",
            (args.symbol, args.interval, range_start, range_end),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    if not rows:
        print(f"No candles for {args.symbol} {args.interval} on {args.date}.")
        return

    print(f"{args.symbol} {args.interval} {args.date} — when each bar was first written (createdtime):")
    print("-" * 80)
    print(f"{'datetime':<22} {'createdtime':<28}  open     high      low    close")
    print("-" * 80)
    for (dt, created, o, h, l, c) in rows:
        created_str = (created or "-")[:26]
        print(f"{dt:<22} {created_str:<28}  {o:.2f}  {h:.2f}  {l:.2f}  {c:.2f}")
    print("-" * 80)
    print("If a bar's createdtime is long after its datetime, data arrived late (e.g. Fyers delay).")


if __name__ == "__main__":
    main()
