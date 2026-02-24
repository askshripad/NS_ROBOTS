"""
Config for Nix2B Higher High (H–HH) backtest.
Read data from data/ohlcv15.db; stock list from stock_list.txt.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_ROOT = _SCRIPT_DIR.parent   # Backtest/
PROJECT_ROOT = _ROOT.parent  # repo root
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Date range and interval
START_DATE = "2025-01-01"
END_DATE = "2025-12-31"
INTERVAL = "15m"

# Paths (project root)
STOCK_LIST_FILE = PROJECT_ROOT / "stock_list.txt"
DB_PATH = PROJECT_ROOT / "data" / "ohlcv15.db"

# Step 1 (High H): candle high > max(high of last H_LOOKBACK candles),
# and no candle in the previous H_NO_HIGHER_BEFORE bars may have high >= H's high (clean high).
H_LOOKBACK = 5
H_NO_HIGHER_BEFORE = 20

# Between H and HH: at least this many candles total (proper swing)
MIN_CANDLES_BETWEEN_H_AND_HH = 15

# Swing structure: (1) at least MIN_SWING_DOWN consecutive candles below H's high (swing down to low)
MIN_SWING_DOWN = 5
# (1b) H is "tip": in that down leg, at least this many candles must have close below H's low
MIN_CLOSES_BELOW_H_LOW = 5
# (2) then at least MIN_CANDLES_UP_TO_HH candles from that low to the HH candle (up leg)
MIN_CANDLES_UP_TO_HH = 8
# H zone: when multiple bars qualify as H within this many bars, take the last (rightmost) as H
H_ZONE_BARS = 10

# Step 2 (HH): must break H's high (HH.high > H.high). HH may close above H's high (loosened).
# Invalidation: if the next or next-to-next candle closes above HH's high, the H-HH pattern is invalid (do not add).
HH_INVALIDATE_BARS_AFTER = 2  # check next 2 candles after HH; if any closes above HH.high, pattern invalid
