"""
Live algo: day-extreme strategy using today's data.
Reuses Backtest/ns_ilt (step1, step2, step7). Places bracket order or dry run.
Run from project root: python -m bots.ns_ilt.live_algo [--wait-for-db]

  Runs in a loop every POLL_INTERVAL_SECONDS until 15:30 IST. Once an order is placed for a (ticker, date, direction),
  that symbol is not placed again for the rest of the day (state in bots/ns_ilt/state/placed_YYYY-MM-DD.json).

  --wait-for-db   When USE_DB=1, wait until SQLite has today's data for all symbols (up to last closed bar) then run.

  Beep timing: Confirmation is when the confirmation candle (e.g. 09:45) is in the data. For beep ~09:50–10:05:
  - Pipeline must write that bar to the DB soon after it closes (e.g. intraday pipeline at 10:00:01 for 15m).
  - POLL_INTERVAL_SECONDS=60 so we check every 1 min and see the new bar on the next poll after the pipeline writes.
  - Interval is read from Backtest/ns_ilt/ns_ilt_backtest.py INTERVAL_5M (may be "15m"); range_end is interval-aware.

Config (in-file defaults; env overrides when set):
  DRY_RUN_DEFAULT, BROKER_DEFAULT; env DRY_RUN, USE_DB=1, BROKER.
"""

from __future__ import annotations

import json
import os
import sys
import time as _time_module
from datetime import datetime, time as dt_time
from zoneinfo import ZoneInfo

import pandas as pd

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_BOTS_ROOT = os.path.dirname(_SCRIPT_DIR)
_PROJECT_ROOT = os.path.dirname(_BOTS_ROOT)
_BACKTEST_NS_ILT = os.path.join(_PROJECT_ROOT, "Backtest", "ns_ilt")  # ns_ilt_backtest*.py live here

for _p in (_PROJECT_ROOT, _BACKTEST_NS_ILT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Load .env before imports that read env
_env_path = os.path.join(_PROJECT_ROOT, ".env")
if os.path.isfile(_env_path):
    try:
        from dotenv import load_dotenv
        load_dotenv(_env_path)
    except ImportError:
        pass

IST = ZoneInfo("Asia/Kolkata")

# --- Algo config: defaults for this algo (env DRY_RUN / BROKER override when set) ---
# Use so different algos can default to live vs dry run (e.g. this one: dry run for testing)
DRY_RUN_DEFAULT = True   # True = log only; set False for live orders
BROKER_DEFAULT = "fyers"  # fyers | angel
# Poll interval (seconds). Shorter = faster detection after pipeline writes.
# Override with env POLL_INTERVAL_SECONDS (e.g. 30). If beep is late, use 30 so we check every 30s.
_default_poll = 30
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", str(_default_poll)).strip() or _default_poll)
if POLL_INTERVAL_SECONDS < 15:
    POLL_INTERVAL_SECONDS = 15
# Use current (incomplete) bar once we're this many minutes into it — so 09:30 bar triggers at 09:33.
USE_CURRENT_BAR_AFTER_MINUTES = 3


def _today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _last_closed_5m_bar_ist(today: str) -> str | None:
    """
    Return range_end (ISO) for the last closed 5m bar for today (IST).
    E.g. at 10:17 -> today T10:15:00+05:30; before 09:15 -> None; after 15:30 -> today T15:25:00+05:30.
    """
    now = datetime.now(IST)
    t = now.time()
    if t < dt_time(9, 15):
        return None
    if t >= dt_time(15, 30):
        return f"{today}T15:25:00+05:30"
    # Minutes since 09:15, floor to 5m
    since_0915 = (t.hour * 60 + t.minute) - (9 * 60 + 15)
    bar_idx = max(0, (since_0915 // 5) - 1)  # last closed: one bar before current
    if bar_idx < 0:
        return f"{today}T09:15:00+05:30"
    total_min = 9 * 60 + 15 + bar_idx * 5
    h, m = total_min // 60, total_min % 60
    return f"{today}T{h:02d}:{m:02d}:00+05:30"


def _effective_last_5m_bar_ist(today: str) -> str | None:
    """
    Like _last_closed_5m_bar_ist but includes the current 5m bar once we're USE_CURRENT_BAR_AFTER_MINUTES
    into it, so e.g. 09:30 bar is available at 09:33 instead of 09:35.
    """
    closed = _last_closed_5m_bar_ist(today)
    if closed is None:
        return None
    now = datetime.now(IST)
    t = now.time()
    if t >= dt_time(15, 30):
        return closed
    since_0915 = (t.hour * 60 + t.minute) - (9 * 60 + 15)
    current_bar_idx = since_0915 // 5
    minutes_into_current = since_0915 % 5
    if minutes_into_current >= USE_CURRENT_BAR_AFTER_MINUTES and current_bar_idx >= 0:
        total_min = 9 * 60 + 15 + (current_bar_idx + 1) * 5
        h, m = total_min // 60, total_min % 60
        return f"{today}T{h:02d}:{m:02d}:00+05:30"
    return closed


def _last_closed_15m_bar_ist(today: str) -> str | None:
    """Return range_end (ISO) for the last closed 15m bar. E.g. at 10:00 -> 09:45 bar closed, return 10:00 (end of bar)."""
    now = datetime.now(IST)
    t = now.time()
    if t < dt_time(9, 15):
        return None
    if t >= dt_time(15, 30):
        return f"{today}T15:15:00+05:30"
    since_0915 = (t.hour * 60 + t.minute) - (9 * 60 + 15)
    bar_idx = max(0, (since_0915 // 15) - 1)
    if bar_idx < 0:
        return f"{today}T09:15:00+05:30"
    total_min = 9 * 60 + 15 + (bar_idx + 1) * 15
    h, m = total_min // 60, total_min % 60
    return f"{today}T{h:02d}:{m:02d}:00+05:30"


def _effective_last_bar_ist(today: str, interval: str) -> str | None:
    """
    Effective range_end for loading data: last closed bar, or current bar if we're USE_CURRENT_BAR_AFTER_MINUTES into it.
    interval: "5m" or "15m" (must match what step1_load_from_db uses).
    """
    if interval == "15m":
        closed = _last_closed_15m_bar_ist(today)
        if closed is None:
            return None
        now = datetime.now(IST)
        t = now.time()
        if t >= dt_time(15, 30):
            return closed
        since_0915 = (t.hour * 60 + t.minute) - (9 * 60 + 15)
        current_bar_idx = since_0915 // 15
        minutes_into_current = since_0915 % 15
        if minutes_into_current >= USE_CURRENT_BAR_AFTER_MINUTES and current_bar_idx >= 0:
            total_min = 9 * 60 + 15 + (current_bar_idx + 1) * 15
            h, m = total_min // 60, total_min % 60
            return f"{today}T{h:02d}:{m:02d}:00+05:30"
        return closed
    return _effective_last_5m_bar_ist(today)


def _wait_for_db_ready(tickers: list[str], today: str, interval: str, poll_seconds: int = 30) -> None:
    """
    Block until SQLite has today's data up to the last closed bar for all tickers.
    interval: "5m" or "15m" — must match pipeline and step1_load_from_db.
    """
    from data.pipeline import db
    range_start = f"{today}T09:15:00+05:30"
    waited = 0
    while True:
        range_end = _effective_last_bar_ist(today, interval)
        if range_end is None:
            print("Before 09:15 IST; running with existing data.")
            return
        missing_by_symbol: list[tuple[str, int]] = []
        for sym in tickers:
            missing = db.missing_bars_in_range(sym, interval, range_start, range_end, include_weekends=False)
            if missing:
                missing_by_symbol.append((sym, len(missing)))
        if not missing_by_symbol:
            if waited > 0:
                print(f"DB ready for {range_end} (waited {waited}s).")
            return
        print(f"Waiting for DB: {len(missing_by_symbol)} symbols missing bars (e.g. {missing_by_symbol[:3]}). Poll in {poll_seconds}s...")
        _time_module.sleep(poll_seconds)
        waited += poll_seconds


def _placed_state_path(today: str) -> str:
    """Path to today's placed-orders state: bots/ns_ilt/state/placed_YYYY-MM-DD.json"""
    state_dir = os.path.join(_SCRIPT_DIR, "state")
    os.makedirs(state_dir, exist_ok=True)
    return os.path.join(state_dir, f"placed_{today}.json")


def _load_placed_today(today: str) -> set[tuple[str, str, str]]:
    """Load set of (ticker, entry_date, direction) already placed today (so we don't re-place)."""
    path = _placed_state_path(today)
    if not os.path.isfile(path):
        return set()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {tuple(x) for x in data}  # list of [ticker, ed, direction]
    except Exception:
        return set()


def _save_placed_today(today: str, placed: set[tuple[str, str, str]]) -> None:
    """Persist placed set for today."""
    path = _placed_state_path(today)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump([list(k) for k in placed], f, indent=0)
    except Exception as exc:
        print(f"Warning: could not save placed state: {exc}")


def _alerted_state_path(today: str) -> str:
    """Path to today's alerted (beep/print already done): bots/ns_ilt/state/alerted_YYYY-MM-DD.json"""
    state_dir = os.path.join(_SCRIPT_DIR, "state")
    os.makedirs(state_dir, exist_ok=True)
    return os.path.join(state_dir, f"alerted_{today}.json")


def _load_alerted_today(today: str) -> set[tuple[str, str, str]]:
    """Load set of (ticker, entry_date, direction) we already beeped/printed for today."""
    path = _alerted_state_path(today)
    if not os.path.isfile(path):
        return set()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {tuple(x) for x in data}
    except Exception:
        return set()


def _save_alerted_today(today: str, alerted: set[tuple[str, str, str]]) -> None:
    """Persist alerted set for today."""
    path = _alerted_state_path(today)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump([list(k) for k in alerted], f, indent=0)
    except Exception as exc:
        print(f"Warning: could not save alerted state: {exc}")


def _monthly_report_path(month_yyyy_mm: str) -> str:
    """Path to monthly live report: bots/ns_ilt/reports/ns_ilt_day_extreme_live_YYYY-MM.xlsx"""
    reports_dir = os.path.join(_SCRIPT_DIR, "reports")
    os.makedirs(reports_dir, exist_ok=True)
    return os.path.join(reports_dir, f"ns_ilt_day_extreme_live_{month_yyyy_mm}.xlsx")


def _strip_tz_for_excel(df: pd.DataFrame) -> pd.DataFrame:
    """Make datetime columns timezone-naive for Excel (same as ns_ilt_backtest_day_extreme)."""
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[col]):
            ser = out[col]
            if hasattr(ser.dtype, "tz") and ser.dtype.tz is not None:
                out[col] = ser.apply(
                    lambda t: t.replace(tzinfo=None) if pd.notna(t) and getattr(t, "tzinfo", None) else t
                )
    return out


def _write_monthly_report(trades: list[dict], month_yyyy_mm: str) -> None:
    """
    Write or append to monthly XLSX (same format as ns_ilt_backtest_day_extreme).
    If file exists for that month, append new trades and refresh Summary; else create new.
    """
    if not trades:
        return
    path = _monthly_report_path(month_yyyy_mm)
    trades_df = pd.DataFrame(trades)
    trades_df = _strip_tz_for_excel(trades_df)

    if os.path.isfile(path):
        try:
            existing = pd.read_excel(path, sheet_name="Trades")
            combined = pd.concat([existing, trades_df], ignore_index=True)
            # Deduplicate by (Ticker, EntryTime, Direction), keep last
            combined = combined.drop_duplicates(
                subset=["Ticker", "EntryTime", "Direction"], keep="last"
            ).reset_index(drop=True)
        except Exception:
            combined = trades_df
    else:
        combined = trades_df

    profitable = int((combined["PnL"] > 0).sum())
    loss_trades = int((combined["PnL"] < 0).sum())
    total_pnl = combined["PnL"].sum()
    summary_df = pd.DataFrame([
        {"Metric": "Total trades", "Value": len(combined)},
        {"Metric": "Profitable trades", "Value": profitable},
        {"Metric": "Loss trades", "Value": loss_trades},
        {"Metric": "Total PnL (net)", "Value": round(total_pnl, 2)},
        {"Metric": "Note", "Value": "Simulated from candles (backtest logic); not live fill prices/times"},
    ])
    try:
        with pd.ExcelWriter(path, engine="openpyxl") as writer:
            combined.to_excel(writer, sheet_name="Trades", index=False)
            summary_df.to_excel(writer, sheet_name="Summary", index=False)
        print(f"Monthly report: {path}")
    except Exception as exc:
        print(f"Error writing monthly report: {exc}")


def main() -> None:
    # Env overrides algo defaults when set; otherwise use DRY_RUN_DEFAULT / BROKER_DEFAULT
    _dr = os.getenv("DRY_RUN", "").strip().lower()
    if _dr in ("1", "true", "yes"):
        dry_run = True
    elif _dr in ("0", "false", "no"):
        dry_run = False
    else:
        dry_run = DRY_RUN_DEFAULT
    use_db = os.getenv("USE_DB", "1").strip().lower() in ("1", "true", "yes")
    broker = (os.getenv("BROKER") or BROKER_DEFAULT).strip().lower()

    # Import after path and env so backtest sees correct USE_DB etc.
    from ns_ilt_backtest import (
        INITIAL_CAPITAL,
        INTERVAL_5M,
        MARKET_CLOSE_TIME,
        STOCK_LIST_FILE,
        TRADE_AFTER_TIME,
        TRADE_BEFORE_TIME,
        load_stock_list,
        step1_fetch_historical_and_current_price,
        step1_load_from_db,
        step2_standardize_only,
        init_angel,
        ANGEL_AVAILABLE,
        fyersModel,
    )
    from ns_ilt_backtest_day_extreme import (
        check_last_bar_patterns_and_confirmation,
        step7_run_backtest_day_extreme,
    )
    from bots.order import place_bracket_order, set_broker_clients

    today = _today_ist()
    tickers = load_stock_list(STOCK_LIST_FILE)
    wait_for_db = "--wait-for-db" in sys.argv
    if wait_for_db and not use_db:
        wait_for_db = False
    print(f"Live algo (day-extreme) | date={today} | symbols={len(tickers)} | DRY_RUN={dry_run} | USE_DB={use_db} | BROKER={broker} | wait_for_db={wait_for_db} | poll={POLL_INTERVAL_SECONDS}s")
    print()

    # Loop end time: stop checking after 15:30 IST (no new 5m bars after that)
    LOOP_END_TIME = "15:30"  # IST
    loop_end_time = datetime.strptime(LOOP_END_TIME, "%H:%M").time()

    api_client = None
    if broker not in ("fyers", "angel"):
        raise ValueError("BROKER must be fyers or angel")
    if not dry_run:
        if broker == "angel":
            if not ANGEL_AVAILABLE:
                raise RuntimeError("Angel not available")
            api_client = init_angel()
        else:
            if fyersModel is None:
                raise RuntimeError("Fyers not available")
            cid = os.getenv("CLIENT_ID") or os.getenv("FYERS_CLIENT_ID")
            tok = os.getenv("ACCESS_TOKEN") or os.getenv("FYERS_ACCESS_TOKEN")
            if not cid or not tok:
                raise ValueError("Set CLIENT_ID and ACCESS_TOKEN for Fyers")
            api_client = fyersModel.FyersModel(client_id=cid, token=tok, log_path=os.path.join(_PROJECT_ROOT, "Backtest", "logs"))
        set_broker_clients(broker, angel_client=api_client if broker == "angel" else None, fyers_client=api_client if broker == "fyers" else None)
    else:
        set_broker_clients(broker)

    first_iter = True
    shown_startup_signals = False
    # Pattern queue per symbol: at each poll check (1) if current candle is a pattern → add to queue,
    # (2) if current candle confirms any pending → beep immediately. No full step7 run after first poll.
    prev_bar_count: dict[str, int] = {}
    prev_trades: list[dict] = []
    pending_by_ticker: dict[str, dict] = {}  # ticker -> {"buys": [...], "sells": [...]}
    while True:
        now_ist = datetime.now(IST).time()
        if now_ist >= loop_end_time:
            print(f"At or past {LOOP_END_TIME} IST; stopping loop.")
            break
        if first_iter and wait_for_db:
            _wait_for_db_ready(tickers, today, INTERVAL_5M)
        first_iter = False

        check_at = datetime.now(IST).strftime("%H:%M")
        # Use interval-aware range so 15m confirmation bar (e.g. 09:45) is requested as soon as it's closed (10:00)
        effective_range_end = _effective_last_bar_ist(today, INTERVAL_5M)
        if use_db:
            results = step1_load_from_db(tickers, today, today, INTERVAL_5M, range_end_override=effective_range_end)
        else:
            results = step1_fetch_historical_and_current_price(broker, api_client, tickers, today, today, INTERVAL_5M)

        results = step2_standardize_only(results)
        # Log when we checked and what data we got
        _r0 = next((r for r in results.values() if r and r.get("from") and r.get("to")), None)
        if _r0:
            req = (effective_range_end or "")[:19].replace("T", " ")
            print(f"Check at {check_at} | Data: {_r0.get('from')} to {_r0.get('to')}  (requested up to {req})")
        bar_count = {s: (len(df) if (df := r.get("df")) is not None else 0) for s, r in results.items()}
        symbols_with_new_data = [s for s in results if bar_count.get(s, 0) > prev_bar_count.get(s, 0)]

        if not prev_trades:
            # First poll: full step7 to get all trades and init pending queue per symbol
            trades, pending_by_ticker = step7_run_backtest_day_extreme(results)
        elif symbols_with_new_data:
            # Later polls: only check last bar for new patterns and confirmation (beep immediately when confirmed)
            new_signals: list[dict] = []
            for s in symbols_with_new_data:
                df = results.get(s, {}).get("df")
                if df is None or df.empty:
                    continue
                pb = pending_by_ticker.get(s, {}).get("buys", [])
                ps = pending_by_ticker.get(s, {}).get("sells", [])
                signals, new_pb, new_ps = check_last_bar_patterns_and_confirmation(s, df, pb, ps)
                new_signals.extend(signals)
                pending_by_ticker[s] = {"buys": new_pb, "sells": new_ps}
            # Merge: keep prev_trades but add new signals (same ticker may have multiple signals over the day)
            trades = list(prev_trades)
            for t in new_signals:
                trades.append(t)
        else:
            trades = prev_trades
        prev_bar_count = bar_count
        prev_trades = trades

        # Only confirmation signals (emitted when confirmation candle closes above/below); ignore closed-trade records
        signal_trades = [t for t in trades if t.get("IsSignal") is True]
        alerted = _load_alerted_today(today)

        # First run only: show existing confirmation signals today so user gets an idea
        if not shown_startup_signals:
            shown_startup_signals = True
            print()
            print("=" * 60)
            print("EXISTING CONFIRMATION SIGNALS TODAY (at startup)")
            print("=" * 60)
            if not signal_trades:
                print("  (none so far)")
            else:
                for t in signal_trades:
                    entry_ts = t.get("EntryTime")
                    et_str = str(entry_ts)[:16] if entry_ts is not None else "-"
                    print(f"  {t.get('Ticker')} {t.get('Direction')}  Entry={t.get('Entry')}  SL={t.get('SL')}  Target={t.get('Target')}  Qty={t.get('Qty')}  EntryTime={et_str}  {t.get('Candlestick', '')}")
            print("=" * 60)
            print()
        # Keys we already beeped/printed for — only alert for fresh new signals
        def _signal_key(t: dict) -> tuple[str, str, str] | None:
            ticker = t.get("Ticker")
            direction = t.get("Direction")
            entry_time = t.get("EntryTime")
            if not all([ticker, direction, entry_time]):
                return None
            try:
                ed = entry_time.date().isoformat() if hasattr(entry_time, "date") else str(entry_time)[:10]
            except Exception:
                ed = str(entry_time)[:10]
            return (ticker, ed, direction)
        new_signals = [t for t in signal_trades if _signal_key(t) not in alerted]

        now_hhmm = datetime.now(IST).strftime("%H:%M")
        if not new_signals:
            if POLL_INTERVAL_SECONDS >= 60:
                _next = f"{POLL_INTERVAL_SECONDS // 60} min"
            else:
                _next = f"{POLL_INTERVAL_SECONDS}s"
            if not signal_trades:
                print(f"Checked at {now_hhmm} — no confirmation yet. Next check in {_next}.")
            else:
                print(f"Checked at {now_hhmm} — no new confirmation (already alerted). Next check in {_next}.")
            _time_module.sleep(POLL_INTERVAL_SECONDS)
            continue

        # Fresh confirmation candle(s) — beep and print once per new signal
        print(f"\nConfirmation detected at {now_hhmm} (IST)")
        _beep_played = False
        try:
            import winsound
            for _ in range(3):
                winsound.Beep(880, 200)
                _time_module.sleep(0.15)
            _beep_played = True
        except Exception:
            try:
                for _ in range(3):
                    sys.stdout.write("\a")
                    sys.stdout.flush()
                    _time_module.sleep(0.15)
                _beep_played = True
            except Exception:
                pass
        if _beep_played:
            print(">>> BEEP — confirmation signal(s) <<<")
        else:
            print(">>> CONFIRMATION SIGNAL(S) (beep unavailable) <<<")
        print()
        print("=" * 60)
        print("CONFIRMED SIGNAL(S) — entry details")
        print(now_hhmm)
        print("=" * 60)
        for t in new_signals:
            entry_ts = t.get("EntryTime")
            et_str = str(entry_ts)[:16] if entry_ts is not None else "-"
            print(f"  {t.get('Ticker')} {t.get('Direction')}  Entry={t.get('Entry')}  SL={t.get('SL')}  Target={t.get('Target')}  Qty={t.get('Qty')}  EntryTime={et_str}  {t.get('Candlestick', '')}")
        print("=" * 60)
        print()

        for t in new_signals:
            k = _signal_key(t)
            if k is not None:
                alerted.add(k)
        _save_alerted_today(today, alerted)

        # Monthly report: append only new signals (no duplicate lines)
        month_yyyy_mm = datetime.now(IST).strftime("%Y-%m")
        _write_monthly_report(new_signals, month_yyyy_mm)
        print(f"Monthly report updated: {_monthly_report_path(month_yyyy_mm)}")

        # No new orders at or after TRADE_BEFORE_TIME (e.g. 14:30 IST)
        now_ist = datetime.now(IST).time()
        trade_before_time: dt_time | None = None
        if TRADE_BEFORE_TIME:
            try:
                trade_before_time = datetime.strptime(TRADE_BEFORE_TIME, "%H:%M").time()
            except ValueError:
                pass
        skip_all_orders = False
        if trade_before_time is not None and now_ist >= trade_before_time:
            print(f"Past TRADE_BEFORE_TIME ({TRADE_BEFORE_TIME} IST); skipping order placement.")
            skip_all_orders = True

        def _entry_time_as_time(et: object) -> dt_time | None:
            """Get time-of-day from EntryTime for comparison with TRADE_BEFORE_TIME."""
            if et is None:
                return None
            try:
                ts = pd.Timestamp(et)
                if pd.isna(ts):
                    return None
                if hasattr(ts, "tz_localize") and ts.tzinfo is None:
                    ts = ts.tz_localize(IST)
                elif hasattr(ts, "tz_convert") and ts.tzinfo is not None:
                    ts = ts.tz_convert(IST)
                return ts.time()
            except Exception:
                return None

        # Load persisted: already placed today (do not place same stock again for the whole day)
        placed = _load_placed_today(today)
        for t in signal_trades:
            ticker = t.get("Ticker")
            direction = t.get("Direction")
            entry_time = t.get("EntryTime")
            if not all([ticker, direction, entry_time]):
                continue
            if skip_all_orders:
                continue
            if trade_before_time is not None:
                et_time = _entry_time_as_time(entry_time)
                if et_time is not None and et_time >= trade_before_time:
                    continue  # do not place order for entry at or after 14:30
            try:
                if hasattr(entry_time, "date"):
                    ed = entry_time.date().isoformat()
                else:
                    ed = str(entry_time)[:10]
            except Exception:
                ed = str(entry_time)[:10]
            key = (ticker, ed, direction)
            if key in placed:
                continue  # already placed this (ticker, date, direction) today; skip
            entry = float(t.get("Entry", 0))
            sl = float(t.get("SL", 0))
            target = float(t.get("Target", 0))
            qty = int(t.get("Qty", 0))
            if qty < 1 or entry <= 0:
                continue
            out = place_bracket_order(ticker, direction, qty, entry, sl, target, dry_run=dry_run)
            if out.get("ok"):
                placed.add(key)
                _save_placed_today(today, placed)  # persist so we don't re-place this symbol today
                print(out.get("message", "Placed"))
            else:
                print("Order failed:", out.get("message", "unknown"))

        _time_module.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
