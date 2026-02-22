# Data Pipeline — Architecture

This document describes the **architecture** of the NS_Robots data pipeline: components, module layout, interfaces, and data flow. It complements **DATA_PIPELINE_DESIGN.md** (requirements, schema, behaviour) and **RULEBOOK.md** (go-live order). Implement after reading all three.

---

## 1. Document Roles

| Document | Purpose |
|----------|--------|
| **RULEBOOK.md** | Project rules, go-live order, database rules. |
| **DATA_PIPELINE_DESIGN.md** | What we build: goals, schema, pipeline logic, logging, broker order. |
| **DATA_PIPELINE_ARCHITECTURE.md** (this doc) | How we structure it: components, modules, interfaces, dependencies. |

---

## 2. High-Level Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                              CONFIG (read-only)                              │
│  .env (BROKER1, BROKER2, BROKER3, broker-specific vars)                     │
│  stock_list.txt (symbol list)   project root (paths)                         │
└─────────────────────────────────────────────────────────────────────────────┘
                    │
                    ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                           ENTRY POINTS (CLI)                                 │
│  data_pipeline.historical    data_pipeline.intraday                           │
└─────────────────────────────────────────────────────────────────────────────┘
                    │
                    ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                        PIPELINE ORCHESTRATION                                │
│  Historical: gaps + upgrade_ranges → broker chain → normalize → upsert      │
│  Intraday:   missing_bars in 09:15–15:30 → broker chain → upsert             │
└─────────────────────────────────────────────────────────────────────────────┘
                    │
        ┌───────────┼───────────┐
        ▼           ▼           ▼
┌──────────────┐ ┌──────────────┐ ┌──────────────┐
│   DB LAYER   │ │   BROKER     │ │   LOGGING    │
│   (SQLite)   │ │   ADAPTERS   │ │   (run log)  │
│              │ │              │ │              │
│ gaps,        │ │ Angel, Breeze│ │ data/logs/   │
│ upgrade_     │ │ Fyers        │ │ per-run file │
│ ranges,      │ │ same contract│ │ + summary    │
│ upsert,      │ │              │ │              │
│ load_candles │ │              │ │              │
└──────────────┘ └──────────────┘ └──────────────┘
        │                 │
        └────────┬────────┘
                 ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                         data/ohlcv15.db (candles)                            │
└─────────────────────────────────────────────────────────────────────────────┘
```

**Consumers (read-only):** Backtests/algos use `load_candles_from_db` when `DATA_SOURCE=database`. They do not depend on pipeline internals.

---

## 3. Module Layout

All pipeline and DB code lives under a single package. Suggested layout:

```
NS_Robots/                          # project root
├── .env
├── stock_list.txt
├── data/
│   ├── ohlcv15.db                  # created by DB layer
│   ├── logs/                       # pipeline run logs
│   └── pipeline/                   # pipeline package (all pipeline code under data/)
│       ├── __init__.py
│       ├── config.py               # resolve root, load .env, BROKER1/2/3, symbol list
│       ├── db.py                   # DB layer: connection, gaps, upgrade_ranges, upsert, load_candles_from_db
│       ├── brokers/
│       │   ├── __init__.py
│       │   ├── base.py             # abstract contract + normalize to common bar shape
│       │   ├── angel.py
│       │   ├── breeze.py
│       │   └── fyers.py
│       ├── historical.py           # Pipeline 1: orchestration + CLI
│       ├── intraday.py             # Pipeline 2: orchestration + CLI
│       └── run_log.py              # run log file + summary (used by historical + intraday)
├── Backtest/
│   ├── DATA_PIPELINE_DESIGN.md
│   ├── DATA_PIPELINE_ARCHITECTURE.md
│   └── ns_ilt/
│       └── ...                     # algos use load_candles_from_db from data.pipeline.db
└── RULEBOOK.md
```

**Path resolution:** All code that needs the project root (DB path, `stock_list.txt`, `.env`) gets it from a single place (e.g. `config.get_project_root()` or `config.DB_PATH`). See §5.

---

## 4. Component Responsibilities

### 4.1 Config (`config.py`)

- **Resolve project root** (e.g. from `__file__` or env `NS_ROBOTS_ROOT`; fallback: cwd or parent of `data_pipeline`).
- **Load .env** from root (e.g. `python-dotenv`).
- **Expose:** `BROKER1`, `BROKER2`, `BROKER3` (normalized strings: `angel` | `breeze` | `fyers`).
- **Expose:** `DB_PATH` = root / `data` / `ohlcv15.db`, `LOGS_DIR` = root / `data` / `logs`, `STOCK_LIST_PATH` = root / `stock_list.txt`.
- **Load symbol list:** read `stock_list.txt`, return list of symbols (strip, skip empty).

No business logic; only paths and env.

---

### 4.2 DB Layer (`db.py`)

- **Connection:** open SQLite at `config.DB_PATH`; create DB and table/index if missing (schema per DESIGN §3).
- **Queries (used by pipelines):**
  - `gaps(symbol, interval, start_date, end_date)` → list of `(from_dt, to_dt)` ranges with no bars. **One broker API call per gap** — no need to enumerate individual missing bars.
  - `ranges_where_all_source_fyers(symbol, interval, start_date, end_date)` → list of ranges where every bar has `source = 'fyers'`.
  - `missing_bars_in_range(...)` → optional helper (exact list of missing bar datetimes); pipelines use **gaps** only to minimize API trips.
- **Write:** `upsert_candles(symbol, interval, bars, source)` — **bars** = the list of candle records just returned by a broker (after normalize): each item is `{datetime, open, high, low, close, volume}`. The DB inserts or replaces rows for these bars; no subtraction. INSERT OR REPLACE by `(symbol, interval, datetime)`; set `source`.
- **Read (for algos):** `load_candles_from_db(tickers, start_date, end_date, interval)` → `{ ticker: { "df", "current_price", "rows", "from", "to" } }` per DESIGN §9.

All datetimes IST. DB layer does not know about brokers.

---

### 4.3 Broker Adapters (`brokers/`)

- **Contract (base):**  
  - Input: `symbol`, `interval`, `from_datetime`, `to_datetime` (IST).  
  - Output: list of bars, each `{ datetime (IST), open, high, low, close, volume }`.  
  - On failure or no data: raise or return empty list so orchestrator can try next broker.
- **Implementations:** `angel`, `breeze`, `fyers` — each translates broker API into the common bar shape; set `source` to `'angel'` / `'breeze'` / `'fyers'`.
- **Normalize:** Either in base or in a small shared helper: ensure datetime format (IST ISO), types (float), volume default 0. Pipeline calls broker then normalize then upsert.

Orchestration decides broker order (BROKER1 → BROKER2 → BROKER3 or BROKER1 → BROKER2 for upgrades); adapters are stateless fetchers.

---

### 4.4 Pipeline Orchestration

- **Historical (`historical.py`):**
  - Parse CLI: `--start`, `--end`, `--interval`, optional `--symbols` or use config symbol list.
  - For each symbol: get `gaps` and `upgrade_ranges` from DB; for each true gap run BROKER1 → BROKER2 → BROKER3; for each upgrade range run BROKER1 → BROKER2 only; normalize and upsert; log outcome per symbol/range.
  - At end: write run summary and failure list (via `run_log`).
- **Intraday (`intraday.py`):**
  - Parse CLI: `--date` (default today IST), `--interval`, optional symbols.
  - Range = 09:15–15:30 IST for that date; for each symbol compute `missing_bars_in_range`; fetch missing via BROKER1 → BROKER2 → BROKER3; normalize and upsert; log. Can be run repeatedly (e.g. every 5/15 min).

Both use **sequential** symbol processing for now (threading/parallelism parked).

---

### 4.5 Run Logging (`run_log.py`)

- **Create log file** in `data/logs/` with timestamped name (e.g. `pipeline_historical_YYYY-MM-DD_HHMMSS.log`).
- **Write:** run type, params, BROKER1/2/3, per-symbol (or per-range) outcome and reason on failure, end summary (OK count, failed count, list of failures).
- **Return:** log path and failure count so CLI can print one-line summary and optional failure list to stdout.

Shared by both pipelines; no business logic beyond formatting and file I/O.

---

## 5. Key Interfaces (Contracts)

### 5.1 Bar (normalized)

Used by DB layer and broker adapters:

- `datetime`: str, IST, ISO (e.g. `2026-01-15T09:15:00+05:30`)
- `open`, `high`, `low`, `close`, `volume`: float (volume ≥ 0)

### 5.2 DB Layer (public)

- `gaps(symbol, interval, start_date, end_date) -> list[(start_dt, end_dt)]`
- `ranges_where_all_source_fyers(symbol, interval, start_date, end_date) -> list[(start_dt, end_dt)]`
- `missing_bars_in_range(symbol, interval, range_start, range_end) -> list[str]`  # datetimes
- `upsert_candles(symbol, interval, bars, source) -> None`
- `load_candles_from_db(tickers, start_date, end_date, interval) -> dict`

(Exact signatures can follow DESIGN §7 and §9; types can be refined in code.)

### 5.3 Broker Adapter (per broker)

- `fetch(symbol, interval, from_datetime, to_datetime) -> list[Bar]`  
  Raises or returns `[]` on failure/no data.

### 5.4 Config

- `get_project_root() -> Path`
- `get_db_path() -> Path`
- `get_logs_dir() -> Path`
- `get_stock_list_path() -> Path`
- `get_broker_order() -> tuple[str, str, str]`  # (BROKER1, BROKER2, BROKER3)
- `load_symbols() -> list[str]`

---

## 6. Data Flow (Summary)

**Historical:**

1. Config: root, BROKER1/2/3, symbol list.
2. For each symbol: DB → gaps + upgrade_ranges.
3. For each true gap: BROKER1 → BROKER2 → BROKER3 (first success) → normalize → upsert.
4. For each upgrade range: BROKER1 → BROKER2 only → if data: normalize → upsert.
5. Run log: per-symbol/range result + end summary.

**Intraday:**

1. Config: root, BROKER1/2/3, symbol list.
2. Range = 09:15–15:30 for date.
3. For each symbol: DB → missing_bars_in_range → BROKER1 → BROKER2 → BROKER3 → normalize → upsert.
4. Run log: same pattern.

**Algos:**

- When `DATA_SOURCE=database`: call `load_candles_from_db(...)` from `data_pipeline.db`; receive same dict shape as current broker fetch; rest of strategy unchanged.

---

## 7. Dependencies

- **Internal:** Pipeline and algos depend on `data_pipeline` (config, db, run_log). Algos depend only on `load_candles_from_db` and config for DB path.
- **External:** Python stdlib (sqlite3, pathlib, argparse, etc.), `python-dotenv` (or similar for .env), HTTP client for broker APIs (e.g. `requests`). No threading/async for v1.

---

## 8. Decisions and Deferrals

| Topic | Decision |
|-------|----------|
| **Threading / parallelism** | Parked. Symbols processed sequentially. Can introduce a bounded thread pool later (see DESIGN discussion) without changing DB or broker contracts. |
| **Async I/O** | Not used in v1. Sync HTTP and sequential execution. |
| **Database** | SQLite only; single file, single table `candles`. |
| **Broker order** | From .env only; no hardcoding in code. |
| **Algo integration** | Same data contract as current broker fetch; switch via `DATA_SOURCE=database`. |

---

## 9. Implementation Order (from RULEBOOK, aligned)

1. **Config** — root, .env, paths, symbol list.
2. **DB layer** — schema, gaps, upgrade_ranges, missing_bars_in_range, upsert, load_candles_from_db.
3. **Broker adapters** — base contract, Angel, Breeze, Fyers, normalize.
4. **Run log** — create file, write run start/result/summary.
5. **Pipeline Historical** — CLI, orchestration, use DB + brokers + run_log.
6. **Pipeline Intraday** — CLI, orchestration, use DB + brokers + run_log.
7. **Algo integration** — wire `load_candles_from_db` and `DATA_SOURCE=database` in backtest/algos.

This order keeps dependencies acyclic: config → db → brokers → run_log → pipelines → algo wiring.

---

*Reference: DATA_PIPELINE_DESIGN.md, RULEBOOK.md*
