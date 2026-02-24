"""
Nix2B Higher High (H–HH) backtest runner.
Loads symbols from stock_list.txt, OHLCV from data/ohlcv15.db, runs pattern detection, prints/writes results.

Run from project root:
  python Backtest/nix2b_HH/run_backtest.py
  python Backtest/nix2b_HH/run_backtest.py --start 2025-06-01 --end 2025-12-31 --out Backtest/nix2b_HH/signals.csv
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_ROOT = _SCRIPT_DIR.parent  # Backtest/
PROJECT_ROOT = _ROOT.parent  # repo root
REPORT_DIR = _SCRIPT_DIR / "report"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import config as cfg
from strategy import find_h_hh_signals, HHHSignal


def load_stock_list(path: Path) -> list[str]:
    """Symbols from file (one per line, skip empty and #)."""
    if not path.is_file():
        raise FileNotFoundError(f"Stock list not found: {path}")
    with open(path, encoding="utf-8") as f:
        return [
            line.strip()
            for line in f
            if line.strip() and not line.strip().startswith("#")
        ]


def load_data_from_db(
    tickers: list[str],
    start_date: str,
    end_date: str,
    interval: str,
) -> dict[str, dict]:
    """Load candles from data/ohlcv15.db. Returns { symbol: { df, ... } }."""
    from data.pipeline.db import load_candles_from_db
    return load_candles_from_db(
        tickers,
        start_date,
        end_date,
        interval=interval,
    )


def run(
    start_date: str,
    end_date: str,
    interval: str | None = None,
    symbols: list[str] | None = None,
) -> list[HHHSignal]:
    """Load data, run H–HH detection for each symbol, return all signals."""
    interval = interval or cfg.INTERVAL
    if symbols is None:
        symbols = load_stock_list(cfg.STOCK_LIST_FILE)
    if not symbols:
        return []

    data = load_data_from_db(symbols, start_date, end_date, interval)
    all_signals: list[HHHSignal] = []
    for symbol in symbols:
        rec = data.get(symbol)
        if not rec or rec.get("df") is None:
            continue
        df = rec["df"]
        if df.empty:
            continue
        signals = find_h_hh_signals(symbol, df)
        all_signals.extend(signals)
    return all_signals


def main() -> None:
    parser = argparse.ArgumentParser(description="Nix2B Higher High (H–HH) backtest")
    parser.add_argument("--start", default=cfg.START_DATE, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", default=cfg.END_DATE, help="End date YYYY-MM-DD")
    parser.add_argument("--interval", default=cfg.INTERVAL, help="Candle interval (default 15m)")
    parser.add_argument("--symbols", type=str, help="Comma-separated symbols; default: stock_list.txt")
    parser.add_argument("--out", type=str, help="Optional CSV path to write signals")
    args = parser.parse_args()

    symbols = None
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]

    print(f"Nix2B H–HH backtest: {args.start} to {args.end} ({args.interval})", flush=True)
    signals = run(start_date=args.start, end_date=args.end, interval=args.interval, symbols=symbols)
    print(f"Signals found: {len(signals)}", flush=True)

    # Build table lines (for console and report file)
    header = "Symbol | H datetime          | HH datetime         | H_high   | HH_high  | HH_close | bars_between | swing_down | swing_up"
    sep = "-" * 118
    table_lines = [header, sep]
    for s in signals:
        h_dt = str(s.h_datetime)[:19] if s.h_datetime is not None else "-"
        hh_dt = str(s.hh_datetime)[:19] if s.hh_datetime is not None else "-"
        sd = getattr(s, "swing_down_bars", "")
        su = getattr(s, "swing_up_bars", "")
        table_lines.append(f"{s.symbol:6} | {h_dt:19} | {hh_dt:19} | {s.h_high:8.2f} | {s.hh_high:8.2f} | {s.hh_close:8.2f} | {s.bars_between:12} | {sd:10} | {su}")

    if not signals:
        report_lines = [
            f"Nix2B H–HH backtest: {args.start} to {args.end} ({args.interval})",
            f"Signals found: 0",
        ]
    else:
        report_lines = [
            f"Nix2B H–HH backtest: {args.start} to {args.end} ({args.interval})",
            f"Signals found: {len(signals)}",
            "",
            header,
            sep,
        ] + table_lines[2:]

    # Write report file under report/
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report_name = f"report_{args.start}_to_{args.end}.txt"
    report_path = REPORT_DIR / report_name
    report_path.write_text("\n".join(report_lines), encoding="utf-8")
    print(f"Report: {report_path}", flush=True)

    if not signals:
        return

    # Print table to console
    print()
    for line in table_lines:
        print(line)

    if args.out:
        import csv
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["symbol", "h_datetime", "hh_datetime", "h_high", "h_close", "hh_high", "hh_close", "bars_between", "swing_down_bars", "swing_up_bars"])
            for s in signals:
                sd = getattr(s, "swing_down_bars", "")
                su = getattr(s, "swing_up_bars", "")
                w.writerow([s.symbol, s.h_datetime, s.hh_datetime, s.h_high, s.h_close, s.hh_high, s.hh_close, s.bars_between, sd, su])
        print(f"\nWrote {out_path}")


if __name__ == "__main__":
    main()
