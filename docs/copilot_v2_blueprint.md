# SwingPilot Pre-Trade Decision Cockpit (`V2.3`) — Functional & Technical Blueprint

> **Stack:** Python 3.12 (FastAPI) + Angular 19 (Standalone + Signals) + OpenAlgo (`Read-Only`)  
> **Target Repo:** `option-trailing-algo` (`web_app/backend` + `web_app/frontend`)  
> **Core Principle:** Zero broker terminal re-development (no charts, no order placement, no position ledger). Strictly an emotion- and error-free pre-entry decision & setup-trigger cockpit.

---

## 1. Locked Business & Market Rules

1. **Zero Expiry-Day Index Trading (`DTE == 0` Hard Block):**
   - If an index's active expiry has `DTE == 0` (e.g., NIFTY on Tuesday, SENSEX on Thursday, or holiday-shifted expiry day), that index is strictly blocked (`NO TRADE`).
   - Non-expiring indices (`DTE >= 1`) and eligible stock options remain available.
2. **India VIX (`<= 16`) & DTE Underlying Routing:**
   - **`INDIAVIX <= 16` and `Index DTE >= 1` (including `DTE > 2`):** Index (`NIFTY`, `SENSEX`) + Liquid Stocks are both eligible.
   - **`INDIAVIX > 16` and `Index DTE > 2`:** Index skipped (costly premiums); route to Liquid Stock Options.
   - **`INDIAVIX > 16` and `1 <= Index DTE <= 2`:** Stocks prioritized; Index included only if an `ATM ± 5` strike fits `<= ₹10,000`.
3. **Stock Options Guardrails (Indian F&O Rules):**
   - **Dynamic Contract Master:** Resolve `expiry`, `lot_size`, and `strike_step` directly from OpenAlgo's local symbol master DB (no hardcoded lot sizes).
   - **Minimum Tenor:** Enforce `MIN_DTE >= 4` for stock options to avoid pre-expiry physical-delivery margin spikes and liquidity drop-off.
   - **Liquidity & OTM Cap:** Filter out strikes `> 3.5%` OTM from spot, require `volume > 0` / active depth, and check bid-ask spread (`<= 2.5%` or `<= ₹1.50`).
4. **Fixed 11-Row Grid (`ATM ± 5`) & Progressive Budget Ladder (`<= ₹6K` -> `<= ₹8K` -> `<= ₹10K`):**
   - Scan strictly **11 rows (`ATM - 5` to `ATM + 5`)** per underlying.
   - Evaluate CE and PE affordability independently across 3 progressive tiers:
     - **Tier 1:** `1-Lot Cost <= ₹6,000`
     - **Tier 2:** `1-Lot Cost <= ₹8,000` (auto-selected if Tier 1 has 0 matches; also accessible via UI tab)
     - **Tier 3:** `1-Lot Cost <= ₹10,000` (auto-selected if Tier 1 & 2 have 0 matches; `> ₹10,000` rejected)

---

## 2. Performance-First Batch Architecture (Zero 429 / Sub-2s Latency)

- **No Mass Multi-Stock Scans:** Never scan 15+ option chains in one request.
- **Step A — Lightweight Momentum Ranker (`GET /api/screener/regime`):**
  - Fetches `INDIAVIX` + `NIFTY` + `SENSEX` + curated 12 liquid SENSEX-30/NIFTY-50 stock spots (`RELIANCE`, `INFY`, `TCS`, `HDFCBANK`, `ICICIBANK`, `SBIN`, `AXISBANK`, `BAJFINANCE`, `BHARTIARTL`, `LT`, `NTPC`, `SUNPHARMA`) in **1 single `multiquotes` call (`15` spot symbols, cached `15s`)**.
  - Ranks stocks by intraday `|Day % Change|` so the user can hunt top movers in small batches.
- **Step B — Paginated "Find Strikes" Batches (`GET /api/screener/batch?batch=0`):**
  - **Batch 0:** Eligible Index (`NIFTY` / `SENSEX`, max `1–2` underlyings).
  - **Batch 1, 2, 3...:** **Strictly 2 stocks per click** (`2 × 11 rows` = `<= 24–44` contracts max, fetched in `10–12` symbol chunks).
  - Clicking **"Find Next Batch"** advances `batch + 1` in `~1.0–1.8s` without overloading OpenAlgo/Fyers. Also supports `?symbol=INFY` for instant single-stock lookup.

---

## 3. Stage 2 & Stage 3: Direction Lock & Setup Trigger

- **Stage 2 — CE vs. PE Direction Lock (`POST /api/setup/evaluate`):**
  - Fetches `3m` intraday bars (`15s` TTL cache) for `Underlying Spot`, `Selected CE`, and `Selected PE`.
  - Evaluates underlying trend (`Spot vs Session VWAP`, `9 EMA vs 21 EMA`) + option premium strength (`Option > VWAP`, `9 EMA > 21 EMA`, bounce from Day Low) to lock **1 clear direction (`CE` or `PE`)** and block the opposite side.
- **Stage 3 — Wait-for-Setup Gate & Copyable Order Ticket:**
  - Enforces active trading window (`09:20–14:45 IST`) and 4 closed-bar conditions (`Trend Aligned`, `Pullback Rejection at 9/21 EMA`, `Extension Guard`, `Closed-Bar Volume Expansion`).
  - Fires **Web Audio Chime + Green `ENTRY TRIGGERED` Banner** on 4/4 pass, displaying a 1-click copyable ticket:
    - `Symbol` | `Qty (1 Lot)` | `Entry Ref` | `Stop Loss & Max ₹ Risk` | `Target +1R` | `Target +2R (Lock +1R SL on Broker)`.

---

## 4. Phased Implementation Plan (For Antigravity)

1. **Phase 1 — Backend Core (`web_app/backend/`):**
   - `services/symbol_master.py`: Read OpenAlgo SQLite symbol master for live `expiry`, `lot_size`, and `strike_step`.
   - `services/screener.py`: Implement `INDIAVIX <= 16` + `DTE == 0` routing, `15s` spot ranker, and `batch=0,1,2...` (`max 2 underlyings/batch`, `ATM ± 5`, `<=6K / <=8K / <=10K` tiers).
   - `services/setup_gate.py`: Reuse `tools/manual_copilot.py` indicator math for CE/PE direction lock + 3m setup gate + R-ladder ticket.
2. **Phase 2 — Angular 19 Single-Screen Cockpit (`web_app/frontend/`):**
   - Top Regime Bar (`VIX`, `DTE`, `OpenAlgo: UP(200)`) + `"Find Strikes"` / `"Next 2 Stocks"` batch controls + Budget tier tabs (`<=6K`, `<=8K`, `<=10K`).
   - 3-column workflow: **Eligible Strikes (Left)** -> **CE vs. PE Direction Lock (Center)** -> **Setup Gate, Audio Chime & Copy Ticket (Right)**.
3. **Phase 3 — Verification & Launcher:**
   - Unit tests for regime routing, `DTE == 0` block, batch pagination, and R-ticket math + `./start_copilot_ui.sh`.