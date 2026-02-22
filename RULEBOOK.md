# NS_Robots Rulebook — Data Pipeline & Algos (Go-Live)

Objective
---------
Standardise data flow for all algos and backtests: one local database (SQLite) fed by two pipelines. Brokers are used only inside the pipelines; algos and backtests read only from the database. Process is designed step-by-step for going live.

Definitions
-----------
- **BROKER1**: Primary data source. Read from `.env` as `BROKER1` (e.g. `angel` or `breeze`). Pipeline tries this first.
- **BROKER2**: Second data source. Read from `.env` as `BROKER2`. Used when BROKER1 fails or returns no data.
- **BROKER3**: Last-resort data source. Read from `.env` as `BROKER3` (e.g. `fyers`). Used only when both BROKER1 and BROKER2 fail or return no data. Data from BROKER3 is considered lower quality; in the historical pipeline, such ranges are treated as "to be upgraded" (see below).
- **Historical pipeline**: Fetches past OHLCV for a given start date, end date, and interval. Fetches **only missing ranges** (gaps and Fyers-only ranges) per symbol in the database.
- **Intraday pipeline**: Runs during market hours; repeatedly fetches data from **09:15 IST** to **15:30 IST** for the current date and appends/upserts into the database. Used for live or same-day data.
- **Missing range**: (1) A contiguous date/time range for a symbol and interval where the database has no rows (true gap). (2) In the historical pipeline only: a range where the database has bars but **all** of them have `source = 'fyers'` — such a range is treated as "missing" for **upgrade** (re-fetch from BROKER1 or BROKER2 only, then overwrite).
- **IST**: Asia/Kolkata. All stored and referenced times are in IST unless stated otherwise.
- **Interval**: Candle size: `5m` or `15m` (extensible later to 30m, 60m).

Project Layout (Single Source of Truth)
---------------------------------------
- **Root**: Project root = parent folder containing all algos, backtests, and shared config.
- **Config (root)**:
  - `.env`: All broker and pipeline config. Must include `BROKER1`, `BROKER2`, `BROKER3` (e.g. `angel`, `breeze`, `fyers`). All algos and backtests resolve paths from root.
  - `stock_list.txt`: Symbol list (one per line, `#` comments). Used by pipelines and by algos that need a universe.
- **Data (root)**:
  - `data/`: Folder for database and pipeline outputs. Created at root so all algos and backtests can access the same DB.
  - `data/ohlcv15.db`: SQLite database for 15-minute (and 5-minute) OHLCV candles. One file; path is fixed in config so pipelines write and algos read from the same place.
  - `data/logs/`: Pipeline run logs (one file per run, timestamped). User reviews these to see failures and act (retry, fix broker/symbol).
- **Algos / Backtests**: Can live in subfolders (e.g. `Backtest/ns_ilt/`). They must:
  - Resolve root from their own location (e.g. `os.path.dirname(os.path.dirname(...))` or a shared `ROOT`).
  - Load `.env` and `stock_list.txt` from root.
  - Use the same DB path for reads: `data/ohlcv15.db` under root.

Database Rules
--------------
1. **Engine**: SQLite only. Single file: `data/ohlcv15.db` under project root.
2. **Schema**: One table `candles`. Columns: `symbol`, `interval`, `datetime` (IST, ISO), `open`, `high`, `low`, `close`, `volume`, `source` (broker name: `angel`, `breeze`, or `fyers`). Unique on `(symbol, interval, datetime)`.
3. **Writes**: Only the two pipelines write. No algo or backtest script shall write to the database.
4. **Reads**: All algos and backtests that need OHLCV must read via a shared helper (e.g. `load_candles_from_db`) that queries by symbol(s), interval, and date range.
5. **Scale & performance**: One file for all symbols (e.g. ~200) and at least one year of data is expected to stay fast: the composite index on `(symbol, interval, datetime)` keeps range queries (per symbol, per interval) in the low milliseconds. Pipeline updates (one symbol/range at a time) are well within SQLite’s capacity. If many years of data for many symbols are kept later, consider pruning old data or partitioning (e.g. one DB per year); not required for 1 year and ~200 stocks.
6. **Backup**: Backup is a single file copy (e.g. copy `data/ohlcv15.db` to `data/ohlcv15_backup_YYYY-MM-DD.db`). Prefer copying when no pipeline write is in progress.

Broker Priority Rules
---------------------
1. Broker choice is **config-driven**, not hardcoded. Read `BROKER1`, `BROKER2`, and `BROKER3` from `.env`.
2. Valid broker names: `angel`, `breeze`, `fyers` (case-insensitive).
3. **Normal fetch** (true gap or intraday missing): try **BROKER1** → on failure or empty try **BROKER2** → on failure or empty try **BROKER3**. Store which broker supplied each bar in the `source` column.
4. **Upgrade fetch** (historical pipeline only, for ranges that have only Fyers data): try **BROKER1** → on failure or empty try **BROKER2** only. Do **not** use BROKER3 for upgrade; if both fail, leave existing Fyers data as-is.

Pipeline 1 — Historical Data
----------------------------
1. **Input**: Start date, end date, interval (e.g. `5m`, `15m`), and symbol list (from `stock_list.txt` unless overridden).
2. **Behaviour**: For each symbol, compute **(a) true missing ranges** (no bars in DB) and **(b) upgrade ranges** (range has bars but all with `source = 'fyers'`). Fetch only those ranges.
3. **Broker**:
   - For **true missing** (no data): BROKER1 → BROKER2 → BROKER3. Upsert into `candles`.
   - For **upgrade ranges** (Fyers-only): BROKER1 → BROKER2 only. Upsert overwrites existing Fyers bars. If both fail, do not call BROKER3; leave Fyers data unchanged.
4. **Output**: Upsert into `candles`. Idempotent: re-running fills gaps and upgrades Fyers-sourced ranges when BROKER1/BROKER2 succeed. Running historical in the evening with today’s date will upgrade same-day data that the intraday pipeline had filled using Fyers.

Pipeline 2 — Intraday (09:15–15:30 IST)
---------------------------------------
1. **Input**: Current date (or date given), interval (e.g. `5m`, `15m`), and symbol list. No explicit start/end date for “today”; pipeline uses 09:15 IST to 15:30 IST for that date.
2. **Behaviour**: Fetch data from 09:15 IST to 15:30 IST for the given date. Compute missing bars (or full range if none) and request **only missing** from broker. Repeat (e.g. on a timer or loop) so that as new candles form, they are fetched and upserted.
3. **Broker**: BROKER1 → BROKER2 → BROKER3 (no upgrade logic; use all three so that missing bars are filled even when BROKER1/BROKER2 fail).
4. **Output**: Upsert into `candles`. Safe to run multiple times in a day (only new bars appended/updated).

Pipeline Run Logging
--------------------
1. After each pipeline run, the user must be able to see **what failed** and what succeeded. Pipelines must write a **run log** (and optionally print a short summary to stdout).
2. **Log destination**: A run log file under root (e.g. `data/logs/` or `logs/`), one file per run, with a timestamped name so runs are distinguishable (e.g. `pipeline_historical_2026-02-13_1830.log`).
3. **Per run, log**: Pipeline type (historical / intraday), start/end date (or date for intraday), interval, symbol count; for each symbol (or each range): outcome (ok / failed), source broker if ok, and **on failure** the reason (e.g. “BROKER1 error: …”, “BROKER2 empty”, “all brokers failed”).
4. **End-of-run summary**: Total symbols processed, how many fully ok, how many had at least one failure; list of symbols (and ranges if useful) that **failed** so the user can act (retry, check broker, fix symbol). Critical failures should also be printed to stdout so the user sees them in the terminal.
5. **Optional**: A machine-readable failure report (e.g. CSV or JSON) listing failed symbol/range/reason for scripting or dashboards. See design document for details.

Algo & Backtest Data Contract
------------------------------
1. Algos and backtests must **not** call broker APIs for historical or intraday OHLCV. They get data only from the database via the shared loader.
2. The loader returns the same structure as the current broker-based step: e.g. `{ ticker: { "df": DataFrame, "current_price": float, "rows": int, "from": str, "to": str } }` with `df` columns: `datetime`, `open`, `high`, `low`, `close`, `volume`.
3. A switch (env or flag, e.g. `DATA_SOURCE=database`) selects data source. When `DATA_SOURCE=database`, only the DB loader is used; when `DATA_SOURCE=broker`, existing direct broker fetch may be used (e.g. for one-off tests). Default for production/live: `database`.

Go-Live Order (Step by Step)
-----------------------------
1. **Rulebook and design**: This rulebook and the design document are approved before any implementation.
2. **DB layer**: Implement SQLite schema, upsert, and read-by-range helpers; path = root `data/ohlcv15.db`.
3. **Broker adapters**: Implement Angel, Breeze, and Fyers fetchers (same output shape: list of bars with datetime IST, o, h, l, c, volume). Fyers is used only as BROKER3.
4. **Pipeline 1 (historical)**: CLI with start, end, interval; load symbols from root `stock_list.txt`; compute true missing + Fyers-only (upgrade) ranges; for true missing use BROKER1→BROKER2→BROKER3, for upgrade use BROKER1→BROKER2 only; upsert.
5. **Pipeline 2 (intraday)**: Script that runs 09:15–15:30 IST for current (or given) date; fetch only missing via BROKER1→BROKER2→BROKER3; upsert; repeat as needed for live updates.
6. **Algo integration**: Implement `load_candles_from_db` and add `DATA_SOURCE` switch in backtest/algos; point all production runs to database.
7. **Live**: Run Pipeline 1 for historical backfill; run Pipeline 2 during market hours for same-day data; run algos/backtests with `DATA_SOURCE=database`.

Exclusions
----------
- No writing to the database from any module other than the two pipelines.
- No hardcoded broker order: always BROKER1, BROKER2, BROKER3 from `.env`. For historical upgrade ranges (Fyers-only), use only BROKER1 and BROKER2.

Reference
---------
- Design document: `Backtest/DATA_PIPELINE_DESIGN.md` (detailed schema, flows, and implementation notes).
