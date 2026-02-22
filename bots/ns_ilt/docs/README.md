# NS ILT — Live Algo (Day-Extreme)

- **Strategy:** Hammer/doji at day low (buy at hammer high), shooting star/doji at day high (sell at star low). Same as `Backtest/ns_ilt/ns_ilt_backtest_day_extreme.py`.
- **Design:** See [DESIGN_AND_ARCHITECTURE.md](DESIGN_AND_ARCHITECTURE.md).
- **Step-by-step flow:** See [LIVE_ALGO_STEPS.md](LIVE_ALGO_STEPS.md).
- **Logic cross-check (beginner-friendly):** See [LIVE_ALGO_STEP_BY_STEP.md](LIVE_ALGO_STEP_BY_STEP.md).

## Run (from project root)

```bash
# Dry run: no real orders, only log what would be placed
set DRY_RUN=1
python -m bots.ns_ilt.live_algo

# Live: place bracket orders (implement order._place_bracket_* for your broker)
set DRY_RUN=0
set BROKER=fyers
python -m bots.ns_ilt.live_algo
```

## Env

| Variable   | Use |
|-----------|-----|
| `DRY_RUN` | 1/true/yes = log orders only, no broker call |
| `USE_DB`  | 1 = load today’s data from SQLite (data/ohlcv15.db) |
| `BROKER`  | fyers \| angel (for order placement and data if not USE_DB) |

## Bracket order

Implement `_place_bracket_angel` and `_place_bracket_fyers` in `bots/order.py` to place real bracket orders (entry + SL + target) with your broker API.
