# Data Pipeline & Local Database — Design

This document is the **design reference** for the NS_Robots data pipeline and database. It aligns with **RULEBOOK.md** (project root). Implement in the order given in the rulebook’s Go-Live Order.

---

## 1. Goals

- **Single source of truth**: All OHLCV data lives in one SQLite database (`data/ohlcv15.db` under project root). Pipelines write; algos and backtests read.
- **Config-driven broker order**: Pipeline uses `BROKER1` → `BROKER2` → `BROKER3` from `.env`. In the historical pipeline, ranges that contain only Fyers data are treated as "upgrade" ranges and re-fetched from BROKER1/BROKER2 only (no BROKER3).
- **Two pipelines**: (1) **Historical** — fill past date ranges, only **missing ranges**; (2) **Intraday** — 09:15–15:30 IST for current (or given) date, only missing bars, repeatable during the day.
- **Algos unchanged**: Backtests/algos consume the same data contract via `load_candles_from_db` when `DATA_SOURCE=database`.

---

## 2. Project Layout

- **Root**: Parent folder containing algos, backtests, and shared config.
- **Root files**: `.env`, `stock_list.txt`. All algos and pipelines resolve these from root.
- **Data**: `data/` at root. Database path: `data/ohlcv15.db`. Pipeline run logs: `data/logs/` (one file per run).
- **Backtest/algos**: e.g. `Backtest/ns_ilt/`. They resolve root and use `data/ohlcv15.db` for reads.

---

## 3. Database (SQLite)

- **File**: `data/ohlcv15.db` (under project root). Created automatically if missing.
- **Single table**: `candles`.

### 3.1 Schema

| Column    | Type        | Description |
|-----------|-------------|-------------|
| symbol    | TEXT NOT NULL | e.g. SBIN, RELIANCE |
| interval  | TEXT NOT NULL | `5m` or `15m` |
| datetime  | TEXT NOT NULL | Bar start time, IST, ISO (e.g. `2026-01-15T09:15:00+05:30`) |
| open      | REAL NOT NULL | |
| high      | REAL NOT NULL | |
| low       | REAL NOT NULL | |
| close     | REAL NOT NULL | |
| volume    | REAL NOT NULL | 0 if not provided |
| source    | TEXT          | `angel`, `breeze`, or `fyers` (traceability) |

- **UNIQUE** on `(symbol, interval, datetime)`.
- **Index** on `(symbol, interval, datetime)` for range queries.

All timestamps in the table are **IST** (Asia/Kolkata).

**Scale & backup**: One file for ~200 symbols and ≥1 year of data (~1–2M rows for 15m only, ~5M with 5m+15m) stays fast: the index keeps per-symbol range queries in the low milliseconds; pipeline writes are one symbol/range at a time. Backup = copy `data/ohlcv15.db` (e.g. to `data/ohlcv15_backup_YYYY-MM-DD.db`), ideally when no pipeline write is in progress. See RULEBOOK § Database Rules 5–6.

---

## 4. Environment (.env)

Pipeline and algos read from root `.env`:

- **BROKER1**: Primary broker. Values: `angel` | `breeze` (case-insensitive).
- **BROKER2**: Second broker. Values: `angel` | `breeze`.
- **BROKER3**: Last-resort broker. Value: `fyers`. Used only when BROKER1 and BROKER2 both fail or return no data.

Existing broker-specific vars (e.g. `ANGEL_*`, `BREEZE_*`, `CLIENT_ID`, `ACCESS_TOKEN` for Fyers) stay as-is; pipeline uses them based on BROKER1/BROKER2/BROKER3.

---

## 5. Pipeline 1 — Historical

**Purpose**: Backfill or fill gaps for a past date range, and upgrade Fyers-sourced data when better brokers succeed.

**Inputs**:
- Start date (YYYY-MM-DD)
- End date (YYYY-MM-DD)
- Interval (`5m` or `15m`)
- Symbol list (default: root `stock_list.txt`)

**Logic**:
1. Load symbol list from root.
2. For each symbol:
   - Query DB for existing `(symbol, interval)` bars in [start_date, end_date], including `source`.
   - Compute **(a) true missing ranges** (no bars in DB) and **(b) upgrade ranges** (range has bars but every bar has `source = 'fyers'`).
   - For each **true missing** range: call BROKER1 → on failure/empty BROKER2 → on failure/empty BROKER3. Normalize and **upsert**.
   - For each **upgrade** range (Fyers-only): call BROKER1 → on failure/empty BROKER2 only. Do **not** use BROKER3. If either returns data, normalize and **upsert** (overwrites Fyers bars). If both fail, leave existing Fyers data unchanged.
3. Upsert uses INSERT OR REPLACE by `(symbol, interval, datetime)`.

**Idempotent**: Re-running fills gaps and upgrades Fyers-sourced ranges when BROKER1 or BROKER2 succeed.

**CLI (example)**:
```bash
python -m data_pipeline.historical --start 2026-01-01 --end 2026-01-31 --interval 15m
```

---

## 6. Pipeline 2 — Intraday (09:15–15:30 IST)

**Purpose**: Keep same-day data updated during market hours.

**Inputs**:
- Date (default: today in IST)
- Interval (`5m` or `15m`)
- Symbol list (default: root `stock_list.txt`)

**Logic**:
1. Range for the date: 09:15 IST to 15:30 IST (inclusive of bars that start in this window).
2. For each symbol, compute **gaps** for that single day: `gaps(symbol, interval, date, date)` → list of (from_dt, to_dt). No need to enumerate individual missing bars — one broker request per gap.
3. For each gap, fetch from broker: BROKER1 → on failure/empty BROKER2 → on failure/empty BROKER3. Upsert into `candles`.
4. **Repeat** (e.g. every 5 or 15 minutes) so new candles are added as they form.

**Safe**: Multiple runs per day only append/update new bars.

**CLI (example)**:
```bash
python -m data_pipeline.intraday --date 2026-02-13 --interval 15m
# or loop until 15:30 IST
```

---

## 7. Missing-Range Computation

We **do not** enumerate individual missing bars for broker requests. Brokers accept a **(from, to)** range and return all bars in that range — so one API call per contiguous gap. That saves trips: e.g. one missing bar → one small range → one call; many missing in a row → one range → one call.

- **Historical**:
  - **True missing**: For symbol S and interval I in [start, end], compute **gaps** = contiguous (from_dt, to_dt) ranges where no bars exist. For each gap, **one** broker request with that range. BROKER1 → BROKER2 → BROKER3.
  - **Upgrade ranges**: Same idea: contiguous ranges where every bar is Fyers. For each range, one request (BROKER1 → BROKER2 only).
- **Intraday**: Same as historical for that day. For date D, compute **gaps(symbol, interval, D, D)** = list of (from_dt, to_dt). For each gap, **one** broker request from that start time to that end time. No need to list every missing bar — the range is enough.

---

## 8. Broker Adapters (from scratch)

Angel, Breeze, and Fyers adapters:

- **Input**: symbol, interval, from_datetime, to_datetime (IST).
- **Output**: List of bars: each bar = { datetime (IST), open, high, low, close, volume }.
- **Errors**: Raise or return empty so pipeline can fall back to the next broker.

Normalize broker-specific response into the same datetime + OHLCV shape before upsert. Set `source` to `angel`, `breeze`, or `fyers` accordingly.

---

## 9. How Backtests / Algos Use the Database

- **Loader**: `load_candles_from_db(tickers, start_date, end_date, interval)`.
  - Query: `SELECT datetime, open, high, low, close, volume FROM candles WHERE symbol = ? AND interval = ? AND datetime >= ? AND datetime <= ? ORDER BY datetime`.
  - Build DataFrame (datetime column IST), set `current_price` = last close, `rows`, `from`, `to`.
  - Return: `{ ticker: { "df": DataFrame, "current_price": float, "rows": int, "from": str, "to": str } }` — same as current `step1_fetch_historical_and_current_price`.

- **Switch**: In backtest/algos, e.g. `DATA_SOURCE=database` (default for production) vs `DATA_SOURCE=broker`. When `database`, call `load_candles_from_db`; when `broker`, use existing broker fetch. Step 2 (e.g. `step2_add_emas`) and rest of strategy stay unchanged.

---

## 10. Summary Diagram

```
[.env: BROKER1, BROKER2, BROKER3]

Pipeline 1 (Historical)
  start, end, interval, symbols
    → For each symbol:
        true_gaps = db.gaps(symbol, interval, start, end)
        upgrade_ranges = db.ranges_where_all_source_fyers(symbol, interval, start, end)
    → For each true gap: BROKER1 → BROKER2 → BROKER3 → normalize → upsert
    → For each upgrade range: BROKER1 → BROKER2 only → if data: normalize → upsert (overwrite Fyers)
    → data/ohlcv15.db (candles)

Pipeline 2 (Intraday)
  date (default today), interval, symbols
    → range = 09:15–15:30 IST for date
    → For each symbol: missing_bars = db.missing_in_range(symbol, interval, range)
    → BROKER1 → BROKER2 → BROKER3 → normalize → upsert
    → repeat (e.g. every 5/15 min)

Algos / Backtests (DATA_SOURCE=database)
  tickers, start, end, interval
    → load_candles_from_db() → SELECT from candles
    → same dict → step2_add_emas() → strategy
```

---

## 11. Implementation Order (from RULEBOOK)

1. Rulebook + design (this doc) — done.
2. DB layer: create `data/ohlcv15.db`, table `candles`, index; upsert and read-by-range helpers; helper to find ranges where all bars have `source = 'fyers'`; path from root.
3. Broker adapters: Angel, Breeze, and Fyers fetchers (same output shape).
4. Pipeline 1 (historical): CLI, true missing + upgrade (Fyers-only) ranges; for true missing BROKER1→BROKER2→BROKER3, for upgrade BROKER1→BROKER2 only; upsert; run logging to `data/logs/` and end-of-run failure summary (see §12).
5. Pipeline 2 (intraday): 09:15–15:30, missing bars, BROKER1→BROKER2→BROKER3, repeat loop; same run logging and failure summary.
6. Algo integration: `load_candles_from_db`, `DATA_SOURCE` in backtest/algos.
7. Go live: backfill with Pipeline 1; run Pipeline 2 during market hours; algos with `DATA_SOURCE=database`.

---

## 12. Pipeline Run Logging (Failures & Summary)

So the user can see what failed after each run without scanning console output.

### 12.1 Log file

- **Directory**: `data/logs/` under project root (create if missing).
- **Filename**: One file per run, timestamped. Examples:
  - Historical: `pipeline_historical_2026-02-13_183045.log`
  - Intraday: `pipeline_intraday_2026-02-13_093012.log`
- **Content**: Plain text, human-readable. Each line can be a structured log line (timestamp, level, message) or simple lines; include at least the fields below.

### 12.2 What to log per run

**At run start** (first lines in the log file):

- Pipeline type: `historical` or `intraday`.
- Parameters: start_date, end_date (historical) or date (intraday), interval, symbol count (and optionally symbol list or path to stock list).
- BROKER1, BROKER2, BROKER3 values (names only, no secrets).

**Per symbol (or per range, if preferred)**:

- Symbol, and for historical optionally the range (e.g. `2026-01-01 to 2026-01-05`).
- Outcome: `ok` or `failed`.
- If ok: which broker supplied data (e.g. `source=angel`), and optionally bar count.
- If failed: **reason** (e.g. `BROKER1 error: timeout`, `BROKER2 empty`, `all brokers failed`, `upgrade range: BROKER1 and BROKER2 failed`). Log the last error message from the broker attempt(s) so the user can debug.

**At run end** (summary block in the same log file):

- Total symbols processed.
- Count of symbols that were fully ok (all ranges/bars filled).
- Count of symbols that had at least one failure.
- **List of failures**: symbol (and range if useful), reason. This is the block the user will scan to see what to retry or fix.

**Stdout** (terminal):

- Print a one-line or short summary at the end: e.g. `Pipeline historical finished. OK: 48, Failed: 2. See data/logs/pipeline_historical_2026-02-13_183045.log for details.`
- If there were any failures, print the failure list to stdout as well (or at least “N failures: SYMBOL1, SYMBOL2, …”) so the user sees it immediately.

### 12.3 Optional: machine-readable failure report

- **File**: Same directory, same run, e.g. `pipeline_historical_2026-02-13_183045_failures.csv`.
- **Columns**: `symbol`, `interval`, `range_start`, `range_end` (or `date` for intraday), `reason`, `brokers_tried`.
- **Use**: Scripts, dashboards, or retry logic can parse this to know exactly what to re-run.

### 12.4 Implementation notes

- Pipeline code should use a small logging helper that: (1) opens the run log file at start, (2) writes start info, (3) for each symbol/range writes outcome and reason on failure, (4) at end writes summary and failure list, (5) returns the run log path and failure count so the main script can print the short stdout summary.
- Broker adapters can raise or return (success, bars, error_message); pipeline catches and logs error_message on failure before trying the next broker.
