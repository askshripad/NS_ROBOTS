"""
Pipeline run logging: one file per run in data/logs/, with start info, per-symbol outcome, and end summary.
Returns log path and failure count so CLI can print a one-line summary and failure list to stdout.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from . import config

# Failure entry: (symbol, reason, optional range or date info)
FailureEntry = tuple[str, str, str | None]


class RunLogger:
    """
    One run log: open file at start, write per-symbol/range outcomes, write summary at finish.
    Use log_ok / log_fail for each symbol (or per range if preferred); call finish() at end.
    """

    def __init__(self, pipeline_type: str, params: dict[str, Any], broker_order: tuple[str, str, str]):
        self.pipeline_type = pipeline_type  # "historical" or "intraday"
        self.params = params
        self.broker_order = broker_order
        self.log_dir = config.get_logs_dir()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        ts = now.strftime("%Y-%m-%d_%H%M%S")
        self.log_path = self.log_dir / f"pipeline_{pipeline_type}_{ts}.log"
        self._file = open(self.log_path, "w", encoding="utf-8")
        self._ok_count = 0
        self._fail_count = 0
        self._failures: list[FailureEntry] = []
        self._failed_symbols: set[str] = set()
        self._total_symbols = 0
        self._write_start()

    def _write_start(self) -> None:
        self._file.write(f"Pipeline: {self.pipeline_type}\n")
        for k, v in self.params.items():
            self._file.write(f"  {k}: {v}\n")
        self._file.write(f"  BROKER1: {self.broker_order[0]}, BROKER2: {self.broker_order[1]}, BROKER3: {self.broker_order[2]}\n")
        self._file.write("-" * 60 + "\n")
        self._file.flush()

    def log_ok(
        self,
        symbol: str,
        source: str,
        bar_count: int | str | None = None,
        range_start: str | None = None,
        range_end: str | None = None,
    ) -> None:
        """Log a successful fetch for this symbol (or range)."""
        self._ok_count += 1
        line = f"  {symbol}: ok  source={source}"
        if bar_count is not None:
            line += f"  bars={bar_count}"
        if range_start and range_end:
            line += f"  range={range_start[:10]}..{range_end[:10]}"
        self._file.write(line + "\n")
        self._file.flush()

    def log_fail(
        self,
        symbol: str,
        reason: str,
        range_start: str | None = None,
        range_end: str | None = None,
    ) -> None:
        """Log a failed fetch. Appends to failure list for summary."""
        self._fail_count += 1
        self._failed_symbols.add(symbol)
        range_info = None
        if range_start and range_end:
            range_info = f"{range_start[:10]} to {range_end[:10]}"
        self._failures.append((symbol, reason, range_info))
        line = f"  {symbol}: failed  reason={reason}"
        if range_info:
            line += f"  ({range_info})"
        self._file.write(line + "\n")
        self._file.flush()

    def log_skip(
        self,
        symbol: str,
        reason: str,
        range_start: str | None = None,
        range_end: str | None = None,
    ) -> None:
        """Log a skipped range (e.g. no data from any broker or already has data). Does not count as failure."""
        line = f"  {symbol}: skipped  reason={reason}"
        if range_start and range_end:
            line += f"  ({range_start[:10]} to {range_end[:10]})"
        self._file.write(line + "\n")
        self._file.flush()

    def set_total_symbols(self, n: int) -> None:
        """Set total symbols processed (for summary)."""
        self._total_symbols = n

    def finish(self) -> tuple[Path, int, list[FailureEntry]]:
        """
        Write summary block and close file. Returns (log_path, failure_count, failures).
        """
        self._file.write("-" * 60 + "\n")
        self._file.write("Summary\n")
        self._file.write(f"  Total symbols: {self._total_symbols}\n")
        self._file.write(f"  Symbols fully OK: {self._total_symbols - len(self._failed_symbols)}\n")
        self._file.write(f"  Symbols with at least one failure: {len(self._failed_symbols)}\n")
        self._file.write(f"  Total failed range fetches: {self._fail_count}\n")
        if self._failures:
            self._file.write("  Failures:\n")
            for symbol, reason, range_info in self._failures:
                if range_info:
                    self._file.write(f"    - {symbol} ({range_info}): {reason}\n")
                else:
                    self._file.write(f"    - {symbol}: {reason}\n")
        self._file.flush()
        self._file.close()
        return self.log_path, self._fail_count, self._failures


def start_run(
    pipeline_type: str,
    params: dict[str, Any],
    broker_order: tuple[str, str, str],
) -> RunLogger:
    """
    Start a new run log. Returns a RunLogger; call log_ok/log_fail per symbol/range, then finish().
    """
    return RunLogger(pipeline_type, params, broker_order)


if __name__ == "__main__":
    # Step 4 validation
    from . import config
    order = config.get_broker_order()
    params = {"start_date": "2026-01-01", "end_date": "2026-01-31", "interval": "15m", "symbol_count": 3}
    logger = start_run("historical", params, order)
    logger.set_total_symbols(3)
    logger.log_ok("SBIN", "angel", bar_count=100, range_start="2026-01-01T09:15:00+05:30", range_end="2026-01-05T15:30:00+05:30")
    logger.log_ok("RELIANCE", "fyers", bar_count=50)
    logger.log_fail("SOMESYMBOL", "all brokers failed", range_start="2026-01-01T09:15:00+05:30", range_end="2026-01-01T15:30:00+05:30")
    path, fail_count, failures = logger.finish()
    print("Step 4 - Run log validation")
    print("  Log file:", path)
    print("  Failure count:", fail_count)
    print("  Failures:", failures)
    print("  Done. Check file content above path.")
