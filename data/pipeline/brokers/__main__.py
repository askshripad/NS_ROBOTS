# Run: python -m data.pipeline.brokers
from . import get_adapter
from .base import normalize_bars, filter_bars_to_range

if __name__ == "__main__":
    print("Step 3 - Broker adapters validation")
    for n in ("angel", "breeze", "fyers"):
        fn = get_adapter(n)
        print(f"  get_adapter({n!r}): {fn.__name__}")
    raw = [(1739511900, 100.0, 101.0, 99.0, 100.5, 1000)]
    bars = normalize_bars(raw)
    print("  normalize_bars(1 row):", bars[0]["datetime"][:19], "close=", bars[0]["close"])
    filtered = filter_bars_to_range(bars, "2026-02-14T09:15:00+05:30", "2026-02-14T15:30:00+05:30")
    print("  filter_bars_to_range:", len(filtered), "bar(s)")
    print("  Done.")
