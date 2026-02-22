# Live Algo — Step-by-Step Explanation

This document walks through **`live_algo.py`** in order of execution. Run from project root: `python -m bots.ns_ilt.live_algo`.

---

## Step 0: Setup (paths, env, timezone)

1. **Paths**
   - `_SCRIPT_DIR` = directory of `live_algo.py` (`bots/ns_ilt/`).
   - `_BOTS_ROOT` = `bots/`.
   - `_PROJECT_ROOT` = repo root.
   - `_BACKTEST_NS_ILT` = `Backtest/ns_ilt/`.

2. **sys.path**
   - `_PROJECT_ROOT` and `_BACKTEST_NS_ILT` are inserted at the front of `sys.path` so:
     - Backtest modules can be imported by name (e.g. `ns_ilt_backtest`, `ns_ilt_backtest_day_extreme`).
     - `.env` and stock list paths from project root work correctly.

3. **.env**
   - `.env` from project root is loaded (if `dotenv` is available) **before** any imports that read env (e.g. `USE_DB`, `BROKER`, `DRY_RUN`). This ensures backtest code sees the same env when it runs.

4. **Timezone**
   - `IST = ZoneInfo("Asia/Kolkata")` is used for “today” and monthly report month.

---

## Step 1: Read configuration from environment

- **DRY_RUN**  
  `1` / `true` / `yes` → no real orders; only log what would be placed.  
  Otherwise → place bracket orders via broker.

- **USE_DB**  
  `1` / `true` / `yes` → load 5m candles from SQLite (pipeline DB).  
  Otherwise → fetch today’s data from broker API (Fyers/Angel).

- **BROKER**  
  `fyers` or `angel` (default `fyers`). Used for:
  - Data (if not using DB),
  - Order placement (bracket order).

---

## Step 2: Imports (after path and env)

Imports are done **after** path and `.env` setup so that:

- Backtest modules can be found and they see the correct `USE_DB` etc.
- Only the needed backtest symbols are imported.

**From `ns_ilt_backtest`:**
- Config: `INITIAL_CAPITAL`, `INTERVAL_5M`, `MARKET_CLOSE_TIME`, `STOCK_LIST_FILE`, `TRADE_AFTER_TIME`, `TRADE_BEFORE_TIME`
- Data: `load_stock_list`, `step1_fetch_historical_and_current_price`, `step1_load_from_db`, `step2_standardize_only`
- Broker init: `init_angel`, `ANGEL_AVAILABLE`, `fyersModel`

**From `ns_ilt_backtest_day_extreme`:**
- Strategy: `step7_run_backtest_day_extreme` (day high/low pattern + confirmation → list of trade dicts).

**From `bots.order`:**
- `place_bracket_order`, `set_broker_clients` (shared order module under `bots/`).

---

## Step 3: Today’s date and symbol list

- **Today (IST):** `today = _today_ist()` → `"YYYY-MM-DD"`.
- **Tickers:** `load_stock_list(STOCK_LIST_FILE)` → list of symbols (file path resolved from project root).

A one-line summary is printed: date, number of symbols, DRY_RUN, USE_DB, BROKER.

---

## Step 4: Broker and API client (only if not dry run)

- If **BROKER** is not `fyers` or `angel` → `ValueError`.

- If **not dry run:**
  - **Angel:** `init_angel()` (checks `ANGEL_AVAILABLE`), get `api_client`.
  - **Fyers:** Build `FyersModel` with `CLIENT_ID` / `ACCESS_TOKEN` (or `FYERS_*` env vars); `api_client` = that instance.
  - `set_broker_clients(broker, angel_client=..., fyers_client=...)` so `order.py` knows which broker and client to use for placing orders.

- If **dry run:**  
  `set_broker_clients(broker)` only (no API client needed; no orders sent).

---

## Step 5: Load today’s 5m data (step1)

- **USE_DB:**  
  `step1_load_from_db(tickers, today, today, INTERVAL_5M)`  
  → Reads from pipeline SQLite; returns dict `{ ticker: DataFrame }` (OHLCV + datetime).

- **Otherwise:**  
  `step1_fetch_historical_and_current_price(broker, api_client, tickers, today, today, INTERVAL_5M)`  
  → Fetches from broker API for today; same structure.

Result: **results** = per-symbol DataFrames for today only.

---

## Step 6: Standardize OHLC (step2, no EMAs)

- **results = step2_standardize_only(results)**  
  - Same as backtest “day-extreme” path: only standardizes columns and datetime; **no EMAs**.  
  - Strategy is pure price/pattern (day high/low), so no indicators are needed.

---

## Step 7: Run day-extreme strategy (step7)

- **trades = step7_run_backtest_day_extreme(results)**  
  - For each symbol, runs the same bar-by-bar logic as in backtest:
    - Tracks day high/low.
    - Detects hammer/doji at day low (BUY) or shooting star/doji at day high (SELL).
    - Confirmation (next/next-to-next bar close above/below pattern).
    - Entry window (next 3 bars); on trigger sets entry, SL, target, qty.
    - Exits on SL, target, or EOD → appends one trade dict per exit.
  - Returns a **list of trade dicts** (Ticker, Direction, EntryTime, ExitTime, Entry, Exit, SL, Target, Qty, GrossPnL, Brokerage, PnL, SignalType, Logic, Candlestick, ExitReason).

If **trades** is empty → print “No signals” and **return** (no report, no orders).

---

## Step 8: Monthly report (always when there are trades)

- **Month:** `month_yyyy_mm = datetime.now(IST).strftime("%Y-%m")` (e.g. `"2026-02"`).
- **File:** `bots/ns_ilt/reports/ns_ilt_day_extreme_live_YYYY-MM.xlsx`.
- **Behaviour:**
  - Build DataFrame from **trades**; strip timezone from datetime columns for Excel.
  - If that month’s file **exists:** read existing “Trades” sheet, **append** new trades, **deduplicate** on `(Ticker, EntryTime, Direction)` (keep last).
  - If file **does not exist:** use current trades as the only rows.
  - Recompute **Summary** from combined Trades (Total trades, Profitable, Loss, Total PnL) and write both sheets.
- Done **regardless of DRY_RUN** (report reflects strategy output, not whether orders were sent).

---

## Step 9: Deduplicate and place bracket orders

- **In-memory dedupe:**  
  One bracket order per `(ticker, entry_date, direction)`.  
  - For each trade, get `(ticker, entry_date, direction)` (entry_date from `EntryTime`).  
  - If that key is already in `placed` → skip.  
  - Else add to `placed`, then place order.

- **Validation:**  
  Skip if `qty < 1` or `entry <= 0`.

- **Place order:**  
  `place_bracket_order(ticker, direction, qty, entry, sl, target, dry_run=dry_run)`  
  - **dry_run=True:** returns `{ "ok": True, "message": "DRY RUN: would place ..." }` (no broker call).  
  - **dry_run=False:** calls broker (Angel/Fyers) via `bots.order`; returns `{ "ok": bool, "order_id": str|None, "message": str }`.

- **Output:**  
  For each order, print success message or “Order failed: …”.

---

## Summary flow (single run)

```
Env (DRY_RUN, USE_DB, BROKER)
    → Paths + .env
    → Imports (backtest + bots.order)
    → Today + symbol list
    → Broker client (if not dry run)
    → Step1: load today’s 5m (DB or API)
    → Step2: standardize only (no EMAs)
    → Step7: day-extreme backtest → trades
    → If no trades: exit
    → Monthly report: write/append XLSX
    → Dedupe by (ticker, entry_date, direction)
    → For each: place_bracket_order(…, dry_run)
```

Strategy logic lives entirely in **Backtest/ns_ilt**; **live_algo.py** only handles date, data source, one-day run, report, and order placement (including dry run).
