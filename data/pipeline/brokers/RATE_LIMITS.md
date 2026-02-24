# Broker API rate limits (reference)

Use this when you see "limit reached", "rate limit", or "exceeding access rate" from Fyers/Angel/Breeze.

---

## Using only Fyers (or Breeze) in this project — leave Angel for another project

If you use **Angel in another project** and want this project to **not use Angel** (so Angel quota is free for the other app):

- **Option 1 — .env:** Set **`PIPELINE_BROKERS=fyers`** or **`PIPELINE_BROKERS=breeze,fyers`** (comma-separated, no spaces). Then intraday/historical will only try Fyers (or Breeze then Fyers).
- **Option 2 — .env (BROKER slots):** Set **`BROKER1=breeze`**, leave **`BROKER2`** empty, **`BROKER3=fyers`** so Angel is never used. Or set only BROKER3=fyers and leave BROKER1/BROKER2 empty (see `config.get_pipeline_brokers()`).
- **Option 3 — CLI:** Run with **`--brokers fyers`** or **`--brokers breeze,fyers`** each time.

With only Fyers (no Angel), **parallel mode** (Angel 1/3 + Fyers 2/3) is not used; the pipeline falls back to **sequential** (one symbol at a time, Fyers only). That’s fine and avoids touching Angel.

---

## Fyers

- **Overall:** **10,000 API requests per day** (shared across all endpoints).
- **History API:** Each `fyers.history()` call **counts** toward the 10k limit. "Unlimited stocks" in docs means no cap on *number of symbols*, not that history is exempt.
- **Typical cause of "limit reached":** Many symbols × many runs (e.g. intraday every 15 min for 200 symbols = 200 calls per run; 50 runs ≈ 10k).

**If you hit the limit:** Reduce symbols per run, increase `--every` (e.g. 15 → 30 min), or use another broker (Angel/Breeze) for part of the symbols.

---

## Angel One (SmartAPI)

- **Candle data (`getCandleData`):** 3 per second, **180 per minute**, 5,000 per hour.
- **Other endpoints:** e.g. market quote 10/sec, 500/min; orders 20/sec, 500/min.
- This repo throttles Angel with **2 seconds** between calls (`ANGEL_MIN_INTERVAL` in `angel.py`) to avoid "exceeding access rate".
- On **TooManyRequests (AB1004)** the pipeline disables Angel for the rest of the day and uses Fyers.

---

## Breeze (ICICI Direct)

- **100 calls per minute**, **5,000 calls per day** (as per ICICI Direct community; exact limits may vary, check latest Breeze docs).
- **200 stocks × 15m:** Yes. One API call per symbol; 200 calls at 100/min → ~2 minutes. This repo **throttles Breeze** (~0.65 s between calls) so 200 symbols stay under 100/min. Daily 5,000 limit allows 25 such runs (200×25 = 5,000).

---

## Pipeline tips

- Use **`--skip-existing`** so you don’t re-fetch ranges you already have (saves calls).
- Use **parallel** with Angel + Fyers so load is split (Angel 1/3, Fyers 2/3).
- For intraday, **`--every 15`** or **`--every 30`** reduces how often you hit history APIs.
