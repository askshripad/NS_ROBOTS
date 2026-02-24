"""
Nix2B Bullish Swing — Higher High (H → HH) pattern detection.

Step 1 (H): Candle whose high > max(high of last 5 candles), and no candle in the
            previous 20 bars has high >= H's high (clean high).
H as tip: In the down leg, at least 5 consecutive bars below H's high, and at least
          5 of those bars must have close below H's low (real pullback).
H candidates are clustered by proximity; in each zone the last (rightmost) bar is taken as H.
Step 2 (HH): First bar that breaks H's high. HH may close above H's high.
Invalidation: if the next or next-to-next candle closes above HH's high, pattern invalid.
Among overlapping H–HH zones, only outermost (earliest H, latest HH span) are kept.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

import config as cfg


@dataclass
class HHHSignal:
    """One detected H → HH pattern."""
    symbol: str
    h_datetime: Any      # bar time of Step 1 (H)
    hh_datetime: Any     # bar time of Step 2 (HH)
    h_high: float
    h_close: float
    hh_high: float
    hh_close: float
    bars_between: int
    swing_down_bars: int  # number of candles in the down leg (below H high)
    swing_up_bars: int    # number of candles from end of swing low to HH candle (up leg)


def _is_step1_high(df: pd.DataFrame, i: int) -> bool:
    """
    True if bar i is a Step 1 (H) candle:
    (1) high > max(high of previous H_LOOKBACK candles).
    (2) No candle in the previous H_NO_HIGHER_BEFORE bars has high >= bar i's high.
    """
    if i < cfg.H_LOOKBACK or i < cfg.H_NO_HIGHER_BEFORE:
        return False
    h = float(df["high"].iloc[i])
    # (1) higher than last H_LOOKBACK
    prev_highs = df["high"].iloc[i - cfg.H_LOOKBACK : i]
    if h <= float(prev_highs.max()):
        return False
    # (2) no higher high in previous H_NO_HIGHER_BEFORE bars
    before = df["high"].iloc[i - cfg.H_NO_HIGHER_BEFORE : i]
    if (before >= h).any():
        return False
    return True


def _swing_down_length(df: pd.DataFrame, h_idx: int, h_high: float) -> int:
    """
    Length of the first run of consecutive bars after h_idx where each has
    high < h_high and close < h_high. Returns 0 if the first bar doesn't qualify.
    """
    n = 0
    for k in range(h_idx + 1, len(df)):
        if float(df["high"].iloc[k]) >= h_high or float(df["close"].iloc[k]) >= h_high:
            break
        n += 1
    return n


def _swing_down_closes_below_h_low(
    df: pd.DataFrame, h_idx: int, h_high: float, h_low: float, swing_down: int
) -> int:
    """
    In the first `swing_down` bars after h_idx (the down leg: high and close < h_high),
    count how many bars have close < h_low (H is "tip" — real pullback below H's low).
    """
    count = 0
    for k in range(h_idx + 1, min(h_idx + 1 + swing_down, len(df))):
        if float(df["high"].iloc[k]) >= h_high or float(df["close"].iloc[k]) >= h_high:
            break
        if float(df["close"].iloc[k]) < h_low:
            count += 1
    return count


def _get_h_candidates(df: pd.DataFrame) -> list[int]:
    """
    Return list of bar indices that qualify as H:
    Step 1 (lookback + no higher before) + swing_down >= MIN_SWING_DOWN +
    at least MIN_CLOSES_BELOW_H_LOW bars in down leg have close < H's low (H is tip).
    """
    min_bars = max(cfg.H_NO_HIGHER_BEFORE, cfg.H_LOOKBACK) + cfg.MIN_CANDLES_BETWEEN_H_AND_HH + 1
    if len(df) < min_bars:
        return []
    candidates: list[int] = []
    i_start = max(cfg.H_LOOKBACK, cfg.H_NO_HIGHER_BEFORE)
    for i in range(i_start, len(df)):
        if not _is_step1_high(df, i):
            continue
        h_high = float(df["high"].iloc[i])
        h_low = float(df["low"].iloc[i])
        swing_down = _swing_down_length(df, i, h_high)
        if swing_down < cfg.MIN_SWING_DOWN:
            continue
        closes_below_low = _swing_down_closes_below_h_low(df, i, h_high, h_low, swing_down)
        if closes_below_low < cfg.MIN_CLOSES_BELOW_H_LOW:
            continue
        candidates.append(i)
    return candidates


def _cluster_h_zones(candidates: list[int]) -> list[int]:
    """
    Group H candidates within H_ZONE_BARS of each other; return one index per zone (the last = rightmost).
    So when 09:30 and 10:15 both qualify, we keep 10:15 as the H for that zone.
    """
    if not candidates:
        return []
    out: list[int] = []
    zone_start = candidates[0]
    for idx in candidates:
        if idx <= zone_start + cfg.H_ZONE_BARS:
            zone_last = idx
        else:
            out.append(zone_last)
            zone_start = idx
            zone_last = idx
    out.append(zone_last)
    return out


def _find_hh_for_h(
    df: pd.DataFrame,
    i: int,
    h_high: float,
    h_close: float,
    h_datetime: Any,
    swing_down: int,
) -> HHHSignal | None:
    """Find first bar that breaks H's high and passes invalidation; return HHHSignal or None."""
    last_down = i + 1 + swing_down
    j_start = max(last_down, i + cfg.MIN_CANDLES_BETWEEN_H_AND_HH + 1)
    for j in range(j_start, len(df)):
        hh_high = float(df["high"].iloc[j])
        if hh_high <= h_high:
            continue
        invalid = False
        for k in range(1, cfg.HH_INVALIDATE_BARS_AFTER + 1):
            if j + k >= len(df):
                break
            if float(df["close"].iloc[j + k]) > hh_high:
                invalid = True
                break
        if invalid:
            return None
        hh_close = float(df["close"].iloc[j])
        hh_datetime = df["datetime"].iloc[j]
        bars_between = j - i - 1
        swing_up = j - last_down + 1
        return HHHSignal(
            symbol="",  # caller sets
            h_datetime=h_datetime,
            hh_datetime=hh_datetime,
            h_high=h_high,
            h_close=h_close,
            hh_high=hh_high,
            hh_close=hh_close,
            bars_between=bars_between,
            swing_down_bars=swing_down,
            swing_up_bars=swing_up,
        )
    return None


def _outermost_signals(signals: list[HHHSignal]) -> list[HHHSignal]:
    """
    Keep only signals that are not strictly inside another (outermost zones).
    Remove A if there exists B with B.h_datetime <= A.h_datetime and B.hh_datetime >= A.hh_datetime (one strict).
    """
    if len(signals) <= 1:
        return signals
    kept: list[HHHSignal] = []
    for s in signals:
        h_dt = pd.Timestamp(s.h_datetime) if s.h_datetime is not None else None
        hh_dt = pd.Timestamp(s.hh_datetime) if s.hh_datetime is not None else None
        if h_dt is None or hh_dt is None:
            kept.append(s)
            continue
        enclosed = False
        for t in signals:
            if t is s:
                continue
            t_h = pd.Timestamp(t.h_datetime) if t.h_datetime is not None else None
            t_hh = pd.Timestamp(t.hh_datetime) if t.hh_datetime is not None else None
            if t_h is None or t_hh is None:
                continue
            if t_h <= h_dt and t_hh >= hh_dt and (t_h < h_dt or t_hh > hh_dt):
                enclosed = True
                break
        if not enclosed:
            kept.append(s)
    return kept


def find_h_hh_signals(symbol: str, df: pd.DataFrame) -> list[HHHSignal]:
    """
    Detect all H → HH patterns in the OHLCV series.
    - Build H candidate list (Step 1 + swing down + at least 5 closes below H's low in down leg).
    - Cluster nearby H candidates into zones; take the last (rightmost) bar in each zone as H.
    - For each H, find first HH; invalidate if next 2 bars close above HH high.
    - Among overlapping H–HH zones, keep only outermost (earliest H, latest HH span).
    df must have columns: datetime, open, high, low, close, volume.
    """
    min_bars = max(cfg.H_NO_HIGHER_BEFORE, cfg.H_LOOKBACK) + cfg.MIN_CANDLES_BETWEEN_H_AND_HH + 1
    if df is None or df.empty or len(df) < min_bars:
        return []

    candidates = _get_h_candidates(df)
    representatives = _cluster_h_zones(candidates)

    signals: list[HHHSignal] = []
    for i in representatives:
        h_high = float(df["high"].iloc[i])
        h_close = float(df["close"].iloc[i])
        h_datetime = df["datetime"].iloc[i]
        swing_down = _swing_down_length(df, i, h_high)
        sig = _find_hh_for_h(df, i, h_high, h_close, h_datetime, swing_down)
        if sig is not None:
            sig.symbol = symbol
            signals.append(sig)

    return _outermost_signals(signals)


def analyze_why_no_signal(
    symbol: str,
    df: pd.DataFrame,
    h_date_str: str,
    hh_date_str: str,
) -> list[str]:
    """
    Explain why no H–HH signal was created for an expected H on h_date and HH on hh_date.
    Uses current rules: Step 1, swing_down, MIN_CLOSES_BELOW_H_LOW (H tip), clustering, HH + invalidation.
    """
    out: list[str] = []
    if df is None or df.empty:
        return [f"[{symbol}] No data."]

    df["_date"] = pd.to_datetime(df["datetime"]).dt.date
    try:
        h_date = pd.to_datetime(h_date_str).date()
        hh_date = pd.to_datetime(hh_date_str).date()
    except Exception as e:
        return [f"Invalid dates: {e}"]

    if df["_date"].eq(h_date).sum() == 0:
        return [f"[{symbol}] No bars on H date {h_date_str}."]
    if df["_date"].eq(hh_date).sum() == 0:
        return [f"[{symbol}] No bars on HH date {hh_date_str}."]

    candidates = _get_h_candidates(df)
    representatives = _cluster_h_zones(candidates)

    # Which representative falls on h_date?
    rep_on_h_date = [i for i in representatives if i < len(df) and df["_date"].iloc[i] == h_date]
    if rep_on_h_date:
        i = rep_on_h_date[0]
        h_high = float(df["high"].iloc[i])
        h_low = float(df["low"].iloc[i])
        h_datetime = df["datetime"].iloc[i]
        swing_down = _swing_down_length(df, i, h_high)
        out.append(f"[{symbol}] Representative H (after clustering) on {h_date_str}: index {i}, {h_datetime} high={h_high:.2f} low={h_low:.2f}.")
        last_down = i + 1 + swing_down
        j_start = max(last_down, i + cfg.MIN_CANDLES_BETWEEN_H_AND_HH + 1)
        out.append(f"  swing_down={swing_down}, j_start index={j_start}.")

        first_break_idx = None
        for j in range(j_start, len(df)):
            if float(df["high"].iloc[j]) > h_high:
                first_break_idx = j
                break
        if first_break_idx is None:
            out.append("  -> No bar ever breaks H's high after j_start.")
            return out

        j_dt = df["datetime"].iloc[first_break_idx]
        j_high = float(df["high"].iloc[first_break_idx])
        out.append(f"  First break: index={first_break_idx}, {j_dt}, high={j_high:.2f}.")
        invalid = False
        for k in range(1, cfg.HH_INVALIDATE_BARS_AFTER + 1):
            if first_break_idx + k >= len(df):
                break
            c = float(df["close"].iloc[first_break_idx + k])
            if c > j_high:
                invalid = True
                out.append(f"  -> Invalid: bar {k} after HH (close={c:.2f}) closes above HH high ({j_high:.2f}).")
                break
        if not invalid:
            out.append("  -> Passes invalidation.")
        if df["_date"].iloc[first_break_idx] != hh_date:
            out.append(f"  HH bar is on {df['_date'].iloc[first_break_idx]}, not {hh_date_str}.")
        return out

    # No representative on h_date — explain why
    i_start = max(cfg.H_LOOKBACK, cfg.H_NO_HIGHER_BEFORE)
    for i in range(i_start, len(df)):
        if df["_date"].iloc[i] != h_date:
            continue
        if not _is_step1_high(df, i):
            continue
        h_high = float(df["high"].iloc[i])
        h_low = float(df["low"].iloc[i])
        h_datetime = df["datetime"].iloc[i]
        swing_down = _swing_down_length(df, i, h_high)
        out.append(f"[{symbol}] Candidate H at index {i}: {h_datetime} high={h_high:.2f} low={h_low:.2f}.")
        if swing_down < cfg.MIN_SWING_DOWN:
            out.append(f"  -> Rejected: swing_down={swing_down} < {cfg.MIN_SWING_DOWN} (need 5 consecutive bars below H high).")
            return out
        closes_below_low = _swing_down_closes_below_h_low(df, i, h_high, h_low, swing_down)
        if closes_below_low < cfg.MIN_CLOSES_BELOW_H_LOW:
            out.append(
                f"  -> Rejected: only {closes_below_low} bars in down leg have close < H low (need {cfg.MIN_CLOSES_BELOW_H_LOW}). "
                "H must be tip: at least 5 candles close below H's low in the down leg."
            )
            return out
        out.append(f"  swing_down={swing_down}, closes_below_H_low={closes_below_low}. (Would qualify; check if another bar in same zone is chosen as representative.)")
        return out

    out.append(f"[{symbol}] No bar on {h_date_str} qualified as H.")
    out.append("  H requires: Step 1 (high > max last 5, no higher in prev 20), swing_down >= 5, and >= 5 bars in down leg with close < H low.")
    return out
