# Nix2B Bullish Swing — Higher High (H → HH)

Pattern: **High (H)** then **Higher High (HH)** with a swing in between.

## Rules

1. **Step 1 – High (H)**  
   - Candle **high** is greater than the high of the **last 5 candles** (`H_LOOKBACK = 5`).  
   - **No candle** in the **previous 20 bars** has high ≥ H’s high (`H_NO_HIGHER_BEFORE = 20`), so H is a clean new high.

2. **H as tip (down leg)**  
   - **Swing down:** at least **5 consecutive** candles immediately after H where each has **high and close below H’s high**.  
   - In that down leg, at least **5 candles** must have **close below H’s low** (`MIN_CLOSES_BELOW_H_LOW = 5`), so H is a clear “tip” and the pullback goes below H’s low.

3. **H candidates and zones**  
   - All bars that pass Step 1 and the down-leg rules are **H candidates**.  
   - Candidates within **H_ZONE_BARS** (e.g. 10) of each other form one **zone**; the **last (rightmost)** bar in the zone is taken as H (e.g. 10:15 instead of 09:30 in the same zone).

4. **Between H and HH**  
   - At least **15 candles** between H and HH (`MIN_CANDLES_BETWEEN_H_AND_HH = 15`).

5. **Step 2 – Higher High (HH)**  
   **First** bar (in time) that **breaks** H’s high: `HH.high > H.high`. HH may close above H’s high.

6. **Invalidation**  
   If the **next** or **next-to-next** candle after HH **closes above HH’s high**, the pattern is invalid and **not** added.

7. **Outermost**  
   When multiple H–HH zones overlap in time, only **outermost** ones are kept (no signal whose H–HH span is strictly inside another’s).

## Data

- **Symbols:** `stock_list.txt` (project root)
- **OHLCV:** `data/ohlcv15.db` (15m interval by default)
- **Dates:** `--start` and `--end` (YYYY-MM-DD)

## Run

From **project root**:

```bash
python Backtest/nix2b_HH/run_backtest.py
python Backtest/nix2b_HH/run_backtest.py --start 2025-06-01 --end 2025-12-31
python Backtest/nix2b_HH/run_backtest.py --out Backtest/nix2b_HH/signals.csv
```

## Config

Edit `config.py`: `START_DATE`, `END_DATE`, `INTERVAL`, `H_LOOKBACK`, `H_NO_HIGHER_BEFORE`, `MIN_CANDLES_BETWEEN_H_AND_HH`, `MIN_SWING_DOWN`, `MIN_CLOSES_BELOW_H_LOW` (tip rule), `H_ZONE_BARS` (cluster and take last H), `MIN_CANDLES_UP_TO_HH`, `HH_INVALIDATE_BARS_AFTER`.
