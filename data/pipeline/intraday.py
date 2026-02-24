"""
Pipeline 2 — Intraday: fill missing bars for 09:15–15:30 IST on a given date.
Uses configurable broker list (default: PIPELINE_BROKERS env or BROKER1,BROKER2,BROKER3).
Respects data/holidays.txt and last bar of day (15:15 for 15m, 15:25 for 5m).

With --parallel: same as historical_parallel — first 1/3 symbols → Angel, rest → Fyers,
fetch in parallel, write via queue (fastest). Fallback to Fyers for Angel failures.

Run from project root:
  python -m data.pipeline.intraday --date 2026-02-16
  python -m data.pipeline.intraday --date 2026-02-16 --parallel
  python -m data.pipeline.intraday --every 15 --parallel

With --skip-existing (or env SKIP_EXISTING_CANDLES=1): do not overwrite existing bars; first write wins.
To use only Fyers (no Angel) so Angel is free for another project: set PIPELINE_BROKERS=fyers in .env, or run with --brokers fyers.
Then createdtime in DB = when each bar was first received. To confirm when data arrived:
  python -m data.pipeline.check_when_candles_arrived TECHM 2026-02-23 --interval 15m

With --every 15: runs align to 15m boundaries + 1s (e.g. 10:15:01, 10:30:01).
"""

from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# Ensure project root is on path when run as python -m data.pipeline.intraday
if __name__ == "__main__":
    _root = Path(__file__).resolve().parent.parent.parent
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from data.pipeline import config
from data.pipeline import db
from data.pipeline import run_log
from data.pipeline.brokers import get_adapter
from data.pipeline.brokers.angel import fetch_angel
from data.pipeline.brokers.breeze import get_last_breeze_reason
from data.pipeline.brokers.angel import get_last_angel_reason
from data.pipeline.brokers.fyers import fetch_fyers
from data.pipeline.brokers.fyers import get_last_fyers_reason

IST = ZoneInfo("Asia/Kolkata")

_DONE = (None, None, None)


def _next_run_at_interval_plus_one_sec(interval_minutes: int) -> datetime:
    """
    Next run time = next interval boundary (IST) + 1 second.
    E.g. for 15m: if now is 09:40, next run 09:45:01; if now 09:45:01, next 10:00:01.
    """
    now = datetime.now(IST)
    boundaries = list(range(0, 60, interval_minutes))  # 15 -> [0,15,30,45]; 5 -> [0,5,...,55]
    m, sec = now.minute, now.second
    next_m: int | None = None
    for b in boundaries:
        if b > m:
            next_m = b
            break
        if b == m:
            if sec >= 1:
                next_m = None  # past this boundary, use next hour
            else:
                next_m = m  # exactly at boundary, run at boundary+1 sec
            break
    if next_m is not None:
        next_run = now.replace(minute=next_m, second=0, microsecond=0)
    else:
        next_run = (now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).replace(
            minute=boundaries[0]
        )
    next_run += timedelta(seconds=1)
    return next_run


def _split_symbols(symbols: list[str]) -> tuple[list[str], list[str]]:
    """First 1/3 → Angel, remaining 2/3 → Fyers (same as historical_parallel)."""
    n = len(symbols)
    third = max(1, n // 3)
    return symbols[:third], symbols[third:]


def _intraday_angel_worker(
    symbols: list[str],
    range_start: str,
    range_end: str,
    interval: str,
    result_queue: queue.Queue,
) -> None:
    """Fetch full-day range for each symbol from Angel; push (symbol, bars, 'angel') or skip."""
    try:
        for symbol in symbols:
            bars = fetch_angel(symbol, interval, range_start, range_end)
            if bars:
                result_queue.put((symbol, bars, "angel"))
    finally:
        result_queue.put(_DONE)


def _intraday_fyers_worker(
    symbols: list[str],
    range_start: str,
    range_end: str,
    interval: str,
    result_queue: queue.Queue,
) -> None:
    """Fetch full-day range for each symbol from Fyers; push (symbol, bars, 'fyers')."""
    try:
        for symbol in symbols:
            bars = fetch_fyers(symbol, interval, range_start, range_end)
            if bars:
                result_queue.put((symbol, bars, "fyers"))
    finally:
        result_queue.put(_DONE)


def _intraday_fallback_worker(
    symbols: list[str],
    range_start: str,
    range_end: str,
    interval: str,
    result_queue: queue.Queue,
) -> None:
    """Retry failed symbols via Fyers. Pushes (symbol, bars, 'fyers_fallback')."""
    try:
        for symbol in symbols:
            bars = fetch_fyers(symbol, interval, range_start, range_end)
            if bars:
                result_queue.put((symbol, bars, "fyers_fallback"))
    finally:
        result_queue.put(_DONE)


def _intraday_writer(
    result_queue: queue.Queue,
    logger: Any,
    interval: str,
    range_start: str,
    range_end: str,
    done_count_target: int,
    skip_existing: bool = False,
) -> tuple[int, int, set[str]]:
    """Consume queue: upsert and commit per symbol. When skip_existing=True, do not overwrite existing rows (first write wins; createdtime shows when data arrived). Returns (ok_count, fail_count, written_symbols)."""
    conn = db.get_connection()
    try:
        ok_count = 0
        fail_count = 0
        written_symbols: set[str] = set()
        done_count = 0
        while done_count < done_count_target:
            item = result_queue.get()
            if item == _DONE:
                done_count += 1
                continue
            symbol, bars, source = item
            try:
                result = db.upsert_candles(
                    symbol, interval, bars, source, conn=conn, skip_existing=skip_existing
                )
                conn.commit()
                if skip_existing and result is not None:
                    ins, sk = result
                    logger.log_ok(
                        symbol, source,
                        bar_count=f"{ins} new, {sk} already",
                        range_start=range_start, range_end=range_end,
                    )
                else:
                    logger.log_ok(symbol, source, bar_count=len(bars), range_start=range_start, range_end=range_end)
                ok_count += 1
                written_symbols.add(symbol)
            except Exception as e:
                conn.rollback()
                logger.log_fail(symbol, str(e), range_start=range_start, range_end=range_end)
                fail_count += 1
        return ok_count, fail_count, written_symbols
    finally:
        conn.close()


def run(
    date: str,
    interval: str = "15m",
    symbols: list[str] | None = None,
    brokers: list[str] | None = None,
    parallel: bool = False,
    full_refresh: bool = False,
    skip_existing: bool = False,
) -> tuple[Path, int, list]:
    """
    Run intraday pipeline for 09:15–15:30 IST on the given date.
    If parallel=True and both angel and fyers are in brokers, uses parallel fetch (symbol split, queue writer).
    If full_refresh=True (parallel only): skip gap check and fetch full day for all symbols every time.
    If skip_existing=True: do not overwrite existing bars (first write wins). createdtime in DB then shows
    when each bar was first received — use this to confirm when Fyers/data arrived (e.g. late beep if createdtime is 13:00 for 09:30 bar).
    Returns (log_path, failure_count, failures list).
    """
    if symbols is None:
        symbols = config.load_symbols()
    if not symbols:
        print("No symbols to process. Check stock_list.txt or --symbols.")
        return Path(), 0, []
    if brokers is None:
        brokers = config.get_pipeline_brokers()
    if not brokers:
        print("No brokers configured. Set PIPELINE_BROKERS (e.g. angel,breeze,fyers) or BROKER1,BROKER2,BROKER3 in .env")
        return Path(), 0, []

    range_start = f"{date}T09:15:00+05:30"
    range_end = f"{date}T15:15:00+05:30" if interval == "15m" else f"{date}T15:25:00+05:30"

    broker_order = config.get_broker_order()
    params = {
        "date": date,
        "interval": interval,
        "range": "09:15–15:30 IST",
        "symbol_count": len(symbols),
        "parallel": parallel,
        "full_refresh": full_refresh,
    }
    logger = run_log.start_run("intraday", params, broker_order)
    logger.set_total_symbols(len(symbols))

    total_syms = len(symbols)
    print(f"Pipeline intraday started. Log: {logger.log_path}", flush=True)
    mode = "parallel (Angel 1/3, Fyers 2/3)" if parallel else "sequential"
    print(f"Processing {total_syms} symbols for {date} ({interval}, 09:15–15:30 IST) [{mode}]...", flush=True)

    use_parallel = parallel and "angel" in brokers and "fyers" in brokers
    if parallel and not use_parallel:
        print("Parallel requires both angel and fyers in brokers; falling back to sequential.", flush=True)

    conn = db.get_connection()
    try:
        if use_parallel:
            _run_parallel(
                conn=conn,
                symbols=symbols,
                interval=interval,
                range_start=range_start,
                range_end=range_end,
                total_syms=total_syms,
                logger=logger,
                full_refresh=full_refresh,
                skip_existing=skip_existing,
            )
        else:
            _run_sequential(
                conn=conn,
                symbols=symbols,
                interval=interval,
                range_start=range_start,
                range_end=range_end,
                brokers=brokers,
                total_syms=total_syms,
                logger=logger,
                skip_existing=skip_existing,
            )
    finally:
        conn.close()

    log_path, failure_count, failures = logger.finish()
    return log_path, failure_count, failures


def _run_sequential(
    conn: Any,
    symbols: list[str],
    interval: str,
    range_start: str,
    range_end: str,
    brokers: list[str],
    total_syms: int,
    logger: Any,
    skip_existing: bool = False,
) -> None:
    """Original one-symbol-at-a-time flow (try brokers in order, commit per symbol)."""
    global _last_fail_reason
    for idx, symbol in enumerate(symbols, start=1):
        missing = db.missing_bars_in_range(
            symbol, interval, range_start, range_end, conn=conn, include_weekends=False
        )
        if not missing:
            logger.log_ok(symbol, "already_complete", bar_count=None, range_start=range_start, range_end=range_end)
            if total_syms <= 20 or (idx % 50 == 0):
                print(f"  [{idx}/{total_syms}] {symbol}: already complete", flush=True)
            continue

        bars, source, fail_reasons = _fetch_from_brokers(symbol, interval, range_start, range_end, brokers)
        if bars and source:
            result = db.upsert_candles(
                symbol, interval, bars, source, conn=conn, skip_existing=skip_existing
            )
            conn.commit()
            if skip_existing and result is not None:
                ins, sk = result
                logger.log_ok(
                    symbol, source,
                    bar_count=f"{ins} new, {sk} already",
                    range_start=range_start, range_end=range_end,
                )
                print(f"  [{idx}/{total_syms}] {symbol}: ok  source={source}  {ins} new, {sk} already (createdtime=when first received)", flush=True)
            else:
                logger.log_ok(symbol, source, bar_count=len(bars), range_start=range_start, range_end=range_end)
                print(f"  [{idx}/{total_syms}] {symbol}: ok  source={source}  bars={len(bars)}", flush=True)
        else:
            combined = " | ".join(fail_reasons) if fail_reasons else (_last_fail_reason or "all brokers failed or empty")
            if db.has_any_bars_in_range(symbol, interval, range_start, range_end, conn=conn):
                logger.log_skip(symbol, "no new data from brokers; keeping existing", range_start=range_start, range_end=range_end)
                print(f"  [{idx}/{total_syms}] {symbol}: skipped (partial data kept)", flush=True)
            else:
                logger.log_fail(symbol, combined, range_start=range_start, range_end=range_end)
                print(f"  [{idx}/{total_syms}] {symbol}: failed  {combined[:80]}", flush=True)


def _run_parallel(
    conn: Any,
    symbols: list[str],
    interval: str,
    range_start: str,
    range_end: str,
    total_syms: int,
    logger: Any,
    full_refresh: bool = False,
    skip_existing: bool = False,
) -> None:
    """Parallel flow: split symbols (1/3 Angel, 2/3 Fyers), two workers, queue writer, then fallback for failed."""
    angel_symbols, fyers_symbols = _split_symbols(symbols)
    if full_refresh:
        # No gap check: fetch full day for all symbols (faster when brokers have bandwidth).
        angel_to_fetch = list(angel_symbols)
        fyers_to_fetch = list(fyers_symbols)
    else:
        angel_to_fetch = [s for s in angel_symbols if db.missing_bars_in_range(s, interval, range_start, range_end, conn=conn, include_weekends=False)]
        fyers_to_fetch = [s for s in fyers_symbols if db.missing_bars_in_range(s, interval, range_start, range_end, conn=conn, include_weekends=False)]
        for s in angel_symbols:
            if s not in angel_to_fetch:
                logger.log_ok(s, "already_complete", bar_count=None, range_start=range_start, range_end=range_end)
        for s in fyers_symbols:
            if s not in fyers_to_fetch:
                logger.log_ok(s, "already_complete", bar_count=None, range_start=range_start, range_end=range_end)

    result_queue: queue.Queue = queue.Queue()
    workers_done_target = 2  # angel + fyers
    writer_done_target = 2

    angel_t = threading.Thread(
        target=_intraday_angel_worker,
        args=(angel_to_fetch, range_start, range_end, interval, result_queue),
        daemon=True,
    )
    fyers_t = threading.Thread(
        target=_intraday_fyers_worker,
        args=(fyers_to_fetch, range_start, range_end, interval, result_queue),
        daemon=True,
    )
    writer_result: list[tuple[int, int, set[str]]] = []

    def run_writer() -> None:
        res = _intraday_writer(
            result_queue, logger, interval, range_start, range_end, writer_done_target,
            skip_existing=skip_existing,
        )
        writer_result.append(res)

    writer_t = threading.Thread(target=run_writer, daemon=True)
    writer_t.start()
    angel_t.start()
    fyers_t.start()
    # Join with timeout so main thread can respond to Ctrl+C (KeyboardInterrupt)
    while angel_t.is_alive() or fyers_t.is_alive() or writer_t.is_alive():
        angel_t.join(timeout=0.5)
        fyers_t.join(timeout=0.5)
        writer_t.join(timeout=0.5)

    ok_count, fail_count, written_symbols = writer_result[0] if writer_result else (0, 0, set())
    angel_failed = set(angel_to_fetch) - written_symbols
    need_fallback = [
        s for s in angel_failed
        if not db.has_any_bars_in_range(s, interval, range_start, range_end, conn=conn)
    ]
    for s in angel_failed:
        if s not in need_fallback:
            logger.log_skip(s, "no new data from brokers; keeping existing", range_start=range_start, range_end=range_end)
    if need_fallback:
        result_queue2: queue.Queue = queue.Queue()
        fallback_t = threading.Thread(
            target=_intraday_fallback_worker,
            args=(need_fallback, range_start, range_end, interval, result_queue2),
            daemon=True,
        )
        fallback_ok: list[int] = []
        fallback_fail: list[int] = []
        fallback_written: list[set[str]] = []

        def run_fallback_writer() -> None:
            o, f, w = _intraday_writer(
                result_queue2, logger, interval, range_start, range_end, 1,
                skip_existing=skip_existing,
            )
            fallback_ok.append(o)
            fallback_fail.append(f)
            fallback_written.append(w)

        writer_t2 = threading.Thread(target=run_fallback_writer, daemon=True)
        writer_t2.start()
        fallback_t.start()
        while fallback_t.is_alive() or writer_t2.is_alive():
            fallback_t.join(timeout=0.5)
            writer_t2.join(timeout=0.5)
        ok_count += fallback_ok[0] if fallback_ok else 0
        fail_count += fallback_fail[0] if fallback_fail else 0
    print(f"  Parallel: {ok_count} written, {fail_count} write failures", flush=True)


_last_fail_reason: str | None = None


def _fetch_from_brokers(
    symbol: str,
    interval: str,
    from_dt: str,
    to_dt: str,
    broker_names: list[str],
) -> tuple[list, str | None, list[str]]:
    """Try each broker in order; return (bars, source, fail_reasons). Log shows all broker attempts."""
    global _last_fail_reason
    _last_fail_reason = None
    fail_reasons: list[str] = []
    for name in broker_names:
        try:
            fetch_fn = get_adapter(name)
            bars = fetch_fn(symbol, interval, from_dt, to_dt)
            if bars:
                return bars, name, []
            if name == "breeze":
                detail = get_last_breeze_reason()
                reason = f"breeze: {detail}" if detail else "breeze returned no data"
            elif name == "angel":
                detail = get_last_angel_reason()
                reason = f"angel: {detail}" if detail else "angel returned no data"
            elif name == "fyers":
                detail = get_last_fyers_reason()
                reason = f"fyers: {detail}" if detail else "fyers returned no data"
            else:
                reason = f"{name} returned no data"
            _last_fail_reason = reason
            fail_reasons.append(reason)
        except Exception as e:
            reason = f"{name}: {e}"
            _last_fail_reason = reason
            fail_reasons.append(reason)
    return [], None, fail_reasons


def _today_ist() -> str:
    """Return today's date in YYYY-MM-DD (IST)."""
    return datetime.now(IST).strftime("%Y-%m-%d")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Intraday pipeline: fill missing 09:15–15:30 bars for a date (default: today IST)"
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Date YYYY-MM-DD (default: today IST)",
    )
    parser.add_argument("--interval", default="15m", choices=["5m", "15m"], help="Candle interval")
    parser.add_argument("--symbols", type=str, help="Comma-separated symbols; default: stock_list.txt")
    parser.add_argument(
        "--brokers",
        type=str,
        help="Comma-separated brokers to try (e.g. angel,breeze,fyers); default: PIPELINE_BROKERS or .env",
    )
    parser.add_argument(
        "--every",
        type=float,
        metavar="MINUTES",
        default=None,
        help="Run at each N-minute boundary + 1s (e.g. 10:15:01, 10:30:01). Uses today's date each run. Stop with Ctrl+C.",
    )
    parser.add_argument(
        "--parallel",
        action="store_true",
        help="Fetch in parallel: first 1/3 symbols Angel, rest Fyers (like historical_parallel); fastest.",
    )
    parser.add_argument(
        "--full-refresh",
        action="store_true",
        help="[Parallel only] Skip gap check; fetch full day for all symbols every run (faster when brokers have bandwidth).",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Do not overwrite existing bars (first write wins). createdtime in DB = when bar was first received; use to confirm when Fyers/data arrived.",
    )
    args = parser.parse_args()

    skip_existing = args.skip_existing or (
        os.getenv("SKIP_EXISTING_CANDLES", "").strip().lower() in ("1", "true", "yes")
    )

    date = args.date or _today_ist()
    symbols = None
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    brokers = None
    if args.brokers:
        brokers = [s.strip().lower() for s in args.brokers.split(",") if s.strip()]

    run_count = 0
    while True:
        try:
            run_count += 1
            if args.every and run_count > 1:
                date = _today_ist()
                print(f"\n--- Run #{run_count} (date={date}) ---", flush=True)
            result = run(date=date, interval=args.interval, symbols=symbols, brokers=brokers, parallel=args.parallel, full_refresh=args.full_refresh, skip_existing=skip_existing)
            log_path, failure_count, failures = result

            total = len(symbols) if symbols else len(config.load_symbols())
            print(f"Pipeline intraday finished. Date: {date}, Symbols: {total}, Failed: {failure_count}. See {log_path} for details.", flush=True)
            if failures:
                print("Failures:")
                for symbol, reason, range_info in failures:
                    if range_info:
                        print(f"  - {symbol} ({range_info}): {reason}")
                    else:
                        print(f"  - {symbol}: {reason}")

            if args.every is None:
                break
            # Align next run to interval boundary + 1 second (e.g. 10:15:01, 10:30:01)
            interval_min = int(args.every)
            next_run = _next_run_at_interval_plus_one_sec(interval_min)
            sleep_secs = (next_run - datetime.now(IST)).total_seconds()
            if sleep_secs > 0:
                print(f"Next run at {next_run.strftime('%H:%M:%S')} IST (Ctrl+C to stop)...", flush=True)
                time.sleep(sleep_secs)
            else:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nStopped by user.", flush=True)
            break


if __name__ == "__main__":
    main()
