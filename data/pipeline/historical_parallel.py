"""
Parallel historical pipeline: fetch by month, split symbols between Angel and Fyers.

Step-by-step logic:
  1. Load symbols from stock_list.txt; split: first 1/3 → Angel, remaining 2/3 → Fyers.
  2. Generate month ranges for [start_date, end_date] (e.g. 2026-01-01..2026-01-31, 2026-02-01..2026-02-28).
  3. For each month in parallel:
     - Angel worker: for each Angel symbol, fetch month in chunks of 500 bars (Angel API limit), merge, push to write queue.
     - Fyers worker: for each Fyers symbol, fetch full month in 1 request (100-day limit covers it), push to write queue.
  4. Single writer thread: consume queue, upsert (symbol, bars, source) to DB one at a time.
     Only symbols for which we got data are queued; if a stock fails or returns no data,
     it is never written. Commit after each symbol so partial success is persisted
     (e.g. crash after 50 symbols still leaves those 50 in the DB).
  5. Fallback: symbols that got no data from their assigned broker are retried via Fyers
     (so Angel failures get a second chance from Fyers).
  6. After all months, optionally run gap check and report.

Angel AB1004 "Something Went Wrong": test_angel_token.py only checks login/session. The
getCandleData historical endpoint can still fail with AB1004 due to rate limit, temporary
server issue, or large date range. Fallback to Fyers below avoids leaving those symbols empty.

Broker limits:
  - Angel: 500 bars per request (chunk months into 500-bar ranges).
  - Fyers: 100 days per request (one request per month).

Run from project root:
  python -m data.pipeline.historical_parallel --start 2026-01-01 --end 2026-01-31
  python -m data.pipeline.historical_parallel --start 2026-01-01 --end 2026-02-28 --dry-run   # print plan only

How to test (step by step):
  1. Dry run: python -m data.pipeline.historical_parallel --start 2026-01-01 --end 2026-01-31 --dry-run
     → Prints symbol split (1/3 Angel, 2/3 Fyers), month ranges, broker limits; no API/DB.
  2. Small run (few symbols): python -m data.pipeline.historical_parallel --start 2026-01-01 --end 2026-01-31 --symbols 360ONE,ABB,RELIANCE
     → Fetches 3 symbols only; 360ONE→Angel, ABB→Angel, RELIANCE→Fyers (first 1/3 Angel, rest Fyers).
  3. One month full list: python -m data.pipeline.historical_parallel --start 2026-01-01 --end 2026-01-31
     → Full stock_list; Angel and Fyers run in parallel; check data/logs/pipeline_historical_parallel_*.log.
  4. Validate (no fetch): same --start/--end/--symbols as your run:
       python -m data.pipeline.historical_parallel --start 2026-01-01 --end 2026-01-31 --symbols 360ONE,ABB,RELIANCE --validate-only
     → Prints per-symbol gap count and "OK" or "N gap(s)"; "No gaps" means data is complete.
  5. Optional: run original historical with same args to double-check or fill any remaining gaps.
"""

from __future__ import annotations

import argparse
import queue
import sys
import threading
from calendar import monthrange
from datetime import datetime
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    _root = Path(__file__).resolve().parent.parent.parent
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from data.pipeline import config
from data.pipeline import db
from data.pipeline import run_log
from data.pipeline.brokers.angel import fetch_angel
from data.pipeline.brokers.fyers import fetch_fyers

# Broker limits
ANGEL_MAX_BARS = 500
FYERS_MAX_DAYS = 100

# Sentinel for end-of-worker
_DONE = (None, None, None)


def get_month_ranges(start_date: str, end_date: str) -> list[tuple[str, str]]:
    """
    Step 2: Yield (month_start, month_end) as YYYY-MM-DD for each calendar month
    in [start_date, end_date]. Partial months are capped to start_date/end_date.
    """
    start = datetime.strptime(start_date, "%Y-%m-%d")
    end = datetime.strptime(end_date, "%Y-%m-%d")
    out: list[tuple[str, str]] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        month_start = f"{y}-{m:02d}-01"
        _, last_day = monthrange(y, m)
        month_end = f"{y}-{m:02d}-{last_day}"
        # Clamp to global range
        if month_start < start_date:
            month_start = start_date
        if month_end > end_date:
            month_end = end_date
        out.append((month_start, month_end))
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
    return out


def split_symbols(symbols: list[str]) -> tuple[list[str], list[str]]:
    """
    Step 1: First 1/3 of symbols → Angel, remaining 2/3 → Fyers.
    """
    n = len(symbols)
    third = max(1, n // 3)
    angel_symbols = symbols[:third]
    fyers_symbols = symbols[third:]
    return angel_symbols, fyers_symbols


def angel_worker(
    symbols: list[str],
    month_ranges: list[tuple[str, str]],
    interval: str,
    result_queue: queue.Queue,
) -> None:
    """
    For each symbol in symbols, for each month: fetch in 500-bar chunks, merge, push (symbol, bars, 'angel').
    Pushes _DONE at end.
    """
    try:
        for symbol in symbols:
            all_bars: list[dict[str, Any]] = []
            for month_start, month_end in month_ranges:
                expected = db.get_expected_bar_datetimes(
                    month_start, month_end, interval, include_weekends=False
                )
                if not expected:
                    continue
                # Chunk by ANGEL_MAX_BARS
                for i in range(0, len(expected), ANGEL_MAX_BARS):
                    chunk = expected[i : i + ANGEL_MAX_BARS]
                    from_dt, to_dt = chunk[0], chunk[-1]
                    bars = fetch_angel(symbol, interval, from_dt, to_dt)
                    if bars:
                        all_bars.extend(bars)
            if all_bars:
                result_queue.put((symbol, all_bars, "angel"))
    finally:
        result_queue.put(_DONE)


def fyers_worker(
    symbols: list[str],
    month_ranges: list[tuple[str, str]],
    interval: str,
    result_queue: queue.Queue,
) -> None:
    """
    For each symbol in symbols, for each month: one request (month range), push (symbol, bars, 'fyers').
    Pushes _DONE at end.
    """
    try:
        for symbol in symbols:
            all_bars: list[dict[str, Any]] = []
            for month_start, month_end in month_ranges:
                expected = db.get_expected_bar_datetimes(
                    month_start, month_end, interval, include_weekends=False
                )
                if not expected:
                    continue
                from_dt, to_dt = expected[0], expected[-1]
                bars = fetch_fyers(symbol, interval, from_dt, to_dt)
                if bars:
                    all_bars.extend(bars)
            if all_bars:
                result_queue.put((symbol, all_bars, "fyers"))
    finally:
        result_queue.put(_DONE)


def fallback_worker(
    symbols: list[str],
    month_ranges: list[tuple[str, str]],
    interval: str,
    result_queue: queue.Queue,
    fallback_broker: str = "fyers",
) -> None:
    """
    Retry failed symbols via another broker (default Fyers). Same logic as fyers_worker:
    one request per month per symbol. Pushes (symbol, bars, 'fyers_fallback') and _DONE at end.
    """
    if fallback_broker != "fyers":
        result_queue.put(_DONE)
        return
    try:
        for symbol in symbols:
            all_bars = []
            for month_start, month_end in month_ranges:
                expected = db.get_expected_bar_datetimes(
                    month_start, month_end, interval, include_weekends=False
                )
                if not expected:
                    continue
                from_dt, to_dt = expected[0], expected[-1]
                bars = fetch_fyers(symbol, interval, from_dt, to_dt)
                if bars:
                    all_bars.extend(bars)
            if all_bars:
                result_queue.put((symbol, all_bars, "fyers_fallback"))
    finally:
        result_queue.put(_DONE)


def writer_thread(
    result_queue: queue.Queue,
    conn: Any,
    logger: run_log.RunLogger,
    done_count_target: int,
    interval: str,
) -> tuple[int, int]:
    """
    Consume queue: (symbol, bars, source). Upsert to DB, log_ok. On _DONE increment done count.

    Only symbols that workers successfully fetched are in the queue; failed or no-data
    symbols are never queued, so we only write data we got. Commit after each symbol
    so that if the run crashes, every symbol already written is persisted.
    Returns (ok_count, fail_count, written_symbols).
    """
    ok_count = 0
    fail_count = 0
    done_count = 0
    written_symbols: set[str] = set()
    while done_count < done_count_target:
        item = result_queue.get()
        if item == _DONE:
            done_count += 1
            continue
        symbol, bars, source = item
        try:
            db.upsert_candles(symbol, interval, bars, source, conn=conn)
            conn.commit()
            from_dt = bars[0]["datetime"][:10]
            to_dt = bars[-1]["datetime"][:10]
            logger.log_ok(
                symbol, source, bar_count=len(bars), range_start=from_dt, range_end=to_dt
            )
            ok_count += 1
            written_symbols.add(symbol)
        except Exception as e:
            conn.rollback()
            logger.log_fail(symbol, str(e), range_start=None, range_end=None)
            fail_count += 1
    return ok_count, fail_count, written_symbols


def run(
    start_date: str,
    end_date: str,
    interval: str = "15m",
    symbols: list[str] | None = None,
    dry_run: bool = False,
) -> tuple[Path, int, int, list]:
    """
    Run parallel historical pipeline.
    Returns (log_path, ok_count, fail_count, failures list).
    """
    if symbols is None:
        symbols = config.load_symbols()
    if not symbols:
        print("No symbols. Check stock_list.txt or --symbols.")
        return Path(), 0, 0, []

    angel_symbols, fyers_symbols = split_symbols(symbols)
    month_ranges = get_month_ranges(start_date, end_date)

    broker_order = config.get_broker_order()
    params = {
        "start_date": start_date,
        "end_date": end_date,
        "interval": interval,
        "symbol_count": len(symbols),
        "angel_symbols": len(angel_symbols),
        "fyers_symbols": len(fyers_symbols),
        "months": len(month_ranges),
        "mode": "parallel (first 1/3 Angel, rest Fyers)",
    }
    logger = run_log.start_run("historical_parallel", params, broker_order)
    logger.set_total_symbols(len(symbols))

    # Step-by-step output for testing
    print("Step 1: Symbol split")
    print(f"  Total symbols: {len(symbols)}")
    print(f"  Angel (first 1/3): {len(angel_symbols)}  e.g. {angel_symbols[:3]} ...")
    print(f"  Fyers (remaining 2/3): {len(fyers_symbols)}  e.g. {fyers_symbols[:3]} ...")
    print("Step 2: Month ranges")
    for i, (a, b) in enumerate(month_ranges, 1):
        print(f"  Month {i}: {a} to {b}")
    print("Step 3: Broker limits")
    print(f"  Angel: max {ANGEL_MAX_BARS} bars per request (chunk months)")
    print(f"  Fyers: max {FYERS_MAX_DAYS} days per request (1 request per month)")
    print(f"  Log file: {logger.log_path}")

    if dry_run:
        print("Dry run: no fetches, no DB writes.")
        logger._file.write("  (dry run)\n")
        logger._file.flush()
        log_path, _, failures = logger.finish()
        return log_path, 0, 0, failures

    result_queue: queue.Queue = queue.Queue()
    conn = db.get_connection()
    try:
        # Start workers (2 threads: Angel, Fyers)
        t_angel = threading.Thread(
            target=angel_worker,
            args=(angel_symbols, month_ranges, interval, result_queue),
        )
        t_fyers = threading.Thread(
            target=fyers_worker,
            args=(fyers_symbols, month_ranges, interval, result_queue),
        )
        t_angel.start()
        t_fyers.start()

        # Writer: consume queue until both workers sent _DONE
        ok_count, fail_count, written_symbols = writer_thread(
            result_queue, conn, logger, done_count_target=2, interval=interval
        )

        t_angel.join()
        t_fyers.join()

        # Fallback: symbols that got no data from assigned broker → retry via Fyers
        all_assigned = set(angel_symbols) | set(fyers_symbols)
        failed_symbols = sorted(all_assigned - written_symbols)
        if failed_symbols:
            print(f"Step 4a: Fallback for {len(failed_symbols)} symbols via Fyers (e.g. Angel errors)")
            t_fallback = threading.Thread(
                target=fallback_worker,
                args=(failed_symbols, month_ranges, interval, result_queue),
                kwargs={"fallback_broker": "fyers"},
            )
            t_fallback.start()
            ok2, fail2, written2 = writer_thread(
                result_queue, conn, logger, done_count_target=1, interval=interval
            )
            t_fallback.join()
            ok_count += ok2
            fail_count += fail2
            written_symbols |= written2
            still_missing = len(failed_symbols) - len(written2)
            if still_missing:
                print(f"  Fallback recovered {len(written2)}; {still_missing} still have no data.")

        conn.commit()
    finally:
        conn.close()

    log_path, _failure_count, failures = logger.finish()
    print(f"Step 5: Done. Upserted: {ok_count}, Write errors: {fail_count}. Log: {log_path}")
    return log_path, ok_count, fail_count, failures


def validate_only(
    start_date: str,
    end_date: str,
    interval: str = "15m",
    symbols: list[str] | None = None,
) -> bool:
    """
    Check DB for gaps in the given date range. No fetch, no API.
    Writes full report to data/logs/pipeline_validate_YYYY-MM-DD_HHMMSS.log so that
    with 500+ symbols you can view failures in the log file. Returns True if no gaps.
    """
    if symbols is None:
        symbols = config.load_symbols()
    if not symbols:
        print("No symbols. Use --symbols or stock_list.txt")
        return True

    expected_bars = len(
        db.get_expected_bar_datetimes(start_date, end_date, interval, include_weekends=False)
    )
    log_dir = config.get_logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    log_path = log_dir / f"pipeline_validate_{ts}.log"

    conn = db.get_connection()
    try:
        lines: list[str] = []
        failed_symbols: list[tuple[str, int]] = []

        lines.append(f"Validation: {start_date} to {end_date} ({interval})")
        lines.append(f"  Symbol count: {len(symbols)}")
        lines.append(f"  Expected bars per symbol in range: {expected_bars}")
        lines.append(f"  {'Symbol':<24} {'Gaps':<8} {'Status'}")
        lines.append("  " + "-" * 50)

        all_ok = True
        for symbol in symbols:
            gaps_list = db.gaps(
                symbol, interval, start_date, end_date, conn=conn, include_weekends=False
            )
            n_gaps = len(gaps_list)
            if n_gaps == 0:
                status = "OK"
            else:
                status = f"{n_gaps} gap(s)"
                all_ok = False
                failed_symbols.append((symbol, n_gaps))
            lines.append(f"  {symbol:<24} {n_gaps:<8} {status}")

        lines.append("  " + "-" * 50)
        if all_ok:
            lines.append("  Result: No gaps. Data is complete for all symbols.")
        else:
            lines.append(f"  Result: {len(failed_symbols)} symbol(s) have gaps.")
            lines.append("")
            lines.append("  Symbols with gaps:")
            for sym, n in failed_symbols:
                lines.append(f"    - {sym}: {n} gap(s)")
            lines.append("")
            lines.append("  Re-run fetch or use original historical pipeline to fill gaps.")

        report = "\n".join(lines)
        log_path.write_text(report, encoding="utf-8")

        print(f"Validation: {start_date} to {end_date} ({interval})")
        print(f"  Symbols: {len(symbols)}, Expected bars each: {expected_bars}")
        if all_ok:
            print("  Result: No gaps. Data is complete for all symbols.")
        else:
            print(f"  Result: {len(failed_symbols)} symbol(s) have gaps. See log for full list.")
        print(f"  Full report: {log_path}")
        return all_ok
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Parallel historical: fetch by month, first 1/3 symbols Angel, rest Fyers."
    )
    parser.add_argument("--start", required=True, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="End date YYYY-MM-DD")
    parser.add_argument("--interval", default="15m", choices=["5m", "15m"])
    parser.add_argument("--symbols", type=str, help="Comma-separated; default: stock_list.txt")
    parser.add_argument("--dry-run", action="store_true", help="Print plan only, no fetch/DB")
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Only check DB for gaps (no fetch). Use same --start/--end/--symbols as your run.",
    )
    args = parser.parse_args()

    symbols = None
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]

    if args.validate_only:
        validate_only(
            start_date=args.start,
            end_date=args.end,
            interval=args.interval,
            symbols=symbols,
        )
        return

    run(
        start_date=args.start,
        end_date=args.end,
        interval=args.interval,
        symbols=symbols,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
