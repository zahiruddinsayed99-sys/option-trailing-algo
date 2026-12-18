# SwingPilot V2.4 Pre-Trade Decision Cockpit — Code Readiness & Gap Analysis

> **Audit Scope:** Read-only inspection of `tools/chain_snapshot.py`, `tools/manual_copilot.py`, `broker_adapter.py`, `docs/copilot_v2_blueprint.md`, and OpenAlgo's local SQLite symbol master (`openalgo/db/openalgo.db` via `?mode=ro`).  
> **Safety Note:** Zero live OpenAlgo/Fyers calls made; zero existing engine or log files modified.

---

## 1. Executive Summary

The existing CLI tools (`tools/chain_snapshot.py` and `tools/manual_copilot.py`) and `BrokerAdapter` (`broker_adapter.py`) already implement ~55% of the low-level primitives needed for the V2.4 Pre-Trade Decision Cockpit (11-row `ATM ± 5` grid, `multiquotes` chunking with 429 cooldowns, `3m` closed-bar VWAP/9EMA/21EMA/Vol-Ratio math, and R-multiple SL logic).

However, **6 critical V2.4 capabilities are missing** and must be built cleanly under `web_app/backend/`:
1. **OpenAlgo SQLite Symbol Master Lookup** (`lot_size`, `expiry`, `strike_step`, exact contract symbols for stock & index options).
2. **`DTE == 0` Hard Block** for indices (`NIFTY`, `SENSEX`, holiday-shifted expiries).
3. **`India VIX <= 16` + DTE Underlying Routing** (`INDIAVIX` quote fetch, regime classification, stock prioritization).
4. **Paginated `ATM ± 5` Batches & Progressive Budget Waterfall** (`<= ₹6K -> <= ₹8K -> <= ₹10K`, max 2 underlyings/batch, stock liquidity/OTM/spread filters).
5. **Deterministic `3m` Shadow Replay & Strict Stage 2/3 Gate** (time window `09:20–14:45 IST`, CE vs. PE direction lock, 4/4 closed-bar conditions).
6. **On-Demand Late-Entry SL & Reward-Room Math** (recomputing structural SL, max ₹ risk, +1R/+2R targets when entering after a trigger).

---

## 2. Reusable Primitives vs. Gaps (Module-by-Module)

### 2.1 `tools/chain_snapshot.py` (449 lines)

| Existing Function / Constant | Status | Reuse in V2.4 | Gap / Limitation |
|---|---|---|---|
| `INDEX_SPECS` (L27–49) | Partial | `spot_exchange` (`NSE_INDEX`, `BSE_INDEX`), `opt_exchange` (`NFO`, `BFO`), fallback `step` | Hardcodes `lot_size` (`NIFTY=65`, `SENSEX=20`, `BANKNIFTY=30`) and `weekday`. **Gap:** `SENSEX` lot size changes to `25` starting `07-JAN-27` in OpenAlgo DB; stock options have no entry at all. |
| `normalize_expiry()` (L52–58) | Reuse | Converts `'17-DEC-26'`, `'17DEC26'`, `'2026-12-17'` -> `'17DEC26'` | Needs companion parser to `datetime.date` for exact `DTE` calculation (`(expiry_date - today_ist).days`). |
| `resolve_expiry_and_lot()` (L72–125) | Replace | Calendar fallback pattern | Uses `min_dte=2` default and reads `logs/active_options_config.json`. **Gap:** Must query OpenAlgo SQLite `symtoken` directly, enforce `DTE >= 1` (hard block `DTE == 0`) for indices and `MIN_DTE >= 4` for stock options. |
| `round_to_atm()` (L142–143) | Reuse | `int(round(spot / step) * step)` | For stock options with non-uniform or decimal strikes in `symtoken`, should snap to nearest actual strike in `symtoken` rather than assuming fixed step. |
| `fetch_pair_quotes()` (L164–204) | Adapt | Batches `10` symbols per `multiquotes` call with retry | Uses blocking `time.sleep(1.6)` and `time.sleep(2.5 * (attempt + 1))` — **unacceptable for sub-2s FastAPI endpoints**. Replace with async/single-flight TTL cache + 10–12 symbol chunks without multi-second sleeps. |
| `find_nearest_pair()` (L207–236) | Adapt | Evaluates CE and PE independently for `1-Lot Cost` | Only finds single nearest pair to a fixed `target_val`. **Gap:** V2.4 requires progressive waterfall (`<= 6,000` -> `<= 8,000` -> `<= 10,000`), OTM cap (`<= 3.5%`), volume/spread checks, and returning all qualifying strikes in `ATM ± 5`. |

### 2.2 `tools/manual_copilot.py` (325 lines)

| Existing Function | Status | Reuse in V2.4 | Gap / Limitation |
|---|---|---|---|
| `resolve_exchange()` (L36–45) | Reuse | Maps `NIFTY`/`SENSEX` -> `NSE_INDEX`/`BSE_INDEX`, `CE`/`PE` -> `NFO`/`BFO`, stocks -> `NSE` | Sufficient as-is; can also cross-verify against `symtoken.exchange`. |
| `compute_indicators()` (L67–147) | Reuse (Core) | Separates forming bar from `closed_bars`, computes `EMA(9)`, `EMA(21)`, session `VWAP` (volume-free for `*_INDEX`), `vol_ratio` vs 20-bar SMA, `ext_pct`, `prev_low`, `prev_high`, `bullish_candle`, `bearish_candle` | **Gap 1:** `closes` includes the forming bar (`calc_bars`) while `closed_bars` excludes it — V2.4 Stage 3 requires strictly **closed-bar** evaluation for all 4 gate conditions.<br>**Gap 2:** No pullback-rejection check at `9/21 EMA` and no deterministic historical replay (bar-by-bar evaluation over today's `3m` bars). |
| `fetch_snapshot()` (L150–164) | Adapt | Checks `adapter.is_rate_limited()`, fetches quote + `3m` intraday history | Direct uncached REST calls; V2.4 wraps this with a `15s` TTL cache + single-flight lock. |
| `run_scan()` (L167–208) | Replace | Reference logic for `ltp > vwap and e9 > e21` | Prints to stdout; only checks spot/single symbol, does **not** cross-check underlying spot + selected CE + selected PE together for Stage 2 Direction Lock. |
| `evaluate_position()` (L211–269) | Adapt | R-multiple math (`risk_per_unit = max(entry - sl, entry * 0.05)`), `+1R` breakeven, `+1.5R`/`+2R` trail | Designed for post-entry CLI tracking. **Gap:** Needs **pre-entry** R-ladder ticket generation and **on-demand late-entry SL & reward-room math** (e.g., checking if entering late still leaves adequate reward room before `+1R`/`+2R` and computing structural SL). |

### 2.3 `broker_adapter.py` (1,808 lines)

| Method / Feature | Status | Notes for V2.4 Integration |
|---|---|---|
| `get_quote(symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=False)` (L746) | Reuse (Read-Only) | Safe read-only quote fetch with WS cache + REST fallback. |
| `get_multiquotes(symbols, exchange="NSE")` (L919–1005) | Reuse (Read-Only) | Supports mixed-exchange list of `{"symbol": ..., "exchange": ...}` dicts up to 50 symbols per call; parses `ltp`, `bid`, `ask`, `low`, `volume`. |
| `fetch_intraday_history(symbol, exchange="NSE", interval="3m", ...)` (L1007–1060) | Reuse (Read-Only) | Returns normalized `[{"timestamp", "open", "high", "low", "close", "volume"}]` list. |
| `fetch_on_demand_depth(symbol, exchange)` (L1154–1211) | Reuse (Read-Only) | Fetches top-of-book `bid`/`ask` when `multiquotes` lacks depth, with 429 guard. |
| `is_rate_limited()` (L696) | Reuse | Cross-process 429 cooldown check (`REST_RATE_LIMIT_LOCK_PATH`). |
| `place_*` / `cancel_*` / `modify_*` (L1307–1692) | **FORBIDDEN** | V2.4 is strictly read-only; never instantiate or invoke order-mutation methods. |

---

## 3. OpenAlgo SQLite Symbol Master Schema (`openalgo.db`)

Inspected `file:/home/zahsay/trading-projects/openalgo/db/openalgo.db?mode=ro` in read-only mode.

### 3.1 `symtoken` Table Schema
```sql
CREATE TABLE symtoken (
  id INTEGER PRIMARY KEY,
  symbol VARCHAR NOT NULL,        -- e.g. 'NIFTY05JAN2720400CE', 'RELIANCE23FEB27680CE'
  brsymbol VARCHAR NOT NULL,      -- e.g. 'NSE:NIFTY2710520400CE', 'NSE:RELIANCE27FEB680CE'
  name VARCHAR,                   -- Underlying name: 'NIFTY', 'SENSEX', 'RELIANCE', 'INFY'
  exchange VARCHAR,               -- 'NFO', 'BFO', 'NSE', 'BSE', 'NSE_INDEX', 'BSE_INDEX'
  brexchange VARCHAR,
  token VARCHAR,
  expiry VARCHAR,                 -- Format: 'DD-MMM-YY' e.g. '15-DEC-26', '29-DEC-26'
  strike FLOAT,                   -- Strike price as float e.g. 20400.0, 680.0
  lotsize INTEGER,                -- Dynamic lot size e.g. 65 (NIFTY), 20/25 (SENSEX), 400/500 (INFY)
  instrumenttype VARCHAR,         -- 'CE', 'PE', 'FUT', 'EQ' (NOT 'OPTIDX'/'OPTSTK'!)
  tick_size FLOAT,                -- e.g. 0.05
  contract_value FLOAT
);
```

### 3.2 Key Schema Findings & Gotchas
1. **`instrumenttype` values are `'CE'` and `'PE'`** (not `'OPTIDX'` or `'OPTSTK'`). Querying `instrumenttype IN ('CE', 'PE')` is mandatory.
2. **Stock options appear in both `NFO` and `BFO`**: e.g., `RELIANCE` has `29-DEC-26` (`NFO`) and `31-DEC-26` (`BFO`). Stock option queries **must filter `exchange = 'NFO'`** explicitly (and `SENSEX` must filter `exchange = 'BFO'`, `NIFTY` `exchange = 'NFO'`).
3. **Lot sizes vary by expiry**:
   - `SENSEX`: `lotsize = 20` through `31-DEC-26`, changing to `lotsize = 25` from `07-JAN-27` onward.
   - `INFY`: `lotsize = 400` through `31-DEC-26`, changing to `lotsize = 500` from `25-JAN-27` onward.
   - Therefore `lotsize` **must be resolved per `(name, exchange, expiry)`**, never hardcoded per underlying.
4. **Companion Tables Available**: `market_holidays` (`holiday_date`, `description`, `holiday_type`, `year`) and `qty_freeze` (`exchange`, `symbol`, `freeze_qty`) are also present in `openalgo.db` and can be queried read-only if needed.

---

## 4. Missing V2.4 Capabilities & Remediation Plan

| # | Missing Capability | Target Module (`web_app/backend/`) | Implementation Summary |
|---|---|---|---|
| 1 | SQLite Symbol Master Service | `services/symbol_master.py` | Read-only `?mode=ro` SQLite connector with `60s–300s` in-memory cache; resolves valid expiries (`DTE >= 1` index, `MIN_DTE >= 4` stock), dynamic `lotsize`, exact `ATM ± 5` strike list, and inferred `strike_step`. |
| 2 | `DTE == 0` Block & `VIX <= 16` Routing | `services/regime.py` | Fetches `INDIAVIX`, `NIFTY`, `SENSEX` + 12 curated stocks in 1 `multiquotes` call (`15s` TTL); blocks `DTE == 0` indices; routes `VIX <= 16` vs `VIX > 16` (`DTE > 2` vs `1 <= DTE <= 2`). |
| 3 | Paginated Screener & Waterfall | `services/screener.py` | `batch=0` (eligible indices) and `batch>=1` (2 ranked stocks/click); `ATM ± 5` 11-row grid; `<=6K -> <=8K -> <=10K` progressive waterfall; stock `<=3.5%` OTM, `volume > 0`, spread (`<=2.5%` or `<= ₹1.50`) filters. |
| 4 | Stage 2/3 Setup Gate & Shadow Replay | `services/setup_gate.py` | Evaluates Spot + CE + PE `3m` closed bars (`15s` TTL); locks CE or PE; enforces `09:20–14:45 IST` + 4/4 conditions; supports deterministic bar-by-bar shadow replay on historical/mocked `3m` bars. |
| 5 | Late-Entry SL & Reward-Room Math | `services/risk_math.py` | Computes structural SL (`min(vwap, prev_low, entry * 0.75)` capped at `25%` max SL), late-entry SL distance, max ₹ risk per lot, `+1R`/`+2R` targets, and reward-room ratio check. |
| 6 | TTL Cache + Single-Flight Lock | `cache.py` | Thread-safe/async TTL cache (`3s–15s`) with per-key single-flight lock so concurrent UI polls never stampede OpenAlgo. |
