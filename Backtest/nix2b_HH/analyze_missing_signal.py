"""
Analyze why no H–HH signal was created for an expected H date and HH date.

Run from project root:
  python Backtest/nix2b_HH/analyze_missing_signal.py --symbol AMBER --h-date 2026-02-17 --hh-date 2026-02-18
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_ROOT = _SCRIPT_DIR.parent
PROJECT_ROOT = _ROOT.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import config as cfg
from strategy import analyze_why_no_signal


def load_data(symbol: str, start_date: str, end_date: str):
    from run_backtest import load_data_from_db
    data = load_data_from_db([symbol], start_date, end_date, cfg.INTERVAL)
    rec = data.get(symbol)
    if not rec or rec.get("df") is None or rec["df"].empty:
        return None
    return rec["df"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze why H–HH signal missing for given H/HH dates")
    parser.add_argument("--symbol", required=True, help="Symbol (e.g. AMBER)")
    parser.add_argument("--h-date", required=True, help="Expected H candle date YYYY-MM-DD")
    parser.add_argument("--hh-date", required=True, help="Expected HH candle date YYYY-MM-DD")
    parser.add_argument("--start", type=str, help="Data load start YYYY-MM-DD (default: 2 weeks before h-date)")
    parser.add_argument("--end", type=str, help="Data load end YYYY-MM-DD (default: 1 week after hh-date)")
    args = parser.parse_args()

    start = args.start
    end = args.end
    if not start or not end:
        import pandas as pd
        h = pd.to_datetime(args.h_date)
        hh = pd.to_datetime(args.hh_date)
        if not start:
            start = (h - pd.Timedelta(days=14)).strftime("%Y-%m-%d")
        if not end:
            end = (hh + pd.Timedelta(days=7)).strftime("%Y-%m-%d")

    print(f"Loading {args.symbol} from {start} to {end}...", flush=True)
    df = load_data(args.symbol, start, end)
    if df is None:
        print("No data.")
        return

    print(f"Bars loaded: {len(df)}", flush=True)
    lines = analyze_why_no_signal(args.symbol, df, args.h_date, args.hh_date)
    for line in lines:
        print(line)


if __name__ == "__main__":
    main()
