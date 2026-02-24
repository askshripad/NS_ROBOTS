"""
Day-extreme backtest: hammer/doji at day low (buy at hammer high),
shooting star/doji at day high (sell at star low). Confirmation required;
entry only in bars after confirmation. One position at a time; close at 15:00 or SL/target.

Run: from Backtest/ns_ilt, python ns_ilt_backtest_day_extreme.py
Or: USE_DB=1 python ns_ilt_backtest_day_extreme.py
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, time as dt_time

import pandas as pd

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_SCRIPT_DIR)
PROJECT_ROOT = os.path.dirname(_ROOT)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from ns_ilt_backtest import (
    ALLOWED_TICKERS,
    BASE_BROKERAGE_ROUNDTRIP,
    BROKERAGE_PER_LAKH_ROUNDTRIP,
    INTERVAL_5M,
    MARKET_CLOSE_TIME,
    MIN_CANDLE_RANGE_PCT,
    ONE_TRADE_PER_SYMBOL_PER_DAY,
    STOCK_LIST_FILE,
    START_DATE,
    END_DATE,
    TRADE_AFTER_TIME,
    TRADE_BEFORE_TIME,
    INITIAL_CAPITAL,
    USE_DB,
    ist_tz,
    candle_meets_min_range,
    load_stock_list,
    step1_fetch_historical_and_current_price,
    step1_load_from_db,
    step2_standardize_only,
    _df_to_standard_5m,
    is_doji,
    is_hammer,
    is_shooting_star,
    init_angel,
    ANGEL_AVAILABLE,
    fyersModel,
)

# Number of candles to look for entry after confirmation (next 3)
ENTRY_LOOKAHEAD_BARS = 3
# Number of bars to check for confirmation after pattern: 1 = only next candle, 2 = next or next-to-next
CONFIRM_BARS = 1
# SL buffer: buy SL = pattern low - 0.1%, sell SL = pattern high + 0.1%
SL_BUFFER_PCT = 0.001
# When buying BELOW day open (09:15 open): require confirming close >= hammer_high + (this × pattern range).
# When selling ABOVE day open: require confirming close <= star_low - (this × pattern range).
# Only these "extreme vs open" cases use strong confirmation; else simple close > high / close < low.
# Set to 0 to disable (always use simple close above high / below low).
CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME = 0.5
# Debug: set to a ticker symbol (e.g. "CYIENT") to print per-bar debug for that symbol only; None = no debug
DEBUG_TICKER = None  # set to a ticker string (e.g. "CYIENT") to print per-bar debug for that symbol


def get_brokerage_roundtrip(entry: float, qty: int) -> float:
    notional = entry * qty
    return BASE_BROKERAGE_ROUNDTRIP + (notional / 100_000.0) * BROKERAGE_PER_LAKH_ROUNDTRIP


def _run_backtest_day_extreme(ticker: str, df: pd.DataFrame) -> tuple[list[dict], list[dict], list[dict]]:
    """
    Run backtest for one symbol using hammer/doji at day low (buy) and
    shooting star/doji at day high (sell). One position at a time.
    Returns (trades, pending_buys, pending_sells).
    """
    if df is None or df.empty or len(df) < 5:
        if DEBUG_TICKER and ticker == DEBUG_TICKER:
            print(f"[{DEBUG_TICKER}] Skip: df empty or len={len(df) if df is not None and not df.empty else 0} < 5")
        return [], [], []
    if DEBUG_TICKER and ticker == DEBUG_TICKER:
        print(f"[{DEBUG_TICKER}] Start: {len(df)} bars")

    market_close_time: dt_time | None = None
    if MARKET_CLOSE_TIME:
        market_close_time = datetime.strptime(MARKET_CLOSE_TIME, "%H:%M").time()
    trade_after_time: dt_time | None = None
    if TRADE_AFTER_TIME:
        trade_after_time = datetime.strptime(TRADE_AFTER_TIME, "%H:%M").time()
    trade_before_time: dt_time | None = None
    if TRADE_BEFORE_TIME:
        trade_before_time = datetime.strptime(TRADE_BEFORE_TIME, "%H:%M").time()

    day_start_idx = 0
    pending_buys: list[dict] = []
    pending_sells: list[dict] = []
    position: dict | None = None
    trades: list[dict] = []
    traded_dates: set = set()

    for i in range(len(df)):
        row = df.iloc[i]
        bar_ts = row.get("datetime") if "datetime" in row.index else row.name
        if not isinstance(bar_ts, pd.Timestamp) or pd.isna(bar_ts):
            if DEBUG_TICKER and ticker == DEBUG_TICKER:
                print(f"[{DEBUG_TICKER}] Bar i={i} skipped: invalid/NaT datetime")
            continue
        if bar_ts.tzinfo is None:
            bar_ts = bar_ts.tz_localize(ist_tz)
        else:
            bar_ts = bar_ts.tz_convert(ist_tz)
        bar_time = bar_ts.time()
        bar_date = bar_ts.date() if hasattr(bar_ts, "date") else pd.Timestamp(bar_ts).date()

        open_ = float(row["open"])
        high = float(row["high"])
        low = float(row["low"])
        cp = float(row["close"])

        if i > 0:
            prev_ts = df.iloc[i - 1].get("datetime") if "datetime" in df.columns else df.index[i - 1]
            if hasattr(prev_ts, "tz_localize"):
                if prev_ts.tzinfo is None:
                    prev_ts = prev_ts.tz_localize(ist_tz)
                else:
                    prev_ts = prev_ts.tz_convert(ist_tz)
            else:
                prev_ts = pd.Timestamp(prev_ts)
                if prev_ts.tzinfo is None:
                    prev_ts = prev_ts.tz_localize(ist_tz)
                else:
                    prev_ts = prev_ts.tz_convert(ist_tz)
            if prev_ts.date() != bar_date:
                day_start_idx = i
                pending_buys = []
                pending_sells = []

        day_slice = df.iloc[day_start_idx : i + 1]
        day_low_so_far = float(day_slice["low"].min())
        day_high_so_far = float(day_slice["high"].max())
        day_open = float(df.iloc[day_start_idx]["open"])  # 09:15 candle open for current day
        at_day_low = low <= day_low_so_far + 1e-6
        at_day_high = high >= day_high_so_far - 1e-6

        if DEBUG_TICKER and ticker == DEBUG_TICKER:
            ss = is_shooting_star(row)
            dj = is_doji(row)
            ham = is_hammer(row)
            min_rng = candle_meets_min_range(row, MIN_CANDLE_RANGE_PCT)
            time_str = bar_ts.strftime("%H:%M") if hasattr(bar_ts, "strftime") else str(bar_ts)
            print(f"[{DEBUG_TICKER}] Bar i={i} {time_str} O={row['open']} H={high} L={low} C={cp} | "
                  f"day_high={day_high_so_far:.2f} at_dh={at_day_high} | day_low={day_low_so_far:.2f} at_dl={at_day_low} | "
                  f"shoot_star={ss} doji={dj} hammer={ham} min_range_ok={min_rng}")

        # ----- Manage existing position (exit on SL / target / EOD) -----
        if position is not None:
            exit_price = None
            exit_reason = None
            if market_close_time is not None and bar_time >= market_close_time:
                exit_price = cp
                exit_reason = "EOD"
            else:
                if position["direction"] == "BUY":
                    if low <= position["sl"]:
                        exit_price = position["sl"]
                        exit_reason = "SL"
                    elif high >= position["target"]:
                        exit_price = position["target"]
                        exit_reason = "TARGET"
                else:
                    if high >= position["sl"]:
                        exit_price = position["sl"]
                        exit_reason = "SL"
                    elif low <= position["target"]:
                        exit_price = position["target"]
                        exit_reason = "TARGET"

            if exit_price is not None:
                if DEBUG_TICKER and ticker == DEBUG_TICKER:
                    print(f"[{DEBUG_TICKER}] EXIT {exit_reason} bar i={i} exit_price={exit_price}")
                qty = position["qty"]
                if position["direction"] == "BUY":
                    pnl = (exit_price - position["entry"]) * qty
                else:
                    pnl = (position["entry"] - exit_price) * qty
                brokerage = get_brokerage_roundtrip(position["entry"], qty)
                net_pnl = pnl - brokerage
                trades.append({
                    "Ticker": ticker,
                    "Direction": position["direction"],
                    "EntryTime": position["time"],
                    "ExitTime": row["datetime"],
                    "Entry": round(position["entry"], 2),
                    "Exit": round(exit_price, 2),
                    "SL": position["sl"],
                    "Target": position["target"],
                    "Qty": qty,
                    "GrossPnL": round(pnl, 2),
                    "Brokerage": round(brokerage, 2),
                    "PnL": round(net_pnl, 2),
                    "SignalType": position["signal_type"],
                    "Logic": position.get("logic"),
                    "Candlestick": position.get("candlestick"),
                    "ExitReason": exit_reason,
                })
                if ONE_TRADE_PER_SYMBOL_PER_DAY:
                    t = position["time"]
                    traded_dates.add(t.date() if hasattr(t, "date") else pd.Timestamp(t).date())
                position = None

        if position is not None:
            continue

        # ----- Confirm BUY: next or next-to-next candle must close above hammer high -----
        # If buying below day open (hammer_high < day_open), require close >= hammer_high + (factor × pattern range).
        for p in list(pending_buys):
            if p.get("confirmed"):
                continue
            pattern_bar = p["pattern_bar"]
            if pattern_bar + 1 <= i <= pattern_bar + CONFIRM_BARS:
                if p["h_high"] < day_open and CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME > 0:
                    min_close = p["h_high"] + CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME * p["h_range"]
                    confirm_ok = cp >= min_close
                else:
                    confirm_ok = cp > p["h_high"]
                if confirm_ok:
                    p["confirmed"] = True
                    p["entry_start_bar"] = i + 1
                    p["entry_until_bar"] = i + ENTRY_LOOKAHEAD_BARS
                    if DEBUG_TICKER and ticker == DEBUG_TICKER:
                        print(f"[{DEBUG_TICKER}] CONFIRM buy at bar i={i} (entry_start={i+1} entry_until={i+ENTRY_LOOKAHEAD_BARS})")
                    # Emit signal at confirmation candle close (for live algo beep at 09:35, not when price retraces)
                    entry_price = p["h_high"]
                    height = p["h_high"] - p["h_low"]
                    target = entry_price + (height * 2)
                    sl = round(p["h_low"] * (1 - SL_BUFFER_PCT), 2)
                    qty = max(1, int(INITIAL_CAPITAL / entry_price))
                    candlestick = p.get("candlestick", "hammer_or_doji")
                    pt = pd.Timestamp(p.get("pattern_time", row["datetime"]))
                    if pt.tzinfo is None:
                        pt = pt.tz_localize(ist_tz)
                    else:
                        pt = pt.tz_convert(ist_tz)
                    candlestick_str = f"{candlestick}@{pt.strftime('%H:%M')}"
                    trades.append({
                        "Ticker": ticker,
                        "Direction": "BUY",
                        "EntryTime": bar_ts,
                        "Entry": round(entry_price, 2),
                        "SL": sl,
                        "Target": round(target, 2),
                        "Qty": qty,
                        "Candlestick": candlestick_str,
                        "IsSignal": True,
                    })

        # ----- Confirm SELL: next or next-to-next candle must close below star low -----
        # If selling above day open (star_low > day_open), require close <= star_low - (factor × pattern range).
        for p in list(pending_sells):
            if p.get("confirmed"):
                continue
            pattern_bar = p["pattern_bar"]
            if pattern_bar + 1 <= i <= pattern_bar + CONFIRM_BARS:
                if p["s_low"] > day_open and CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME > 0:
                    max_close = p["s_low"] - CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME * p["s_range"]
                    confirm_ok = cp <= max_close
                else:
                    confirm_ok = cp < p["s_low"]
                if confirm_ok:
                    p["confirmed"] = True
                    p["entry_start_bar"] = i + 1
                    p["entry_until_bar"] = i + ENTRY_LOOKAHEAD_BARS
                    if DEBUG_TICKER and ticker == DEBUG_TICKER:
                        print(f"[{DEBUG_TICKER}] CONFIRM sell at bar i={i} (entry_start={i+1} entry_until={i+ENTRY_LOOKAHEAD_BARS})")
                    # Emit signal at confirmation candle close (for live algo beep at 09:35, not when price retraces)
                    entry_price = p["s_low"]
                    height = p["s_high"] - p["s_low"]
                    target = entry_price - (height * 2)
                    sl = round(p["s_high"] * (1 + SL_BUFFER_PCT), 2)
                    qty = max(1, int(INITIAL_CAPITAL / entry_price))
                    candlestick = p.get("candlestick", "shooting_star_or_doji")
                    pt = pd.Timestamp(p.get("pattern_time", row["datetime"]))
                    if pt.tzinfo is None:
                        pt = pt.tz_localize(ist_tz)
                    else:
                        pt = pt.tz_convert(ist_tz)
                    candlestick_str = f"{candlestick}@{pt.strftime('%H:%M')}"
                    trades.append({
                        "Ticker": ticker,
                        "Direction": "SELL",
                        "EntryTime": bar_ts,
                        "Entry": round(entry_price, 2),
                        "SL": sl,
                        "Target": round(target, 2),
                        "Qty": qty,
                        "Candlestick": candlestick_str,
                        "IsSignal": True,
                    })

        # ----- Try to enter BUY -----
        for p in list(pending_buys):
            if not p.get("confirmed"):
                continue
            if i < p.get("entry_start_bar", 0) or i > p.get("entry_until_bar", -1):
                continue
            if low <= p["h_high"]:
                entry_price = p["h_high"]
                height = p["h_high"] - p["h_low"]
                target = entry_price + (height * 2)
                sl = round(p["h_low"] * (1 - SL_BUFFER_PCT), 2)
                candlestick = p.get("candlestick", "hammer_or_doji")
                pt = pd.Timestamp(p.get("pattern_time", row["datetime"]))
                if pt.tzinfo is None:
                    pt = pt.tz_localize(ist_tz)
                else:
                    pt = pt.tz_convert(ist_tz)
                candlestick = f"{candlestick}@{pt.strftime('%H:%M')}"
                if trade_after_time is not None and bar_time < trade_after_time:
                    continue
                if trade_before_time is not None and bar_time >= trade_before_time:
                    continue
                if ONE_TRADE_PER_SYMBOL_PER_DAY and bar_date in traded_dates:
                    continue
                qty = max(1, int(INITIAL_CAPITAL / entry_price))
                position = {
                    "direction": "BUY",
                    "entry": entry_price,
                    "sl": sl,
                    "target": target,
                    "qty": qty,
                    "time": row["datetime"],
                    "signal_type": "DAY_LOW_HAMMER_DOJI",
                    "logic": f"Hammer/doji at day low, buy at hammer high {entry_price:.2f}, SL={sl:.2f}, target={target:.2f}",
                    "candlestick": candlestick,
                }
                if DEBUG_TICKER and ticker == DEBUG_TICKER:
                    print(f"[{DEBUG_TICKER}] ENTER BUY bar i={i} entry={entry_price} sl={sl} target={target}")
                pending_buys.remove(p)
                break

        # ----- Try to enter SELL -----
        if position is None:
            for p in list(pending_sells):
                if not p.get("confirmed"):
                    continue
                if i < p.get("entry_start_bar", 0) or i > p.get("entry_until_bar", -1):
                    continue
                if high >= p["s_low"]:
                    entry_price = p["s_low"]
                    height = p["s_high"] - p["s_low"]
                    target = entry_price - (height * 2)
                    sl = round(p["s_high"] * (1 + SL_BUFFER_PCT), 2)
                    candlestick = p.get("candlestick", "shooting_star_or_doji")
                    pt = pd.Timestamp(p.get("pattern_time", row["datetime"]))
                    if pt.tzinfo is None:
                        pt = pt.tz_localize(ist_tz)
                    else:
                        pt = pt.tz_convert(ist_tz)
                    candlestick = f"{candlestick}@{pt.strftime('%H:%M')}"
                    if trade_after_time is not None and bar_time < trade_after_time:
                        continue
                    if trade_before_time is not None and bar_time >= trade_before_time:
                        continue
                    if ONE_TRADE_PER_SYMBOL_PER_DAY and bar_date in traded_dates:
                        continue
                    qty = max(1, int(INITIAL_CAPITAL / entry_price))
                    position = {
                        "direction": "SELL",
                        "entry": entry_price,
                        "sl": sl,
                        "target": target,
                        "qty": qty,
                        "time": row["datetime"],
                        "signal_type": "DAY_HIGH_SHOOTING_STAR_DOJI",
                        "logic": f"Shooting star/doji at day high, sell at star low {entry_price:.2f}, SL={sl:.2f}, target={target:.2f}",
                        "candlestick": candlestick,
                    }
                    if DEBUG_TICKER and ticker == DEBUG_TICKER:
                        print(f"[{DEBUG_TICKER}] ENTER SELL bar i={i} entry={entry_price} sl={sl} target={target}")
                    pending_sells.remove(p)
                    break

        # ----- New pattern: hammer or doji at day low -----
        if at_day_low and (is_hammer(row) or is_doji(row)) and candle_meets_min_range(row, MIN_CANDLE_RANGE_PCT):
            candlestick = "hammer" if is_hammer(row) else "doji"
            if DEBUG_TICKER and ticker == DEBUG_TICKER:
                print(f"[{DEBUG_TICKER}] ADD pending_buy bar i={i} {candlestick} h_high={high} h_low={low}")
            pending_buys.append({
                "pattern_bar": i,
                "h_high": high,
                "h_low": low,
                "h_range": high - low,
                "confirmed": False,
                "candlestick": candlestick,
                "pattern_time": row["datetime"],
            })

        # ----- New pattern: shooting star or doji at day high -----
        if at_day_high and (is_shooting_star(row) or is_doji(row)) and candle_meets_min_range(row, MIN_CANDLE_RANGE_PCT):
            candlestick = "shooting_star" if is_shooting_star(row) else "doji"
            if DEBUG_TICKER and ticker == DEBUG_TICKER:
                print(f"[{DEBUG_TICKER}] ADD pending_sell bar i={i} {candlestick} s_high={high} s_low={low}")
            pending_sells.append({
                "pattern_bar": i,
                "s_high": high,
                "s_low": low,
                "s_range": high - low,
                "confirmed": False,
                "candlestick": candlestick,
                "pattern_time": row["datetime"],
            })

        pending_buys = [
            p for p in pending_buys
            if p.get("confirmed") and i <= p.get("entry_until_bar", -1)
            or not p.get("confirmed") and i <= p["pattern_bar"] + CONFIRM_BARS
        ]
        pending_sells = [
            p for p in pending_sells
            if p.get("confirmed") and i <= p.get("entry_until_bar", -1)
            or not p.get("confirmed") and i <= p["pattern_bar"] + CONFIRM_BARS
        ]

    # Close any open position at end of data (so trade is recorded)
    if position is not None and len(df) > 0:
        last_row = df.iloc[-1]
        exit_price = float(last_row["close"])
        qty = position["qty"]
        if position["direction"] == "BUY":
            pnl = (exit_price - position["entry"]) * qty
        else:
            pnl = (position["entry"] - exit_price) * qty
        brokerage = get_brokerage_roundtrip(position["entry"], qty)
        net_pnl = pnl - brokerage
        trades.append({
            "Ticker": ticker,
            "Direction": position["direction"],
            "EntryTime": position["time"],
            "ExitTime": last_row["datetime"],
            "Entry": round(position["entry"], 2),
            "Exit": round(exit_price, 2),
            "SL": position["sl"],
            "Target": position["target"],
            "Qty": qty,
            "GrossPnL": round(pnl, 2),
            "Brokerage": round(brokerage, 2),
            "PnL": round(net_pnl, 2),
            "SignalType": position["signal_type"],
            "Logic": position.get("logic"),
            "Candlestick": position.get("candlestick"),
            "ExitReason": "EOD",
        })
        if DEBUG_TICKER and ticker == DEBUG_TICKER:
            print(f"[{DEBUG_TICKER}] EXIT EOD (end of data) exit_price={exit_price}")

    if DEBUG_TICKER and ticker == DEBUG_TICKER:
        print(f"[{DEBUG_TICKER}] Done: {len(trades)} trades")
    return trades, pending_buys, pending_sells


def _norm_ts(ts) -> pd.Timestamp | None:
    """Normalize to timezone-aware IST for comparison. Returns None if ts is NaT/invalid."""
    t = pd.Timestamp(ts)
    if pd.isna(t):
        return None
    if t.tzinfo is None:
        t = t.tz_localize(ist_tz)
    else:
        t = t.tz_convert(ist_tz)
    return t  # type: ignore[return-value]


def check_last_bar_patterns_and_confirmation(
    ticker: str,
    df: pd.DataFrame,
    pending_buys: list[dict],
    pending_sells: list[dict],
) -> tuple[list[dict], list[dict], list[dict]]:
    """
    Check only the last bar: (1) if it is a new pattern, add to pending;
    (2) if it confirms any pending pattern, emit signal(s).
    Returns (signals, new_pending_buys, new_pending_sells).
    Used by live algo to beep immediately when confirmation candle appears.
    """
    if df is None or df.empty or len(df) < 2:
        return [], pending_buys, pending_sells

    last_i = len(df) - 1
    row = df.iloc[last_i]
    bar_ts = row.get("datetime") if "datetime" in row.index else row.name
    if not isinstance(bar_ts, pd.Timestamp) or pd.isna(bar_ts):
        return [], pending_buys, pending_sells
    if bar_ts.tzinfo is None:
        bar_ts = bar_ts.tz_localize(ist_tz)
    else:
        bar_ts = bar_ts.tz_convert(ist_tz)

    open_ = float(row["open"])
    high = float(row["high"])
    low = float(row["low"])
    cp = float(row["close"])

    # Day stats from full df (same day assumed)
    day_slice = df
    day_low_so_far = float(day_slice["low"].min())  # type: ignore[arg-type]
    day_high_so_far = float(day_slice["high"].max())  # type: ignore[arg-type]
    day_open = float(df.iloc[0]["open"])
    at_day_low = low <= day_low_so_far + 1e-6
    at_day_high = high >= day_high_so_far - 1e-6

    def find_pattern_index(p: dict, key: str) -> int | None:
        """Return df index of pattern bar from pattern_time; key is 'pattern_time'."""
        pt = p.get(key)
        if pt is None:
            return None
        pt = _norm_ts(pt)
        if pt is None:
            return None
        for idx in range(len(df)):
            rts = df.iloc[idx].get("datetime") if "datetime" in df.columns else df.index[idx]
            if pd.isna(rts):
                continue
            rts_n = _norm_ts(rts)
            if rts_n is not None and abs((rts_n - pt).total_seconds()) < 60:
                return idx
        return None

    signals: list[dict] = []
    new_pending_buys = list(pending_buys)
    new_pending_sells = list(pending_sells)

    # ----- (2) Confirmation: is last bar the confirmation bar for any pending? -----
    for p in list(new_pending_buys):
        if p.get("confirmed"):
            continue
        pi = find_pattern_index(p, "pattern_time")
        if pi is None:
            continue
        if not (pi + 1 <= last_i <= pi + CONFIRM_BARS):
            continue
        if p["h_high"] < day_open and CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME > 0:
            min_close = p["h_high"] + CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME * p["h_range"]
            confirm_ok = cp >= min_close
        else:
            confirm_ok = cp > p["h_high"]
        if confirm_ok:
            p["confirmed"] = True
            entry_price = p["h_high"]
            height = p["h_high"] - p["h_low"]
            target = entry_price + (height * 2)
            sl = round(p["h_low"] * (1 - SL_BUFFER_PCT), 2)
            qty = max(1, int(INITIAL_CAPITAL / entry_price))
            candlestick = p.get("candlestick", "hammer_or_doji")
            pt = pd.Timestamp(p.get("pattern_time", bar_ts))
            if pt.tzinfo is None:
                pt = pt.tz_localize(ist_tz)
            else:
                pt = pt.tz_convert(ist_tz)
            candlestick_str = f"{candlestick}@{pt.strftime('%H:%M')}"
            signals.append({
                "Ticker": ticker,
                "Direction": "BUY",
                "EntryTime": bar_ts,
                "Entry": round(entry_price, 2),
                "SL": sl,
                "Target": round(target, 2),
                "Qty": qty,
                "Candlestick": candlestick_str,
                "IsSignal": True,
            })

    for p in list(new_pending_sells):
        if p.get("confirmed"):
            continue
        pi = find_pattern_index(p, "pattern_time")
        if pi is None:
            continue
        if not (pi + 1 <= last_i <= pi + CONFIRM_BARS):
            continue
        if p["s_low"] > day_open and CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME > 0:
            max_close = p["s_low"] - CONFIRM_CLOSE_BEYOND_RANGE_WHEN_EXTREME * p["s_range"]
            confirm_ok = cp <= max_close
        else:
            confirm_ok = cp < p["s_low"]
        if confirm_ok:
            p["confirmed"] = True
            entry_price = p["s_low"]
            height = p["s_high"] - p["s_low"]
            target = entry_price - (height * 2)
            sl = round(p["s_high"] * (1 + SL_BUFFER_PCT), 2)
            qty = max(1, int(INITIAL_CAPITAL / entry_price))
            candlestick = p.get("candlestick", "shooting_star_or_doji")
            pt = pd.Timestamp(p.get("pattern_time", bar_ts))
            if pt.tzinfo is None:
                pt = pt.tz_localize(ist_tz)
            else:
                pt = pt.tz_convert(ist_tz)
            candlestick_str = f"{candlestick}@{pt.strftime('%H:%M')}"
            signals.append({
                "Ticker": ticker,
                "Direction": "SELL",
                "EntryTime": bar_ts,
                "Entry": round(entry_price, 2),
                "SL": sl,
                "Target": round(target, 2),
                "Qty": qty,
                "Candlestick": candlestick_str,
                "IsSignal": True,
            })

    # ----- (1) New pattern: is last bar a pattern? Add to queue (skip if already in queue). -----
    def _already_in_queue(plist: list[dict], bar_time: pd.Timestamp) -> bool:
        """True if this bar is already in the pending list (same pattern candle, avoid duplicate across polls)."""
        bt = _norm_ts(bar_time)
        if bt is None:
            return False
        for p in plist:
            pt = _norm_ts(p.get("pattern_time"))
            if pt is not None and abs((pt - bt).total_seconds()) < 60:
                return True
        return False

    if at_day_low and (is_hammer(row) or is_doji(row)) and candle_meets_min_range(row, MIN_CANDLE_RANGE_PCT):
        if not _already_in_queue(new_pending_buys, bar_ts):
            candlestick = "hammer" if is_hammer(row) else "doji"
            new_pending_buys.append({
                "pattern_bar": last_i,
                "h_high": high,
                "h_low": low,
                "h_range": high - low,
                "confirmed": False,
                "candlestick": candlestick,
                "pattern_time": bar_ts,
            })
    if at_day_high and (is_shooting_star(row) or is_doji(row)) and candle_meets_min_range(row, MIN_CANDLE_RANGE_PCT):
        if not _already_in_queue(new_pending_sells, bar_ts):
            candlestick = "shooting_star" if is_shooting_star(row) else "doji"
            new_pending_sells.append({
                "pattern_bar": last_i,
                "s_high": high,
                "s_low": low,
                "s_range": high - low,
                "confirmed": False,
                "candlestick": candlestick,
                "pattern_time": bar_ts,
            })

    # Prune: drop confirmed (already emitted signal); keep only unconfirmed within CONFIRM_BARS window
    new_pending_buys = [
        p for p in new_pending_buys
        if not p.get("confirmed") and last_i <= p.get("pattern_bar", last_i) + CONFIRM_BARS
    ]
    new_pending_sells = [
        p for p in new_pending_sells
        if not p.get("confirmed") and last_i <= p.get("pattern_bar", last_i) + CONFIRM_BARS
    ]
    return signals, new_pending_buys, new_pending_sells


def step7_run_backtest_day_extreme(step2_results: dict) -> tuple[list[dict], dict]:
    """
    Run day-extreme backtest for all symbols.
    Returns (all_trades, pending_by_ticker) where pending_by_ticker[ticker] = {"buys": [...], "sells": [...]}.
    """
    all_trades: list[dict] = []
    pending_by_ticker: dict[str, dict] = {}
    for ticker, r in step2_results.items():
        if ALLOWED_TICKERS is not None and ticker not in ALLOWED_TICKERS:
            if DEBUG_TICKER and ticker == DEBUG_TICKER:
                print(f"[{DEBUG_TICKER}] Skip: not in ALLOWED_TICKERS")
            continue
        df = r.get("df")
        if df is None or df.empty:
            if DEBUG_TICKER and ticker == DEBUG_TICKER:
                print(f"[{DEBUG_TICKER}] Skip: no df or df empty")
            continue
        trades, pending_buys, pending_sells = _run_backtest_day_extreme(ticker, df)
        all_trades.extend(trades)
        pending_by_ticker[ticker] = {"buys": pending_buys, "sells": pending_sells}
    return all_trades, pending_by_ticker


def _strip_tz_for_excel(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[col]):
            ser = out[col]
            if hasattr(ser.dtype, "tz") and getattr(ser.dtype, "tz", None) is not None:
                out[col] = ser.apply(
                    lambda t: t.replace(tzinfo=None) if pd.notna(t) and getattr(t, "tzinfo", None) else t
                )
    return out


def main() -> None:
    tickers = load_stock_list(STOCK_LIST_FILE)
    print(f"Day-extreme backtest | symbols={len(tickers)} | {START_DATE} to {END_DATE} | USE_DB={USE_DB}")
    if USE_DB:
        results = step1_load_from_db(tickers, START_DATE, END_DATE, INTERVAL_5M)
    else:
        broker = (os.getenv("BROKER") or "fyers").strip().lower()
        if broker == "angel" and not ANGEL_AVAILABLE:
            raise RuntimeError("Angel One not available")
        if broker == "angel":
            api_client = init_angel()
        else:
            if fyersModel is None:
                raise RuntimeError("Fyers not available")
            cid = os.getenv("CLIENT_ID") or os.getenv("FYERS_CLIENT_ID")
            tok = os.getenv("ACCESS_TOKEN") or os.getenv("FYERS_ACCESS_TOKEN")
            if not cid or not tok:
                raise ValueError("Set CLIENT_ID and ACCESS_TOKEN for Fyers")
            api_client = fyersModel.FyersModel(client_id=cid, token=tok, log_path=os.path.join(_ROOT, "logs"))
        results = step1_fetch_historical_and_current_price(broker, api_client, tickers, START_DATE, END_DATE, INTERVAL_5M)
    results = step2_standardize_only(results)
    trades, _ = step7_run_backtest_day_extreme(results)
    # Excel and PnL: only closed trades (exclude confirmation signals with IsSignal=True)
    closed_trades = [t for t in trades if t.get("ExitTime") is not None]
    trades_df = pd.DataFrame(closed_trades)
    if trades_df.empty:
        print("No trades.")
    else:
        total_pnl = trades_df["PnL"].sum()
        print(f"Total trades: {len(trades_df)} | Total PnL: {total_pnl:.2f}")
        out_dir = _SCRIPT_DIR
        ts = datetime.now().strftime("%d%b%y_%H%M").capitalize()
        xlsx_path = os.path.join(out_dir, f"ns_ilt_day_extreme_trades_{ts}.xlsx")
        try:
            df_excel = _strip_tz_for_excel(trades_df)
            summary = pd.DataFrame([
                {"Metric": "Total trades", "Value": len(trades_df)},
                {"Metric": "Total PnL (net)", "Value": round(total_pnl, 2)},
            ])
            with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
                df_excel.to_excel(writer, sheet_name="Trades", index=False)
                summary.to_excel(writer, sheet_name="Summary", index=False)
            print(f"Report: {xlsx_path}")
        except Exception as exc:
            print(f"Error writing Excel: {exc}")
    print("Done.")


if __name__ == "__main__":
    main()
