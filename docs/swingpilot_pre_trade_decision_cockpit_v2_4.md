# SwingPilot Pre-Trade Decision Cockpit (`V2.4` Consolidated Master Blueprint)

> **Version:** `V2.4` (Consolidated Master Spec — Tools Upgrade + FastAPI Backend + Angular 19 UI)  
> **Target Repository:** `option-trailing-algo`  
> **Execution Mode:** Strictly Read-Only Decision & Setup-Trigger Cockpit (Zero Order Execution, Zero Engine State Mutation, Zero Chart Re-Development)

---

## 1. Executive Summary & Design Philosophy

SwingPilot Pre-Trade Cockpit solves three core manual option-buying challenges within a strict **`₹5,000 – ₹10,000` (1-Lot)** capital envelope without re-building broker terminal features (charts, order entry, GTT/trailing management):
1. **Regime-Aware Underlying & Affordable Strike Discovery:** Automatically blocks indices on their expiry day (`DTE == 0`), routes to liquid SENSEX-30/NIFTY-50 stock options when `India VIX > 16` and `Index DTE > 2`, and hunts affordable strikes via a fast, paginated **11-row (`ATM ± 5`)** progressive waterfall (`<= ₹6K -> <= ₹8K -> <= ₹10K`).
2. **Unbiased CE vs. PE Direction Lock & Quick Strike Inspector:** Eliminates directional guessing and FOMO by evaluating both underlying and option premium structure (`Session VWAP`, `9/21 EMA`, `Volume SMA20`) and replaying closed `3m` intraday bars to show exact virtual 1-lot lifecycle state.
3. **Closed-Bar Entry Trigger & On-Demand Late-Entry Evaluator:** Fires an audio chime + copyable execution ticket (`Entry`, `SL`, `+1R`, `+2R`) on fresh setup triggers, and provides an on-demand **"Check Late-Entry Eligibility"** drawer for already-running moves (`+0.1R` to `< +1.75R`) with recalculated structural SL and budget validation.

---

## 2. Supporting CLI Tools Upgrade Plan (Single Source of Truth)

Before building the FastAPI layer, `tools/chain_snapshot.py` and `tools/manual_copilot.py` will be upgraded as **importable pure-function core modules** (preserving 100% backward compatibility with existing CLI flags).

### 2.1 `tools/chain_snapshot.py` (`V1` -> `V2` Upgrades)
| Gap in Current V1 | Required V2 Upgrade |
| :--- | :--- |
| Hardcoded `NIFTY`, `SENSEX`, `BANKNIFTY` only | Add **Stock Options (`NFO`)** support via OpenAlgo SQLite symbol master (`db/openalgo.db` -> `symtoken`) to auto-resolve `expiry`, `lot_size`, and `strike_step` with `0` extra REST calls. |
| Hardcoded static lot sizes (`20`, `65`, `30`) | Read dynamic `lot_size` per contract directly from OpenAlgo symbol master (handles SEBI periodic lot revisions automatically). |
| No liquidity / spread / OTM distance guard | Add `filter_eligible_strikes()` enforcing: `Bid-Ask Spread <= 2.5%` (or `<= ₹1.50`), `Volume > 0`, OTM distance `<= 3.5%` from spot (for stocks), and `MIN_DTE >= 4` for stock options (avoiding physical-delivery margin window). |
| Single-tier `--target-capital` | Add `evaluate_budget_waterfall()` evaluating independent CE and PE affordability across `<= ₹6,000`, `<= ₹8,000`, and `<= ₹10,000` tiers in memory on the `11-row` (`ATM ± 5`) grid. |
| Monolithic CLI output only | Expose clean library functions (`get_regime_and_ranked_spots()`, `scan_batch_11row()`) returning structured Python dicts/dataclasses for FastAPI. |

### 2.2 `tools/manual_copilot.py` (`V1` -> `V2` Upgrades)
| Gap in Current V1 | Required V2 Upgrade |
| :--- | :--- |
| Evaluates only current bar snapshot | Add **`replay_intraday_lifecycle()`** (`09:20 IST` to latest closed `3m` bar) to detect the active Pullback-Rejection signal bar and track 1-lot virtual state (`NO_SETUP`, `TREND_ALIGNED`, `WAITING_FOR_ENTRY`, `ENTRY_TRIGGERED`, `RUNNING_VIRTUAL`, `RUNNING_PROFIT`, `SL_HIT`). |
| No natural-language contract resolver | Add **`resolve_contract_query()`** parsing inputs like `"nifty 26000 ce"`, `"sensex 85000 pe"`, or `"infy 1220 ce"` into exact broker symbol, exchange, and `lot_size`. |
| Single-contract evaluation only | Add **`compare_ce_pe_pair()`** comparing Underlying Spot (`VWAP`, `9/21 EMA`) + CE vs. PE strength to lock 1 winning direction and block the losing side. |
| No late-entry continuation evaluator | Add **`evaluate_late_entry()`** computing recalculated structural SL (`max(9 EMA, Latest 3m Higher-Low)`), max SL `%` cap, live 1-lot affordability (`<= ₹10,000`), and remaining room to original `+2R` (`>= 1.25x` new risk). |

---

## 3. Locked Business, Market & Rate-Limit Rules

1. **Zero Expiry-Day Index Trading (`DTE == 0` Hard Block):**
   - Any index whose active expiry has `DTE == 0` (e.g., NIFTY on Tuesday, SENSEX on Thursday, or holiday-shifted expiry day) is strictly blocked (`NO TRADE`). Non-expiring indices (`DTE >= 1`) and eligible stock options remain active.
2. **India VIX (`<= 16`) & DTE Underlying Routing:**
   - **`INDIAVIX <= 16` & `Index DTE >= 1` (including `DTE > 2`):** Index (`NIFTY`, `SENSEX`) + Liquid Stock Options are both eligible.
   - **`INDIAVIX > 16` & `Index DTE > 2`:** Index skipped (costly premiums); automatically route to Liquid Stock Options.
   - **`INDIAVIX > 16` & `1 <= Index DTE <= 2`:** Stocks prioritized; Index included only if an `ATM ± 5` strike fits `<= ₹10,000`.
3. **Curated Liquid Stock Universe & F&O Ban Guard:**
   - Curated Top 12 SENSEX-30 / NIFTY-50 liquid F&O stocks: `RELIANCE`, `INFY`, `TCS`, `HDFCBANK`, `ICICIBANK`, `SBIN`, `AXISBANK`, `BAJFINANCE`, `BHARTIARTL`, `LT`, `NTPC`, `SUNPHARMA` (plus single-ticker custom search).
   - Auto-exclude any stock in NSE F&O Ban (`MWPL > 95%`) or with `DTE < 4`.
4. **Performance-First Paginated Batching (Zero HTTP 429 / Sub-2s Latency):**
   - **No mass multi-stock scans.**
   - **Regime & Spot Ranker (`1` `multiquotes` call for `15` spot symbols, cached `15s`):** Fetches `INDIAVIX` + `NIFTY` + `SENSEX` + `12` stock spots and ranks stocks by intraday `|Day % Change|`.
   - **Paginated Strike Hunt (`Max 2 Underlyings per Click`):**
     - `Batch 0`: Eligible Indices (`NIFTY` / `SENSEX`).
     - `Batch 1, 2, 3...`: **Strictly 2 top-moving stocks per click** (`2 × 11 rows = 44 contracts max`, fetched in `10–12` symbol chunks). Users click **"Find Next Batch"** (`~1.0–1.8s` response) to scan subsequent pairs without overloading OpenAlgo/Fyers.
5. **Progressive 3-Tier Budget Waterfall (`<= ₹6K` -> `<= ₹8K` -> `<= ₹10K`):**
   - Computed in memory (`0 ms` extra API calls) on each fetched batch:
     - **Tier 1 (`<= ₹6,000`)** -> **Tier 2 (`<= ₹8,000`)** -> **Tier 3 (`<= ₹10,000`)** -> **`> ₹10,000` Rejected**.
   - Auto-selects the lowest tier with matches, with 1-click UI pills to inspect higher tiers up to `₹10K`.
6. **Trading Session Window Guard:**
   - Setup entry triggers active strictly between **`09:20 IST` and `14:45 IST`** (blocks opening 5-min noise and late-session gamma/liquidity drop-off).

---

## 4. Technical Architecture (`FastAPI + Angular 19`)

```text
option-trailing-algo/
├── broker_adapter.py                  # Existing (untouched)
├── tools/
│   ├── chain_snapshot.py              # Upgraded V2 library + CLI (symbol master, 11-row batch, waterfall)
│   └── manual_copilot.py              # Upgraded V2 library + CLI (CE/PE compare, shadow replay, late-entry)
├── web_app/
│   ├── backend/                       # FastAPI (Python 3.12, existing venv, port 8000)
│   │   ├── main.py                    # App entry, CORS, OpenAlgo health & rate-limit status
│   │   ├── schemas.py                 # Pydantic request/response models
│   │   ├── cache.py                   # Thread-safe TTL cache (15s spots/bars, 3s quotes) + 429 guard
│   │   └── routers/
│   │       ├── screener.py            # GET /api/screener/regime, GET /api/screener/batch
│   │       └── setup.py               # POST /api/setup/compare, GET /api/setup/inspect, POST /api/setup/late-entry
│   └── frontend/                      # Angular 19 (Standalone Components + Signals, port 4200)
│       └── src/app/
│           ├── core/                  # ApiService, CockpitSignalStore, WebAudioChimeService
│           └── features/
│               ├── regime-bar/        # Top bar: INDIAVIX, Index DTE status, OpenAlgo health, Quick Search
│               ├── strike-hunter/     # Stage 1: Paginated "Find Strikes / Next Batch" + 6K/8K/10K Tier Tabs
│               ├── direction-lock/    # Stage 2: Side-by-side CE vs PE scorecard & winner lock
│               └── setup-inspector/   # Stage 3: Lifecycle stepper, Audio Chime, Copy Ticket + Late-Entry Drawer
├── start_copilot_ui.sh                # One-command launcher (FastAPI + Angular)
└── docs/
    └── copilot_v2_blueprint.md        # This Master Blueprint
```

### 4.1 REST API Endpoints Contract
| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/health` | OpenAlgo status (`UP/DOWN`), active rate-limit cooldown, IST session window status |
| `GET` | `/api/screener/regime` | Live `INDIAVIX`, `NIFTY`/`SENSEX` `DTE` eligibility (`DTE==0` block), and ranked top 12 stock movers |
| `GET` | `/api/screener/batch` | Params: `batch` (`0,1,2...`) or `symbol` (`INFY`). Scans max 2 underlyings (`ATM ± 5`), returns `<=6K / <=8K / <=10K` tiered pairs |
| `POST` | `/api/setup/compare` | Compares selected CE vs. PE + underlying `3m` structure; locks winning direction (`CE` or `PE`) |
| `GET` | `/api/setup/inspect` | Param: `query` (e.g. `"nifty 26000 ce"`). Runs `3m` intraday replay and returns unbiased 1-lot lifecycle state + ticket |
| `POST` | `/api/setup/late-entry` | Evaluates on-demand late-entry viability (`+0.1R..+1.75R`), fresh structural SL, `<= ₹10K` budget check, and quick targets |

---

## 5. Phased Implementation Plan (For Antigravity)

### Phase 1: Core CLI Tools Upgrade (`tools/chain_snapshot.py` & `tools/manual_copilot.py`)
1. Implement OpenAlgo SQLite symbol master reader (`expiry`, `lot_size`, `strike_step`) + `MIN_DTE >= 4` stock guard + liquidity/spread filter + `<=6K / <=8K / <=10K` waterfall in `tools/chain_snapshot.py`.
2. Implement `resolve_contract_query()`, `compare_ce_pe_pair()`, `replay_intraday_lifecycle()`, and `evaluate_late_entry()` in `tools/manual_copilot.py`.
3. Add unit tests verifying `DTE == 0` index block, `India VIX <= 16` routing, waterfall tier fallback, shadow replay states, and late-entry SL recalculation.

### Phase 2: FastAPI Read-Only Backend (`web_app/backend/`)
1. Scaffold FastAPI app with Pydantic schemas, `15s`/`3s` TTL cache, single-flight lock, and `BrokerAdapter.is_rate_limited()` guard.
2. Wire `/api/screener/*` and `/api/setup/*` endpoints directly to the upgraded `tools/` modules.
3. Validate latency (`< 2s` per batch) and zero interference with `algo_sess0`.

### Phase 3: Angular 19 Single-Screen Cockpit (`web_app/frontend/`)
1. Initialize Angular 19 standalone workspace using **Angular Signals** for reactive state and clean tabular typography.
2. Build **Top Regime Bar + Quick Strike Search**, **Stage 1 Paginated Strike Hunter (`6K/8K/10K` tabs)**, **Stage 2 CE vs. PE Direction Lock**, and **Stage 3 Setup Inspector (Lifecycle Stepper + Web Audio Chime + Copyable Ticket + On-Demand `"Check Late-Entry Eligibility"` Drawer)**.
3. Create `./start_copilot_ui.sh` launcher script and run live-market dry-run verification.