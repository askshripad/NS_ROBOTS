"""
Reusable read/load from pipeline SQLite (data/ohlcv15.db) for backtests and validation.
Use load_candles_from_db for same contract as broker step1 (df with datetime, open, high, low, close, volume).
"""

from __future__ import annotations

from .db import get_connection, load_candles_from_db

__all__ = ["load_candles_from_db", "get_connection"]
