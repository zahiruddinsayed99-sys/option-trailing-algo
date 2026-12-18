# SwingPilot V2.4 Pre-Trade Decision Cockpit — Trader + Developer Cheat Sheet

> **Scope:** Strictly read-only pre-entry decision & setup-trigger cockpit (`127.0.0.1:4200` UI -> `127.0.0.1:8000` FastAPI -> `openalgo.db?mode=ro` + OpenAlgo `127.0.0.1:5000`). Zero order placement; zero impact on `algo_sess0`.

---

## PART 1: TRADER CHEAT SHEET (Live Market Execution & Risk Rules)

### 1. Pre-Trade Go/No-Go Rules

| Rule / Filter | Exact Threshold | Behaviour |
|---|---|---|
| **Index Expiry Guard (`DTE == 0`)** | `DTE == 0` | **Hard Block (`NO TRADE`)** on expiring index (`NIFTY` / `SENSEX` / holiday-shifted expiry). Non-expiring indices (`DTE >= 1`) remain eligible. |
| **India VIX Routing** | `INDIAVIX <= 16.0` | `INDEX_AND_STOCKS` — both eligible indices (`DTE >= 1`) and liquid stocks are scanned. |
| **India VIX High-Vol (`DTE > 2`)** | `INDIAVIX > 16.0` & `Index DTE > 2` | `STOCKS_ONLY` — indices skipped due to costly premiums; routes to curated 12 liquid stocks. |
| **India VIX High-Vol (`1 <= DTE <= 2`)** | `INDIAVIX > 16.0` & `1 <= DTE <= 2` | `STOCKS_PRIORITY_INDEX_IF_LE_10K` — stocks prioritized; index included only if an `ATM ± 5` strike fits `<= ₹10,000`. |
| **Stock Options `MIN_DTE`** | `DTE >= 4` | Enforced in SQLite `symtoken` lookup to avoid pre-expiry physical-delivery margin spikes & illiquidity. |
| **11-Row Grid & Progressive Budget Waterfall** | `ATM ± 5` (11 rows)<br>`<= ₹6,000` -> `<= ₹8,000` -> `<= ₹10,000` | CE & PE evaluated independently per 1-lot cost (`LTP * lot_size`). Auto-selects lowest tier with valid matches; `> ₹10,000` is rejected. |
| **Stock Liquidity / OTM / Spread Filters** | `OTM <= 3.5%`, `volume > 0`, `spread <= ₹1.50` or `<= 2.5%` | Rejects deep OTM (`> 3.5%`), zero-volume contracts, and wide spreads (`> ₹1.50` AND `> 2.5%`). |

---

### 2. 4-Point Pullback-Rejection Continuation Gate (3m Closed Bars)

- **CE vs. PE Direction Lock:**
  - **`CE ONLY` (`PE` blocked):** Spot `Close > VWAP` & `9 EMA > 21 EMA` **AND** CE `Close > VWAP` & `9 EMA >= 21 EMA`.
  - **`PE ONLY` (`CE` blocked):** Spot `Close < VWAP` & `9 EMA < 21 EMA` **AND** PE `Close > VWAP` & `9 EMA >= 21 EMA`.
  - **`NONE` (`BOTH` blocked):** Choppy or divergent Spot vs. Option structure (`NO TRADE`).
- **Setup Gate Checklist (`gate_passed = True` only when ALL pass on closed `3m` bars):**
  1. **Trading Window:** `09:20 – 14:45 IST`.
  2. **Trend Aligned:** Direction locked (`CE` or `PE`) **AND** active option closed candle is bullish (`Close > Open`).
  3. **Pullback Rejection (`9/21 EMA`):** Closed bar `Low <= 9 EMA * 1.006` (or `<= 21 EMA * 1.008`) **AND** bullish reclaim (`Close > 9 EMA` and `Close > Open`).
  4. **Extension Guard:** `|Ext%| <= 1.2%` above `9 EMA` (`(Close - 9 EMA) / 9 EMA * 100`).
  5. **Closed-Bar Volume Expansion:** Option `VolRatio >= 1.25x` vs. 20-bar volume SMA.

---

### 3. Quick Strike Inspector & Virtual Lifecycle States

Type natural-language queries in the Center Column inspector (e.g., `"nifty 26000 ce"`, `"sensex 85000 pe"`, `"reliance 1330 ce"`):

| Lifecycle State | Meaning | Trader Action |
|---|---|---|
| `NO_SETUP` | Spot/Option misaligned or outside structure | **Stand Down** — do not force a trade. |
| `TREND_ALIGNED` | Direction locked; monitoring extension/volume | **Watch** — wait for pullback or volume confirmation. |
| `WAITING_FOR_ENTRY` | Direction aligned; no 9/21 EMA pullback rejection yet | **Wait** — use **Pullback-Rejection Plan** (`9 EMA / VWAP` zone); if extended (`> 1.2%`), stage **Breakout Continuation Plan** above closed high. |
| `ENTRY_TRIGGERED` | Fresh 4/4 gate pass on latest closed `3m` bar (Chime + Green Banner) | **Execute 1-Lot Ticket** immediately on broker terminal. |
| `RUNNING_VIRTUAL` | Earlier trigger active; price between SL and `+1R` | **Do Not Chase Blindly** — run **Check Late-Entry Eligibility** first. |
| `RUNNING_PROFIT` | Earlier trigger active above `+1R` (`+1R` / `+2R+`) | **Trail / Do Not Chase** — if `+1.75R+`, skip fresh entry. |
| `SL_HIT` | Subsequent `3m` bar `Low <= stop_loss` | **Setup Invalidated** — wait for a fresh reset. |

- **Risk & Trailing Rules:**
  - **Structural SL:** `Max(Min(VWAP, PrevLow), Entry * 0.75)`, capped at `25%` max SL and floored at `5%` min risk (`1R = max(Entry - SL, Entry * 5%)`).
  - **Targets:** `+1R = Entry + 1R` (Breakeven/Cost lock), **`+2R = Entry + 2R` -> Lock SL at `+1R` on broker**.

---

### 4. On-Demand Late-Entry Decision Matrix

Click **`Check Late-Entry Eligibility`** in the Right Column after an `ENTRY_TRIGGERED` has already moved:

| Zone | Move Since Trigger | Action / Expectation |
|---|---|---|
| **Zone A (`+0.1R` to `+1.0R`)** | Early Continuation | Usually `ACCEPTABLE` if fresh SL leaves `>= 1.25x` reward room to `+2R`. |
| **Zone B (`+1.0R` to `+1.75R`)** | Quick Scalp Only | Often `SKIP_POOR_RR` unless `9 EMA` / Higher-Low ratcheted tightly. |
| **Zone C (`>= +1.75R`)** | Late / Exhausted | **Blocked (`SKIP_POOR_RR`)** — insufficient room to original `+2R`. |

- **Backend Rules (`POST /api/setup/late-entry`):**
  - **Fresh Structural SL:** `max(structural_sl, 9 EMA, Latest 3m Higher-Low)` (floored at `-25%` from `current_ltp`).
  - **Live Budget Re-Check:** `current_ltp * lot_size <= ₹10,000` (otherwise returns `OVER_BUDGET_10K`).
  - **Reward-Room Gate:** `(target_2r - current_ltp) / (current_ltp - late_sl) >= 1.25` (otherwise returns `SKIP_POOR_RR`).

---

## PART 2: DEVELOPER & OPERATOR CHEAT SHEET (Architecture, Commands & Debugging)

### 1. Daily SOP & Launcher Commands

1. Start **OpenAlgo** (`http://127.0.0.1:5000`) and verify broker login.
2. Start live engines (`algo_sess0` via `morning_launch.py` if running).
3. Launch V2.4 Cockpit (independent of `algo_sess0`):
   ```bash
   ./start_copilot_ui.sh start
   ```
4. Open UI: `http://127.0.0.1:4200`
5. Check status / clean EOD shutdown:
   ```bash
   ./start_copilot_ui.sh status
   ./start_copilot_ui.sh stop
   ```

---

### 2. Codebase Map & Ports

| Component | Path | Port / Role |
|---|---|---|
| **FastAPI Entrypoint** | `web_app/backend/main.py` | `127.0.0.1:8000` (CORS for `:4200`) |
| **Config & Cache** | `web_app/backend/config.py`, `web_app/backend/cache.py` | Constants & `SingleFlightTTLCache` (`3s–120s`) |
| **Schemas** | `web_app/backend/schemas.py` | Pydantic v2 request/response models |
| **Services** | `web_app/backend/services/{symbol_master,regime,screener,setup_gate,risk_math}.py` | `?mode=ro` SQLite, VIX/DTE routing, waterfall, 3m gate, R-math |
| **Routers** | `web_app/backend/routers/{screener,setup}.py` | `/api/screener/*` & `/api/setup/*` |
| **Angular 19 Cockpit** | `web_app/frontend/src/app/{app.component.*,services/cockpit.store.ts,models/cockpit.models.ts}` | `127.0.0.1:4200` (Standalone + Signals + Web Audio chime) |
| **Dev Proxy** | `web_app/frontend/proxy.conf.json` | Forwards `/api/*` -> `http://127.0.0.1:8000` |
| **OpenAlgo Gateway** | `http://127.0.0.1:5000` & `openalgo/db/openalgo.db?mode=ro` | Strictly Read-Only |

---

### 3. REST API Reference & `curl` Smoke Tests

```bash
# 1. Health & SQLite Symbol Master status
curl -s http://127.0.0.1:8000/api/health

# 2. Regime, India VIX <= 16, DTE == 0 blocks & 12 ranked stocks (15s TTL)
curl -s http://127.0.0.1:8000/api/screener/regime

# 3. Paginated ATM±5 batch (batch=0 indices, batch>=1 2 stocks/click, or ?symbol=INFY)
curl -s "http://127.0.0.1:8000/api/screener/batch?batch=0"
curl -s "http://127.0.0.1:8000/api/screener/batch?batch=1"
curl -s "http://127.0.0.1:8000/api/screener/batch?batch=0&symbol=INFY"

# 4. Natural-language contract inspector (Scorecard + Lifecycle + Dual Plan + Gate)
curl -s "http://127.0.0.1:8000/api/setup/inspect?query=nifty%2026000%20ce"

# 5. Stage 2/3 Direction Lock & Gate Evaluation
curl -s -X POST http://127.0.0.1:8000/api/setup/evaluate \
  -H "Content-Type: application/json" \
  -d '{"underlying":"NIFTY","underlying_exchange":"NSE_INDEX","ce_symbol":"NIFTY22DEC2626000CE","pe_symbol":"NIFTY22DEC2626000PE","option_exchange":"NFO","lot_size":65}'

# 6. On-demand Late-Entry SL & Reward-Room check
curl -s -X POST http://127.0.0.1:8000/api/setup/late-entry \
  -H "Content-Type: application/json" \
  -d '{"symbol":"NIFTY22DEC2626000CE","trigger_price":120,"current_ltp":125,"structural_sl":110,"lot_size":65,"target_2r":150,"ema9":115,"latest_higher_low":117}'
```

---

### 4. Config Knobs, Testing & Troubleshooting

- **Key Knobs (`web_app/backend/config.py`):**
  - `OPENALGO_DB_PATH` (default `/home/zahsay/trading-projects/openalgo/db/openalgo.db`)
  - `VIX_THRESHOLD = 16.0`, `STOCK_MIN_DTE = 4`, `BUDGET_TIERS_INR = (6000, 8000, 10000)`, `ATM_HALF_SPAN = 5`
  - `MIN_VOLUME_RATIO = 1.25`, `MAX_EXTENSION_PCT = 1.2`, `MAX_SL_PCT = 0.25`, `MIN_LATE_ENTRY_RR = 1.25`
  - Cache TTLs: `TTL_QUOTE_SEC = 3.0`, `TTL_BATCH_SEC = 5.0`, `TTL_REGIME_SEC = 15.0`, `TTL_BARS_SEC = 15.0`, `TTL_SYMB_MASTER_SEC = 120.0`
- **Verification Commands:**
  - Offline unit tests: `venv/bin/python -m pytest -v tests/test_copilot_v2_offline.py`
  - Angular production build: `cd web_app/frontend && npm run build`
- **Logs & Troubleshooting:**
  - Logs: `/tmp/swingpilot_copilot_backend.log` and `/tmp/swingpilot_copilot_frontend.log`
  - **OpenAlgo `DOWN` / `symbol_master_available: false`:** Verify OpenAlgo is running on `:5000` and `OPENALGO_DB_PATH` exists; `?mode=ro` requires read permissions on the `.db` directory.
  - **Port `8000` or `4200` in use:** Run `./start_copilot_ui.sh stop`, or check `ss -tulpn | grep -E '8000|4200'`.
  - **HTTP `429` Cooldown:** `BrokerAdapter.is_rate_limited()` is active; wait for cooldown expiry (UI/cache serves stale regime snapshot when available without hammering OpenAlgo).
