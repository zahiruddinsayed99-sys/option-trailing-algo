# SwingPilot V2.4 Pre-Trade Decision Cockpit — Technical Spec & API Contract

> **Backend:** Python 3.12 + FastAPI + Pydantic v2 + Read-Only OpenAlgo (`?mode=ro` SQLite + `BrokerAdapter` read-only methods)  
> **Frontend:** Angular 19 (Standalone Components + Signals + OnPush ChangeDetection)  
> **Workspace Target:** `web_app/backend/` & `web_app/frontend/`

---

## 1. FastAPI Backend Directory Layout

```text
web_app/
├── backend/
│   ├── __init__.py
│   ├── main.py                  # FastAPI app, CORS, router registration, lifespan
│   ├── config.py                # V2.4 constants (VIX threshold=16, tiers, stock list, TTLs)
│   ├── schemas.py               # Pydantic v2 request/response models (pure stdlib fallback if needed)
│   ├── cache.py                 # Thread-safe TTL cache (3s–15s) + single-flight per-key lock
│   ├── services/
│   │   ├── __init__.py
│   │   ├── symbol_master.py     # Read-only OpenAlgo SQLite (`symtoken`) resolver
│   │   ├── regime.py            # INDIAVIX <= 16 + DTE == 0 routing & 15-symbol spot ranker
│   │   ├── screener.py          # Paginated ATM±5 batch scanner & <=6K/<=8K/<=10K waterfall
│   │   ├── setup_gate.py        # Stage 2 Direction Lock, Stage 3 4/4 Gate, 3m shadow replay
│   │   └── risk_math.py         # Structural SL, R-ladder ticket, late-entry SL & reward-room math
│   └── routers/
│       ├── __init__.py
│       ├── screener.py          # GET /api/screener/regime, GET /api/screener/batch
│       └── setup.py             # POST /api/setup/evaluate, /late-entry, /shadow-replay
└── frontend/                    # Angular 19 Standalone + Signals cockpit (Phase 2)
```

---

## 2. TTL Cache & Single-Flight Lock Design (`cache.py`)

To guarantee **sub-2s latency** and **zero 429 rate-limit bursts** when the Angular UI polls or triggers rapid clicks:

1. **Tiered Monotonic TTLs:**
   - **Spot & VIX Regime (`regime:spot_ranker`):** `15.0s` TTL (1 `multiquotes` call for 15 symbols).
   - **Option Chain Batch (`batch:{batch_idx}` or `symbol:{sym}`):** `5.0s` TTL (protects against double-clicks while keeping premiums fresh).
   - **Quote / Depth Probe (`quote:{exchange}:{symbol}`):** `3.0s` TTL.
   - **3m Intraday Bars (`bars:{exchange}:{symbol}:{interval}`):** `15.0s` TTL.
   - **SQLite Symbol Master (`symmaster:{exchange}:{name}`):** `120.0s` TTL (contracts do not change intraday).
2. **Single-Flight Lock (`SingleFlightTTLCache`):**
   - Each cache key has a dedicated `threading.Lock` (or `asyncio.Lock` for async callers) stored in a weak/bounded lock map guarded by a global mutex.
   - On cache miss, only **one** caller executes the loader (`fetcher()`), populates `(expires_at, value)`, and releases the lock; concurrent callers for the same key wait on the key's lock and immediately read the freshly populated cache entry.
   - **Error / 429 Safety:** Failed or `None` fetches are **not** cached; if `BrokerAdapter.is_rate_limited()` is active, stale cached data (marked `stale=True`) is returned if available, otherwise an HTTP `429` / `degraded` status is returned cleanly.

---

## 3. API Contract & Pydantic Schemas

### 3.1 `GET /api/health`
Returns backend readiness, OpenAlgo mode (`SIMULATION` / `OPENALGO`), SQLite symbol master availability, and rate-limit status.

### 3.2 `GET /api/screener/regime`
Fetches `INDIAVIX`, `NIFTY`, `SENSEX`, and 12 curated liquid stocks (`RELIANCE`, `INFY`, `TCS`, `HDFCBANK`, `ICICIBANK`, `SBIN`, `AXISBANK`, `BAJFINANCE`, `BHARTIARTL`, `LT`, `NTPC`, `SUNPHARMA`) in **1 `multiquotes` call** (`15s` TTL cache).

**Response (`RegimeResponse`):**
- `timestamp_ist: str`
- `vix: float`
- `vix_regime: Literal["LOW_VOL_LE_16", "HIGH_VOL_GT_16"]`
- `indices: list[IndexRegimeStatus]` — for each of `NIFTY`, `SENSEX`:
  - `symbol`, `spot`, `expiry`, `dte`, `lot_size`, `blocked: bool` (`True` when `dte == 0`), `eligible: bool`, `reason: str`
- `routing_mode: Literal["INDEX_AND_STOCKS", "STOCKS_ONLY", "STOCKS_PRIORITY_INDEX_IF_LE_10K"]`
- `ranked_stocks: list[RankedStockSpot]` — sorted descending by `abs(day_change_pct)`
- `total_stock_batches: int` (`ceil(len(ranked_stocks) / 2)`)
- `cache_hit: bool`

### 3.3 `GET /api/screener/batch`
Query params: `batch: int = 0`, `symbol: str | None = None`, `tier: int | None = None` (`6000 | 8000 | 10000`).

- `batch == 0` (and `symbol is None`): scans eligible indices (`NIFTY` / `SENSEX`, skipping `DTE == 0`).
- `batch >= 1`: scans **strictly 2 stocks** from `ranked_stocks[(batch-1)*2 : batch*2]`.
- `symbol != None`: scans that single stock/index immediately.
- Scans strictly **11 rows (`ATM - 5` to `ATM + 5`)** per underlying.
- Evaluates CE and PE independently across the progressive waterfall:
  1. `<= ₹6,000` (`TIER_6K`)
  2. `<= ₹8,000` (`TIER_8K`)
  3. `<= ₹10,000` (`TIER_10K`)
  - Rejects `> ₹10,000`.
  - For stocks, enforces `MIN_DTE >= 4`, OTM distance `<= 3.5%`, `volume > 0`, and spread `<= 2.5%` or `<= ₹1.50`.

**Response (`ScreenerBatchResponse`):**
- `batch: int`, `has_next: bool`, `underlyings: list[UnderlyingChainBatch]`
  - Each `UnderlyingChainBatch` includes `underlying`, `exchange`, `spot`, `atm_strike`, `expiry`, `dte`, `lot_size`, `strike_step`, `selected_tier` (`6000 | 8000 | 10000 | None`), `rows` (11 `StrikeRow` items with CE/PE `StrikeContractQuote`), and `best_ce` / `best_pe` per tier.

### 3.4 `POST /api/setup/evaluate`
**Request (`SetupEvaluateRequest`):**
- `underlying: str`, `underlying_exchange: str`
- `ce_symbol: str`, `pe_symbol: str`, `option_exchange: str`
- `lot_size: int`, `entry_time_ist: str | None = None`

**Response (`SetupEvaluateResponse`):**
- `direction_lock: Literal["CE", "PE", "NONE"]`
- `blocked_side: Literal["CE", "PE", "BOTH"]`
- `lock_reason: str`
- `spot_indicators: IndicatorSnapshot` (`vwap`, `ema9`, `ema21`, `ext_pct`, `close`)
- `ce_indicators: IndicatorSnapshot | None`
- `pe_indicators: IndicatorSnapshot | None`
- `gate_passed: bool` (`True` iff within `09:20–14:45 IST` and 4/4 closed-bar conditions pass)
- `conditions: list[GateCondition]` (`Trading Window`, `Trend Aligned`, `Pullback Rejection (9/21 EMA)`, `Extension Guard`, `Closed-Bar Volume Expansion`)
- `ticket: OrderTicket | None` (`symbol`, `side`, `qty`, `entry_ref`, `stop_loss`, `risk_per_unit`, `max_risk_inr`, `target_1r`, `target_2r`, `sl_rule`)

### 3.5 `POST /api/setup/late-entry`
**Request (`LateEntryRequest`):**
- `symbol: str`, `trigger_price: float`, `current_ltp: float`, `structural_sl: float`, `lot_size: int`, `target_2r: float`

**Response (`LateEntryResponse`):**
- `late_entry_sl: float`, `risk_per_unit: float`, `max_risk_inr: float`, `sl_distance_pct: float`
- `reward_to_2r: float`, `reward_risk_ratio: float`
- `verdict: Literal["ACCEPTABLE", "SKIP_POOR_RR", "INVALID_SL"]`, `reason: str`

### 3.6 `POST /api/setup/shadow-replay`
Accepts deterministic `3m` bar arrays (`spot_bars`, `ce_bars`, `pe_bars`, `lot_size`) and replays closed bars chronologically to emit step-by-step `DirectionLock` and `GateTriggered` events for offline verification.

---

## 4. Angular 19 Frontend Architecture (`web_app/frontend/`)

### 4.1 Standalone + Signals State Store (`CockpitStore`)
- `regime = signal<RegimeResponse | null>(null)`
- `activeBatch = signal<number>(0)`
- `batchData = signal<ScreenerBatchResponse | null>(null)`
- `selectedTier = signal<6000 | 8000 | 10000>(6000)`
- `selectedPair = signal<{ underlying: string; ce: string; pe: string; lotSize: number } | null>(null)`
- `setupState = signal<SetupEvaluateResponse | null>(null)`
- `audioEnabled = signal<boolean>(true)`
- Computed signals (`computed()`): `filteredStrikes`, `isTriggered` (`setupState()?.gate_passed === true`), `copyableTicketText`.

### 4.2 Single-Screen 3-Column Layout
1. **Top Regime Bar (`RegimeBarComponent`):** `India VIX` badge (`<= 16` green / `> 16` amber), `NIFTY` & `SENSEX` `DTE` chips (`DTE == 0` red `BLOCKED`), `OpenAlgo: UP(200)` status pill, and `Batch 0 (Index)` / `Next 2 Stocks` / `Symbol Search` controls.
2. **Left Column (`StrikeGridComponent`):** Budget tier tabs (`<= ₹6K`, `<= ₹8K`, `<= ₹10K` with auto-selected waterfall badge) + 11-row `ATM ± 5` table (`CE LTP`, `1-Lot ₹`, `Strike`, `PE LTP`, `1-Lot ₹`) with 1-click pair selection.
3. **Center Column (`DirectionLockComponent`):** Underlying Spot vs `VWAP`/`9EMA`/`21EMA` + CE vs PE premium strength comparison -> locks **1 direction (`CE` or `PE`)** and visually dims/blocks the opposite side.
4. **Right Column (`SetupGateComponent`):** 4/4 closed-bar checklist + `09:20–14:45 IST` window badge, Web Audio API chime (`AudioContext` oscillator on transition `false -> true`), Green `ENTRY TRIGGERED` banner, Late-Entry SL calculator drawer, and 1-click **Copy Ticket** button.
