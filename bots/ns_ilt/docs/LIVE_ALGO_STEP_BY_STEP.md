# live_algo.py — Step-by-step logic (for cross-check)

This doc walks through **live_algo.py** in execution order so you can cross-check the logic. Assumes you're new to Python.

---

## Part 1: When the script starts (lines 1–53)

### 1.1 Imports and paths (lines 16–35)

- **Imports:** The script loads standard libraries (`json`, `os`, `sys`, `time`, `datetime`, `zoneinfo`) and `pandas` for data.
- **Path variables:**
  - `_SCRIPT_DIR` = folder where **live_algo.py** lives (e.g. `.../bots/ns_ilt/`).
  - `_BOTS_ROOT` = parent of that (e.g. `.../bots/`).
  - `_PROJECT_ROOT` = repo root (e.g. `.../NS_Robots/`).
  - `_BACKTEST_NS_ILT` = folder where backtest files live (e.g. `.../Backtest/ns_ilt/`).
- **sys.path:** The script adds `_PROJECT_ROOT` and `_BACKTEST_NS_ILT` to `sys.path` so Python can find:
  - Backtest modules (`ns_ilt_backtest`, `ns_ilt_backtest_day_extreme`).
  - Your `.env` and stock list when paths are resolved from project root.

### 1.2 Load .env (lines 36–43)

- Looks for a file named **.env** in the project root.
- If it exists and the `dotenv` package is available, it **loads** that file so variables like `DRY_RUN`, `USE_DB`, `BROKER` are set in the environment.
- This runs **before** any code that reads those variables.

### 1.3 Timezone and algo defaults (lines 45–50)

- **IST** = India Standard Time (Asia/Kolkata). Used for “today” and all time checks.
- **DRY_RUN_DEFAULT** = `True` → by default the script only **logs** what it would order; it does **not** send real orders unless you set env `DRY_RUN=0`.
- **BROKER_DEFAULT** = `"fyers"` → default broker name if env `BROKER` is not set.

---

## Part 2: Helper functions (lines 53–198)

These are used later; you can think of them as small tools.

| Function | What it does |
|----------|----------------|
| **\_today_ist()** | Returns today’s date in IST as a string like `"2026-02-16"`. |
| **\_last_closed_5m_bar_ist(today)** | Given current time, returns the **last closed** 5-minute bar’s end time (e.g. at 10:17 it returns 10:15). Used to know “data up to when” is available. Before 09:15 it returns `None`; after 15:30 it returns 15:25. |
| **\_wait_for_db_ready(...)** | Only used when you pass `--wait-for-db`. Keeps checking the SQLite DB until **every** symbol has today’s 5m data up to the last closed bar. Polls every 30 seconds. |
| **\_placed_state_path(today)** | Returns the path of the state file for the day, e.g. `.../bots/ns_ilt/state/placed_2026-02-16.json`. |
| **\_load_placed_today(today)** | Reads that JSON file and returns a **set** of `(ticker, entry_date, direction)` that were **already placed** today. If the file doesn’t exist or is invalid, returns an empty set. |
| **\_save_placed_today(today, placed)** | Writes the current “placed” set back to the JSON file so the next run (or next 5‑min cycle) knows not to place the same order again. |
| **\_monthly_report_path(month_yyyy_mm)** | Returns the path of the monthly Excel report, e.g. `.../reports/ns_ilt_day_extreme_live_2026-02.xlsx`. |
| **\_strip_tz_for_excel(df)** | Removes timezone info from datetime columns in a DataFrame so Excel can open the file without issues. |
| **\_write_monthly_report(trades, month_yyyy_mm)** | Writes (or appends to) the monthly XLSX: **Trades** sheet = all trades; **Summary** sheet = total trades, profitable, loss, total PnL, and a note that data is simulated. If the file already exists, it **appends** new trades and **deduplicates** by (Ticker, EntryTime, Direction), then rewrites the Summary. |

---

## Part 3: main() — one-time setup (lines 199–262)

When you run `python -m bots.ns_ilt.live_algo`, **main()** runs. First it does one-time setup:

### 3.1 Read configuration from environment (lines 200–234)

- **dry_run:**  
  - If env `DRY_RUN` is `1`/`true`/`yes` → `dry_run = True` (no real orders).  
  - If `0`/`false`/`no` → `dry_run = False` (real orders).  
  - If not set → use **DRY_RUN_DEFAULT** from the top of the file.
- **use_db:**  
  - If env `USE_DB` is `1`/`true`/`yes` → load 5m data from **SQLite**.  
  - Otherwise → load from broker API (Fyers/Angel).
- **broker:**  
  - From env `BROKER`, or **BROKER_DEFAULT** (`fyers`).
- **Imports:**  
  - Loads backtest modules and **TRADE_BEFORE_TIME**, **STOCK_LIST_FILE**, **step1_***, **step2_standardize_only**, **step7_run_backtest_day_extreme**, and **place_bracket_order** / **set_broker_clients**.
- **today** = today’s date in IST (e.g. `"2026-02-16"`).
- **tickers** = list of symbols from the stock list file (from backtest config).
- **wait_for_db** = `True` only if you passed `--wait-for-db` **and** `use_db` is True. Otherwise False.
- **loop_end_time** = 15:30 IST. The script will stop the loop when current time ≥ this.

### 3.2 Broker connection (lines 243–262)

- If **broker** is not `fyers` or `angel` → **ValueError** and script exits.
- If **not dry_run:**
  - For **Angel:** initialises Angel API (`init_angel()`), sets the client.
  - For **Fyers:** builds Fyers client using env `CLIENT_ID` and `ACCESS_TOKEN` (or `FYERS_*`).
  - **set_broker_clients(...)** is called so that **order.py** knows which broker and client to use when placing orders.
- If **dry_run:** only **set_broker_clients(broker)** is called (no real API client needed).

After this, the script enters the **5‑minute loop**.

---

## Part 4: The 5‑minute loop (lines 264–355)

The script keeps doing the same cycle until the market is considered closed (15:30 IST).

### 4.1 Start of each iteration (lines 265–273)

1. **Current time (IST)** is taken.
2. **If current time ≥ 15:30 IST:**  
   - Prints “At or past 15:30 IST; stopping loop.”  
   - **break** → exits the loop and the script ends.
3. **If this is the first iteration and wait_for_db is True:**  
   - Calls **\_wait_for_db_ready(...)** so the script blocks until the DB has today’s 5m data for all symbols (up to the last closed bar).  
   - Then **first_iter** is set to False so we don’t wait again in the next 5‑min cycle.

### 4.2 Load data and run strategy (lines 274–284)

1. **Load 5m data for today:**
   - If **use_db:** `step1_load_from_db(tickers, today, today, INTERVAL_5M)` → data from SQLite.
   - Else: `step1_fetch_historical_and_current_price(...)` → data from broker.
2. **Standardise:**  
   `results = step2_standardize_only(results)` — same as day‑extreme backtest (no EMAs).
3. **Run strategy:**  
   `trades = step7_run_backtest_day_extreme(results)` — same logic as backtest: hammer/doji at day low (buy), shooting star/doji at day high (sell), confirmation, entry at high/low, SL/target. Returns a **list of trade dicts** (each has Ticker, Direction, EntryTime, Entry, SL, Target, Qty, PnL, etc.).

### 4.3 If there are no trades (lines 285–288)

- Prints “No signals (no trades from strategy). Next check in 5 min.”
- **sleep(300)** (5 minutes).
- **continue** → goes back to the start of the loop (check 15:30 again, then load data again, etc.).

### 4.4 If there are trades — monthly report (lines 290–292)

- Builds the current month string (e.g. `"2026-02"`).
- Calls **\_write_monthly_report(trades, month_yyyy_mm)** so the Excel file is updated (append + dedupe + Summary). This happens **whether or not** we place any orders (and whether dry_run is True or False).

### 4.5 Time check: no new orders after 14:30 (lines 294–304)

- **trade_before_time** = 14:30 (from backtest config **TRADE_BEFORE_TIME**), as a time object.
- **skip_all_orders** = False to start.
- If **current time (IST) ≥ 14:30:**  
  - Sets **skip_all_orders = True** and prints “Past TRADE_BEFORE_TIME (14:30 IST); skipping order placement.”  
  - So for the rest of this iteration we **won’t place any** bracket orders, but the report was already written above.

### 4.6 Helper: entry time as time-of-day (lines 306–318)

- **\_entry_time_as_time(et)** converts a trade’s **EntryTime** (e.g. a timestamp) into just the **time of day** in IST.
- Used below to skip any signal whose **entry time** is at or after 14:30.

### 4.7 Load “already placed today” (line 321)

- **placed = _load_placed_today(today)**  
- This is the set of **(ticker, entry_date, direction)** for which we have **already** placed an order today (either in a previous 5‑min run or earlier in this run). It comes from the JSON state file.

### 4.8 Loop over each trade — place orders (lines 322–352)

For **each** trade in the list:

1. **ticker, direction, entry_time** from the trade dict. If any is missing → **continue** (skip this trade).
2. If **skip_all_orders** is True (we’re past 14:30) → **continue**.
3. If **trade_before_time** is set and this trade’s **entry time (time-of-day) ≥ 14:30** → **continue** (no order for this signal).
4. **entry_date (ed):**  
   - Get the date part of **entry_time** (e.g. `"2026-02-16"`).  
   - **key = (ticker, ed, direction)**.
5. If **key** is already in **placed** → **continue** (we already placed an order for this symbol + date + direction today; do not place again).
6. Read **entry, sl, target, qty** from the trade. If **qty < 1** or **entry ≤ 0** → **continue**.
7. **place_bracket_order(ticker, direction, qty, entry, sl, target, dry_run=dry_run):**
   - If **dry_run** is True: only logs the order and returns success; no broker call.
   - If **dry_run** is False: calls the broker (Angel/Fyers) to place the bracket order.
8. If the result is **ok:**  
   - **placed.add(key)**  
   - **\_save_placed_today(today, placed)** — so this (ticker, date, direction) is remembered for the rest of the day.  
   - Print “Placed” (or the message from the order module).  
   Else: print “Order failed: …”.

After processing **all** trades in the list:

### 4.9 Sleep 5 minutes (line 355)

- **\_time_module.sleep(300)**  
- Then the **while** loop runs again from the top: check 15:30 → load data → step2 → step7 → report (if trades) → time checks → place orders (only for new symbols / not already placed) → sleep 300 again, until we’re past 15:30.

---

## Part 5: Script entry point (lines 358–359)

- **if __name__ == "__main__":**  
  - This block runs only when you execute this file (e.g. `python -m bots.ns_ilt.live_algo`), not when the file is imported.  
- It simply calls **main()**, which does the setup and then the 5‑minute loop until 15:30.

---

## Quick cross-check checklist

- [ ] Paths and `.env` are set before any config or backtest imports.
- [ ] **DRY_RUN** / **USE_DB** / **BROKER** come from env, with in-file defaults when env is not set.
- [ ] Loop stops when time ≥ 15:30 IST.
- [ ] **--wait-for-db** only waits on the first iteration and only when USE_DB=1.
- [ ] Data is loaded (DB or broker), then step2 (standardize only), then step7 (day-extreme strategy).
- [ ] Monthly report is written whenever there are trades (append + dedupe + Summary).
- [ ] No orders are placed if current time ≥ 14:30 or if the trade’s entry time ≥ 14:30.
- [ ] No duplicate order for the same (ticker, entry_date, direction): **placed** is loaded from file, updated after each successful place, and saved so we never place the same symbol again that day.
- [ ] After each full cycle we sleep 5 minutes, then repeat until 15:30.

If all these match what you see in the code, the logic is consistent with this description.
