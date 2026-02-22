# NS ILT Day-Extreme — Design and Architecture

## 1. Strategy Overview (Day High/Low)

Single source: **NB_ILT/LEVEL_BASED_INTRADAY_TRADING.md** and the day-extreme variant in **Backtest/ns_ilt/ns_ilt_backtest_day_extreme.py**.

### BUY (hammer/doji at day low)

1. **Pattern:** Hammer or doji at **day low** (low of the bar equals day’s lowest so far).
2. **Confirmation:** On the **next** or **next-to-next** bar, close **above** the hammer’s high.
3. **Entry:** Buy at hammer high. In simulation: filled when any of the **next 3 bars** has `low <= hammer_high`.
4. **SL:** Hammer low − 0.1% buffer.  
5. **Target:** Entry + (pattern height × 2).

### SELL (shooting star/doji at day high)

1. **Pattern:** Shooting star or doji at **day high** (high of the bar equals day’s highest so far).
2. **Confirmation:** On the **next** or **next-to-next** bar, close **below** the shooting star’s low.
3. **Entry:** Sell at shooting star low. In simulation: filled when any of the **next 3 bars** has `high >= star_low`.
4. **SL:** Shooting star high + 0.1% buffer.  
5. **Target:** Entry − (pattern height × 2).

### Constraints (from backtest config)

- **One position at a time** per symbol.
- Optional: **TRADE_AFTER_TIME** / **TRADE_BEFORE_TIME** (e.g. no entry before 10:00, no new entry at/after 14:30).
- **MARKET_CLOSE_TIME** (e.g. 15:00): square off any open position.
- **ONE_TRADE_PER_SYMBOL_PER_DAY:** at most one new position per symbol per day (optional).

---

## 2. Backtest Flow (Current)

- **Data:** `step1_load_from_db()` or `step1_fetch_historical_and_current_price()` → per-symbol DataFrames (OHLCV).
- **Indicators:** `step2_add_emas()` → adds `ema5_5c`, `ema5_15c` (same contract for DB or broker).
- **Strategy:** `step7_run_backtest_day_extreme(results)` → for each symbol runs `_run_backtest_day_extreme(ticker, df)`:
  - Iterates bar-by-bar.
  - Tracks day high/low, pending buy/sell setups (hammer/doji at day low, shooting star/doji at day high).
  - Confirmation → entry window (next 3 bars) → on trigger sets `position` (entry, sl, target, qty).
  - On exit (SL / target / EOD) appends to `trades` and clears `position`.
- **Output:** List of trade dicts (Entry, Exit, SL, Target, Qty, PnL, etc.).
- **Day-extreme does not use EMAs.** Data is passed through `step2_standardize_only` (standard OHLC + datetime only), not `step2_add_emas`.

All strategy logic (pattern detection, confirmation, entry/SL/target, time filters) lives in **Backtest/ns_ilt/ns_ilt_backtest_day_extreme.py** and **ns_ilt_backtest.py** (shared helpers: `is_hammer`, `is_doji`, `is_shooting_star`, config constants).

---

## 3. Live Algo — Design Goals

- **Reuse backtest:** No duplicate strategy logic. Live algo imports from Backtest and uses the same data → step2 → step7 flow.
- **Only “live” parts different:** Data source (today’s bars from DB or API), order placement (bracket order), dry run (no real orders).
- **Bracket order:** Place a single order that carries entry + SL + target (broker-dependent: e.g. BRACKET/BO or entry + SL order + target order).
- **Dry run:** Flag (env or CLI) so that no orders are sent; only log what would be placed.

---

## 4. Architecture — Shared vs Live-Only

```
┌─────────────────────────────────────────────────────────────────┐
│  Shared (Backtest/ns_ilt/)                                       │
│  • ns_ilt_backtest.py: load_stock_list, step1_*, step2_add_emas (main), step2_standardize_only (day-extreme), │
│    is_hammer, is_doji, is_shooting_star, config (INITIAL_CAPITAL, │
│    TRADE_AFTER_TIME, MARKET_CLOSE_TIME, etc.)                    │
│  • ns_ilt_backtest_day_extreme.py: _run_backtest_day_extreme,    │
│    step7_run_backtest_day_extreme                                 │
└─────────────────────────────────────────────────────────────────┘
                    ▲
                    │ import (same strategy, same rules)
                    │
┌─────────────────────────────────────────────────────────────────┐
│  Backtest entry (Backtest/ns_ilt/)                               │
│  • ns_ilt_backtest_day_extreme.py main():                        │
│    step1 → step2 → step7 → aggregate trades → Excel              │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│  Live algo (bots/ns_ilt/)                                        │
│  • Data: today’s date, load from DB (step1_load_from_db) or API  │
│  • Same: step2_standardize_only, step7_run_backtest_day_extreme    │
│  • Difference: interpret trades as “signals” → place bracket     │
│    order (or dry run log only)                                   │
│  • Track placed orders to avoid duplicate sends                  │
└─────────────────────────────────────────────────────────────────┘
```

---

## 5. Live Algo Flow

1. **Setup:** Load .env, resolve paths (project root, Backtest/ns_ilt on `sys.path`). Read **DRY_RUN** (and optionally **BROKER**).
2. **Data:** For **today** (IST):
   - Prefer DB: `step1_load_from_db(tickers, today, today, interval)`.
   - Else broker: `step1_fetch_historical_and_current_price(...)` for today.
3. **Strategy:** `step2_standardize_only(results)` (no EMAs) → `step7_run_backtest_day_extreme(results)` → list of **trades** (same as backtest).
4. **Signals from trades:** A trade’s (Entry, SL, Target, Direction, Qty, Ticker) = one bracket order. Filter to “new” signals (e.g. entry time in the last bar or not yet placed this run) and deduplicate by (ticker, date, direction).
5. **Bracket order:** For each signal, call broker-specific **place_bracket_order(ticker, direction, qty, entry, sl, target)**. If **DRY_RUN**: only log the order, do not send.
6. **Tracking:** Persist or in-memory set of (ticker, date, direction) for “already placed” to avoid duplicate orders when the script runs again on the same bar.

---

## 6. Bracket Order

- **Intent:** One order that defines entry, SL, and target (so broker manages SL/target when entry is filled).
- **Broker behaviour:**
  - **Angel One:** Bracket order (BO) or entry + SL-M order + target order; exact API depends on SmartAPI (place order with order type BO and product MIS/INTRADAY, with sl and target prices).
  - **Fyers:** Similar (bracket or cover order); use Fyers place-order API with sl and target.
- **Live module:** `bots/order.py` (shared by all bots) exposes `place_bracket_order(symbol, direction, qty, entry, sl, target, dry_run: bool)`. If `dry_run` True, log and return without calling broker. The actual Angel/Fyers API calls are stubs (TODO: implement in `bots.order._place_bracket_angel` and `_place_bracket_fyers`).

---

## 7. Dry Run Mode

- **Env:** `DRY_RUN=1` (or `true`/`yes`) → no real orders; only logs.
- **Behaviour:** Run full flow (data → step2 → step7). For each resulting “signal” (trade), log: ticker, direction, qty, entry, sl, target, and a line like “DRY RUN: would place bracket order …”. Do not call broker place_order.

---

## 8. File Layout

```
Backtest/ns_ilt/
  ns_ilt_backtest.py              # Shared: data load, step2, pattern/level helpers, config
  ns_ilt_backtest_day_extreme.py  # Shared: day-extreme loop, step7; entry point for backtest

bots/
  order.py                        # Shared: place_bracket_order (Angel/Fyers), dry_run handling
bots/ns_ilt/
  __init__.py
  live_algo.py                    # Live entry: today’s data, step2+step7, bracket order + dry run
  docs/
    DESIGN_AND_ARCHITECTURE.md   # This document
```

Strategy logic stays in Backtest; **bots/ns_ilt** only adds data timing (today), signal→order mapping, bracket placement, and dry run.

---

## 9. Config / Env (Live)

- Reuse from backtest: **STOCK_LIST_FILE**, **INITIAL_CAPITAL**, **TRADE_AFTER_TIME**, **TRADE_BEFORE_TIME**, **MARKET_CLOSE_TIME**, **ONE_TRADE_PER_SYMBOL_PER_DAY**, **USE_DB**, broker credentials.
- Live-specific:
  - **DRY_RUN:** 1/true/yes → no real orders.
  - **BROKER:** fyers | angel (for order placement and optionally data if not USE_DB).

---

## 10. Summary

| Concern            | Where it lives        | Live algo use                          |
|--------------------|------------------------|----------------------------------------|
| Strategy rules     | Backtest/ns_ilt (day extreme) | Import step2 + step7, run on today’s data |
| Data load          | Backtest/ns_ilt (step1_*)     | step1_load_from_db(today) or broker    |
| Standardize (no EMA) | Backtest/ns_ilt (step2_standardize_only) | step2_standardize_only(results) for day-extreme |
| Trade list         | Backtest/ns_ilt (step7)       | step7_run_backtest_day_extreme(results)|
| Bracket order      | bots/order.py                | place_bracket_order(…, dry_run)         |
| Dry run            | bots/ns_ilt/live_algo.py      | If DRY_RUN: log only, no place_order    |

This keeps a single definition of the strategy (backtest) and limits live-specific code to data timing, order placement, and dry run behaviour.
