"""
Pipeline 1 — Historical: backfill gaps and upgrade Fyers-only ranges.
Uses configurable broker list (default: PIPELINE_BROKERS env or BROKER1,BROKER2,BROKER3).
Run from project root: python -m data.pipeline.historical --start 2026-01-01 --end 2026-01-31 --interval 15m
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Ensure project root is on path when run as python -m data.pipeline.historical
if __name__ == "__main__":
    _root = Path(__file__).resolve().parent.parent.parent
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from data.pipeline import config
from data.pipeline import db
from data.pipeline import run_log
from data.pipeline.brokers import get_adapter
from data.pipeline.brokers.breeze import get_last_breeze_reason
from data.pipeline.brokers.angel import get_last_angel_reason
from data.pipeline.brokers.fyers import get_last_fyers_reason


def run(
    start_date: str,
    end_date: str,
    interval: str = "15m",
    symbols: list[str] | None = None,
    brokers: list[str] | None = None,
    include_weekends: bool = False,
) -> tuple[Path, int, list]:
    """
    Run historical pipeline. Returns (log_path, failure_count, failures list).
    When include_weekends is False (default), Saturday and Sunday are skipped; use --force to include them.
    """
    if symbols is None:
        symbols = config.load_symbols()
    if not symbols:
        print("No symbols to process. Check stock_list.txt or --symbols.")
        return Path(), 0, []
    if brokers is None:
        brokers = config.get_pipeline_brokers()
    if not brokers:
        print("No brokers configured. Set PIPELINE_BROKERS (e.g. breeze) or BROKER1,BROKER2,BROKER3 in .env")
        return Path(), 0, []

    broker_order = config.get_broker_order()
    params = {
        "start_date": start_date,
        "end_date": end_date,
        "interval": interval,
        "symbol_count": len(symbols),
        "include_weekends": include_weekends,
    }
    logger = run_log.start_run("historical", params, broker_order)
    logger.set_total_symbols(len(symbols))

    total_syms = len(symbols)
    print(f"Pipeline historical started. Log: {logger.log_path}", flush=True)
    if not include_weekends:
        print("Weekends (Sat/Sun) excluded. Use --force to include.", flush=True)
    print(f"Processing {total_syms} symbols ({start_date} to {end_date}, {interval})...", flush=True)

    conn = db.get_connection()
    try:
        for idx, symbol in enumerate(symbols, start=1):
            gaps_list = db.gaps(symbol, interval, start_date, end_date, conn=conn, include_weekends=include_weekends)
            upgrade_list = db.ranges_where_all_source_fyers(symbol, interval, start_date, end_date, conn=conn, include_weekends=include_weekends)
            print(f"  [{idx}/{total_syms}] {symbol}: {len(gaps_list)} gaps, {len(upgrade_list)} upgrade ranges", flush=True)

            # True gaps: try all configured brokers in order
            for g_idx, (from_dt, to_dt) in enumerate(gaps_list, start=1):
                if db.has_any_bars_in_range(symbol, interval, from_dt, to_dt, conn=conn):
                    logger.log_skip(symbol, "already has data in range", range_start=from_dt, range_end=to_dt)
                    continue
                if len(gaps_list) > 1:
                    print(f"    gap {g_idx}/{len(gaps_list)}: fetching...", end=" ", flush=True)
                bars, source, fail_reasons = _fetch_from_brokers(symbol, interval, from_dt, to_dt, brokers)
                if len(gaps_list) > 1:
                    print(f"-> {len(bars)} bars" if bars else "-> failed", flush=True)
                if bars and source:
                    db.upsert_candles(symbol, interval, bars, source, conn=conn)
                    logger.log_ok(symbol, source, bar_count=len(bars), range_start=from_dt, range_end=to_dt)
                else:
                    combined = " | ".join(fail_reasons) if fail_reasons else (_last_fail_reason or "all brokers failed or empty")
                    date_str = from_dt[:10]
                    range_start_date = f"{date_str}T09:15:00+05:30"
                    range_end_date = f"{date_str}T15:30:00+05:30"
                    if db.has_any_bars_in_range(symbol, interval, range_start_date, range_end_date, conn=conn):
                        logger.log_skip(symbol, "no new data from brokers; keeping existing data", range_start=from_dt, range_end=to_dt)
                    else:
                        logger.log_fail(symbol, combined, range_start=from_dt, range_end=to_dt)

            # Upgrade ranges (Fyers-only): try only BROKER1 and BROKER2 (no Fyers).
            # If both fail we do NOT fall back to Fyers — existing Fyers data is left as-is.
            upgrade_brokers = [b for b in brokers if b != "fyers"]
            for u_idx, (from_dt, to_dt) in enumerate(upgrade_list, start=1):
                if len(upgrade_list) > 1:
                    print(f"    upgrade {u_idx}/{len(upgrade_list)}: fetching...", end=" ", flush=True)
                bars, source, fail_reasons = _fetch_from_brokers(symbol, interval, from_dt, to_dt, upgrade_brokers)
                if len(upgrade_list) > 1:
                    print(f"-> {len(bars)} bars" if bars else "-> failed", flush=True)
                if bars and source:
                    db.upsert_candles(symbol, interval, bars, source, conn=conn)
                    logger.log_ok(symbol, source, bar_count=len(bars), range_start=from_dt, range_end=to_dt)
                else:
                    combined = " | ".join(fail_reasons) if fail_reasons else (_last_fail_reason or "upgrade range: BROKER1 and BROKER2 failed or empty")
                    logger.log_fail(symbol, combined, range_start=from_dt, range_end=to_dt)

            # If no gaps and no upgrade ranges, symbol is already complete
            if not gaps_list and not upgrade_list:
                logger.log_ok(symbol, "already_complete", bar_count=None)
            conn.commit()
    finally:
        conn.close()

    log_path, failure_count, failures = logger.finish()
    return log_path, failure_count, failures


_last_fail_reason: str | None = None


def _fetch_from_brokers(
    symbol: str,
    interval: str,
    from_dt: str,
    to_dt: str,
    broker_names: list[str],
) -> tuple[list, str | None, list[str]]:
    """
    Try each broker in order; return (bars, source, fail_reasons).
    fail_reasons lists each broker attempt that returned no data (so log shows angel + fyers etc).
    """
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Historical pipeline: fill gaps and upgrade Fyers ranges")
    parser.add_argument("--start", required=True, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="End date YYYY-MM-DD")
    parser.add_argument("--interval", default="15m", choices=["5m", "15m"], help="Candle interval")
    parser.add_argument("--symbols", type=str, help="Comma-separated symbols; default: stock_list.txt")
    parser.add_argument("--brokers", type=str, help="Comma-separated brokers to try (e.g. breeze); default: PIPELINE_BROKERS or .env")
    parser.add_argument("--force", action="store_true", help="Include weekends (Saturday, Sunday); default is to skip them")
    args = parser.parse_args()

    symbols = None
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    brokers = None
    if args.brokers:
        brokers = [s.strip().lower() for s in args.brokers.split(",") if s.strip()]

    result = run(
        start_date=args.start,
        end_date=args.end,
        interval=args.interval,
        symbols=symbols,
        brokers=brokers,
        include_weekends=args.force,
    )
    log_path, failure_count, failures = result

    total = len(symbols) if symbols else len(config.load_symbols())
    print(f"Pipeline historical finished. Symbols: {total}, Failed: {failure_count}. See {log_path} for details.")
    if failures:
        print("Failures:")
        for symbol, reason, range_info in failures:
            if range_info:
                print(f"  - {symbol} ({range_info}): {reason}")
            else:
                print(f"  - {symbol}: {reason}")


if __name__ == "__main__":
    main()
