# SwingPilot Master Implementation, Alignment & Forward-Testing Plan

**Prepared For:** Independent Business Analyst & Technical Specialist Final Sign-Off  
**Reference Documents:**
- [`docs/SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md`](./SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md)
- [`docs/LIQ_VWAP_GAP_ANALYSIS_REPORT.md`](./LIQ_VWAP_GAP_ANALYSIS_REPORT.md)

**Date:** 2026-12-06 (Updated from 2026-12-04 baseline)  
**Status:** **Master Phase 2 Code + Round 5/6A Connectivity Remediation Complete (`87/87` unit tests passing)**; **Round 6B Authenticated Market-Weekday Validation & Stage FT-2 Pending**; **Master Phase 3 Pending**; **Live Trading NOT APPROVED**

---

## 1. Master Phase Sequencing & Governance Rules

| Master Phase | Branch / Scope | Current Status (`2026-12-04`) | Core Rule |
|---|---|---|---|
| **Master Phase 1** | `feat/equity-liquidity-sweep`: Cash Equity Liquidity Sweep V2.1 (`engines/equity_intraday/`) + `engines/common/` (`FeedHealthMachine`, `_verify_protective_exit`, `TelemetryWriter`) | **COMPLETE & MERGED TO `dev`** — Phase 1 `43/43` tests passed and merged prior to Phase 2 branch cut | Complete **3–5 clean Paper Mode sessions** (Days 2–4) before merging `feat/equity-liquidity-sweep` -> `dev`. |
| **Master Phase 2** | `feat/phase2-engine-alignment` (cut from `dev` after Phase 1 merge):<br>Workstream A (`liquidity_vwap` alignment + BA P0 safety fixes)<br>Workstream B (`options_momentum` alignment; `10:00`/`11:30` `CE/PE` reassessment disabled by default)<br>Workstream C (`status.sh` unified summary)<br>Workstream D (`tests/test_phase2_alignment.py` + `tests/test_liq_vwap_acceptance.py`) + Outage/Connectivity (`Rounds 5 & 6A`) | **SOFTWARE & LOCALHOST BOOT COMPLETE (`2026-12-06`) — ROUND 6B & STAGE FT-2 PENDING** (`87/87` unit tests + offline forward test passing) | **Preserve existing `liq_vwap` index strategy rules** (`1m` bars, `5/7`-bar reclaim, `2`-bar reversal, `₹1,200` daily/1-lot policy, single-fire level consumption) unless explicitly approved otherwise. |
| **Master Phase 3** | Shared Risk/Execution Layer (`engines/common/{risk,execution}.py`) + **New `engines/stock_liq_vwap/` package** (`INFY`-type individual-stock options reversal) + Forward Validation | **CONDITIONAL ON PHASE 2 VALIDATION + SIGN-OFF** | Separate package (`engines/stock_liq_vwap/`); never overload `LiquidityVWAPEngine`. Enforces strict `₹500/trade` cap, actual contract-aware costs/slippage, `3m` context + `1m` entry, and separated cooldown/retry level lifecycle. |

---

## 2. Forward-Testing Continuation Plan & Acceptance Criteria

### 2.1 Empirical Baseline (`2026-11-30` to `2026-12-04`, `logs/liquidity_vwap_telemetry.jsonl`)
| Date | Index | `PRE_MARKET_SET` | `SWEEP_DETECTED` | `SWEEP_EXPIRED` | `ABORT_CAPITAL_BAND` | `ENTRY_FILLED` | `POSITION_CLOSED` |
|---|---|---|---|---|---|---|---|
| `2026-11-30` | `SENSEX` | 11 | 0 | 0 | 0 | 0 | 0 |
| `2026-12-01` | `SENSEX` | 2 | 7 | 6 | 0 | 0 | 0 |
| `2026-12-02` | `NIFTY` | 2 | 4 | 3 | 0 | 0 | 0 |
| `2026-12-03` | `NIFTY` | 1 | 3 | 2 | 1 | 0 | 0 |
| `2026-12-04` | `SENSEX` | 1 | 4 | 2 | 1 | 0 | 0 |
| **Total (5 Days)** | **—** | **17** | **18** | **13** | **2** | **0** | **0** |

### 2.2 Forward-Testing Gates (Strict `AND` Criteria — Never Relaxed)
Minimum session counts and minimum completed-trade counts are **two independent mandatory requirements (`BOTH` must pass)**. If the session count is reached with fewer than the required completed trades, **continue forward testing** until both thresholds are satisfied—never relax the sample-size or safety criteria.

1. **Stage FT-1 (Present Code — Days 2–4 / `3–5` Total Sessions on `feat/equity-liquidity-sweep`):**
   - Finish Equity V2.1 Paper batch (`3–5` clean sessions) while leaving `liq_vwap` and `options_momentum` running untouched in Paper/Analyze mode during specialist review.
   - `LIQUIDITY_VWAP_PAPER_MODE=True` strictly until Master Phase 2 P0 safety fixes are deployed.
2. **Stage FT-2 (Post-Master Phase 2 Validation on `liq_vwap` + `options_momentum`):**
   - **Requirement A (Duration):** Minimum **`10` full market sessions** with `0` missed `15:15` exits, `0` orphaned positions, and `0` stale-feed SL misses.
   - **Requirement B (Sample Size):** Minimum **`10` completed paper trades** on `liq_vwap` (covering `CE` and `PE` fills/exits, BE, SL/target, and net charges). If `< 10` trades occur in 10 sessions, continue running sessions until `>= 10` completed trades are validated.
3. **Stage FT-3 (Post-Master Phase 3 Validation on `stock_liq_vwap`):**
   - **Requirement A (Duration):** Minimum **`10–15` full market sessions**.
   - **Requirement B (Sample Size):** Minimum **`15–20` completed paper trades** spanning both `CE` (`PDL`/`ORL`) and `PE` (`PDH`/`ORH`) across morning (`09:30–11:30`) and afternoon (`13:30–14:45`) sessions, with observed slippage/charges matching model assumptions under Spec §11 metrics. Continue sessions if trade count is insufficient.

---

## 3. Lossless State-Machine Mapping (`liq_vwap` 9-State -> Canonical 7-State)

To preserve 100% of existing transitions, invariants, and test assertions (`test_commit8_liq_vwap_v2.py`, `forward_test_runner.py`), `LiquidityVWAPEngine` retains `self.state: EngineState` internally and maps deterministically onto `engines/common/lifecycle.py` (`EnginePhase` + `EngineSubstate`) for unified telemetry and `status.sh`:

| Existing `EngineState` (`models.py:15-24`) | Canonical `EnginePhase` (`lifecycle.py:16-23`) | Canonical `EngineSubstate` (`lifecycle.py:26-32`) | Operational Trigger / Transition Preserved |
|---|---|---|---|
| `IDLE` | `PRE_MARKET_INIT` | `None` | Initial engine construction prior to `initialize_pre_market` |
| `PRE_MARKET_LEVELS_SET` | `PRE_MARKET_INIT` | `None` | `PDH`/`PDL` seeded (`PRE_MARKET_SET`) |
| `OPENING_COOLDOWN` | `STRUCTURE_OBSERVE` | `None` | `09:15–09:30` IST bar accumulation (no sweeps/entries) |
| `SCANNING_LIQUIDITY` *(midday `11:30–13:30` mark-only)* | `STRUCTURE_OBSERVE` | `None` | `11:30–13:30` IST `FSH`/`FSL` marking only (`allow_fresh=True`, no new entries) |
| `SCANNING_LIQUIDITY` *(active `09:30–11:30` / `13:30–14:45`)* | `HUNTING_SETUP` | `None` | Active sweep scanning (`PDH`/`PDL` in morning, `FSH`/`FSL` in afternoon) |
| `SWEEP_DETECTED` | `SETUP_ARMED` | `AWAITING_RECLAIM` | Sweep detected in `[min_sweep, max_sweep]`; transitions immediately to awaiting 1m confirmation |
| `AWAITING_1M_CONFIRMATION` | `SETUP_ARMED` | `AWAITING_RECLAIM` | Monitoring `5/7`-bar reclaim window; reverts to `HUNTING_SETUP` on `SWEEP_EXPIRED` or `> max_sweep` |
| *(Inside `_enter_trade` gate checks)* | `PRE_TRADE_GATE` | `None` | Capital band, Option VWAP, chase guard, daily headroom; emits exact `ABORT_*` `reject_reason` and returns to `HUNTING_SETUP` on reject |
| `IN_POSITION` | `IN_POSITION` | `INITIAL_SL` | Order filled & verified; monitoring `option_sl`, `index_stop_level`, `+1.5R` BE, and `+3.0R` target |
| `BREAKEVEN_ARMED` | `IN_POSITION` | `BREAKEVEN` | Triggered at `+1.5R` (`option_sl = option_entry` on `liq_vwap`) |
| `DAILY_HALT` *(circuit breaker: loss / SL / trades)* | `SESSION_HANDOVER` | `DAILY_HALT` | `daily_realized_pnl <= daily_max_loss` or `daily_full_sls >= 2` or `trade_counter >= 3` |
| `DAILY_HALT` *(`15:15` IST EOD)* | `SESSION_HANDOVER` | `None` | `>= 15:15` IST square-off completed (`SESSION_END`) |

**Guarantee:** No existing `EngineState` transition, event ordering, or window gate is altered or lost; `_to_canonical_lifecycle()` is an exact projection layer onto `TelemetryWriter`.

---

## 4. Detailed Operational Specifications (BA Clarifications 2–7)

### 4.1 Transaction Cost Policy (Clarification #2)
- **Existing Index Engine (`liq_vwap`):** Keeps `ESTIMATED_CHARGES_PER_TRADE = 55.0` (`config.py:63`, `₹55.00`/round-trip matching `options_momentum`) strictly as a **provisional flat index estimate** for net P&L (`pnl_net`, `daily_realized_pnl`) in Master Phase 2.
- **New Stock Engine (`stock_liq_vwap` + `engines/common/risk.py`):** **Never assumes `₹55` universally.** Uses `compute_option_execution_cost(entry_px, est_exit_px, qty, exchange, spread)` calculating:
  1. Brokerage (`2 × flat_brokerage_per_order`, e.g., `₹40.00` round-trip),
  2. Statutory charges on contract value: sell-side option STT, exchange transaction fee (NSE `NFO` option premium turnover rate), SEBI turnover fee, buy-side stamp duty, and `18%` GST on `(brokerage + exchange + SEBI)`,
  3. Estimated execution slippage buffer (`max(tick_size, half_spread_or_pct_buffer) × qty`).
- All `₹500` per-trade risk authorization on `stock_liq_vwap` includes `(entry_prem - sl_prem) * lot_qty + actual_round_trip_cost + slippage`.

### 4.2 Complete Exit Safety During Spot-Feed & Option-Feed Interruptions (Clarification #3)
1. **Spot-Feed Stale / Option-Feed Live:**
   - `live_runner.py` **must not** `continue` past position management.
   - Continue polling option quotes and evaluating `pos.option_sl`, `+1.5R` breakeven, and `pos.option_target`.
   - Disable `index_sl_hit` while spot is stale (never trigger `index_sl_hit` from stale/zero spot price).
2. **Option-Feed Stale / Spot-Feed Live:**
   - `live_runner.py` **must not** `continue` past `current_bar` / `index_sl_hit` evaluation.
   - `FeedHealthMachine` executes controlled WS resubscription + `60s`-cooldown-respecting REST probe (`allow_rest=True, for_order_entry=True`, honoring `logs/rest_rate_limit_lock.json`).
   - Continue evaluating `index_sl_hit` against fresh spot ticks.
3. **Stale-Price Rejection:**
   - `_manage_open_position` and `_exit_position` always call `fetch_live_ltp(..., for_order_entry=True)`, rejecting `stale_cache=True` quotes.
   - **Never** fall back to `exit_ltp = pos.option_entry` on quote failure.
4. **Emergency Exit Escalation:**
   - Triggered when an exit is required (`option_sl`, `index_sl_hit`, `15:15` EOD square-off, or option feed reaching `FEED_DEAD` while `IN_POSITION`):
     - Step 1: Attempt single fresh REST quote (`allow_rest=True, for_order_entry=True`).
     - Step 2: If live (`paper_mode=False`), submit an unpriced `MARKET` exit order directly via `placeorder(price_type="MARKET")` (in Analyze/paper mode where `BrokerAdapter` converts to marketable `LIMIT`, resolve reference LTP from REST depth/quote or last known valid tick—never `option_entry`—and tag `EMERGENCY_EXIT_FALLBACK_LTP`).
     - Step 3: If `429` rate-limited, trigger cross-process `60s` cooldown and retry exit verification/submission immediately upon cooldown release without opening any new positions.
5. **Protective Exit Verification & Broker Reconciliation:**
   - Every exit invokes `_verify_protective_exit` (verifies `orderbook` completion AND `positionbook` `netqty == 0`).
   - If verification fails (`open`/`pending`/`rejected`, non-zero `netqty`, or `429`), retain `self.position` in `EXIT_VERIFICATION_PENDING` (block new entries, persist state, retry verification/flatten on subsequent loops) and reconcile against `get_positions()` on restart.

### 4.3 Exact `13:30` IST MSS Confirmation & Opposite-Side Level Pruning Rules (Clarification #4)
- **For `liq_vwap` (Spot Index `1m` Bars, `volume == 0`):**
  - During `09:30–13:30` IST, `LiquidityTracker` records confirmed `FSH_HHMM` and `FSL_HHMM` (`2n+1`, `n=5`).
  - **Bullish MSS Confirmed (Upward Acceptance):** Completed `1m` candle closes strictly above the active unconsumed `FSH` with displacement (`close >= fsh.price * (1 + 0.0005)` OR `2` consecutive completed `1m` closes `> fsh.price`).
  - **Bearish MSS Confirmed (Downward Acceptance):** Completed `1m` candle closes strictly below the active unconsumed `FSL` with displacement (`close <= fsl.price * (1 - 0.0005)` OR `2` consecutive completed `1m` closes `< fsl.price`).
  - **13:30 IST Handover Pruning Action:**
    - When Bullish MSS is active/confirmed at `13:30` (or intraday afternoon), prune/invalidate **stale `FSH` (PE-fade)** levels formed prior to the displacement break (and any broken pre-MSS `FSL`s below the new protected swing low), preventing counter-trend `PE` fades into upward acceptance while preserving fresh post-MSS `FSL`s for `CE` dips.
    - When Bearish MSS is active/confirmed at `13:30` (or intraday afternoon), prune/invalidate **stale `FSL` (CE-fade)** levels formed prior to the displacement break (and any broken pre-MSS `FSH`s above the new protected swing high), preventing counter-trend `CE` fades into downward acceptance while preserving fresh post-MSS `FSH`s for `PE` rallies.
    - If neither side has confirmed MSS (range rotation), keep all unconsumed `FSH`/`FSL` levels active.
- **For `stock_liq_vwap` (Individual F&O Stocks, `3m` Context with Real Volume):**
  - Uses `3m` Session-VWAP-aligned MSS (`> 0.60%` extension close or `2` consecutive `3m` closes beyond Tier-1/2 `PDH`/`PDL`/`ORH`/`ORL`/`EQH`/`EQL` on the VWAP-aligned side), applying the exact same directional pruning of stale pre-MSS opposite-side swing levels.

### 4.4 Finalized `T18` Conflict Handling (Clarification #5)
1. **Full-Level Scan (No First-Match Dict Bias):** `scan_for_sweep` must evaluate **all** eligible active levels on the bar rather than returning on the first dict-order match.
2. **Simultaneous Opposing Signals -> Hard Reject:** If on the same candle/bar (e.g., wide-range outside bar) **both** a high-side sweep (`PE` candidate) and a low-side sweep (`CE` candidate) trigger—or two opposing setups become `ENTRY_READY` simultaneously on the same instrument:
   - **Emit zero entry orders.**
   - Log `CONFLICTING_SIGNALS_REJECT` (`reject_reason="AMBIGUOUS_OPPOSING_SWEEPS"`, listing both conflicting `level_id`s).
   - Reset/invalidate both ambiguous candidate sweeps (marking neither as a traded position).
3. **Same-Side Multi-Level Tie-Break:** If multiple *same-direction* levels are swept on the same bar (e.g., `PDH` and `FSH`), select deterministically by priority: Tier-1 (`PDH`/`PDL`/`EQH`/`EQL`) > Tier-2 (`ORH`/`ORL`) > Tier-3 (`FSH`/`FSL`), then higher/lower anchor extreme.

### 4.5 Separated Level-Lifecycle Policies (`liq_vwap` vs. `stock_liq_vwap`) (Clarification #7)
- **Existing Index Engine (`liq_vwap`):** **Preserves** its legacy single-fire `used=True` level-consumption behavior on entry, expiry, over-extension, and `ABORT_*` unless explicitly changed later by BA decision `D-07`.
- **New Stock Engine (`stock_liq_vwap`):** Implements a **strictly separated Level vs. Setup lifecycle** (`LevelStatus`: `FRESH`/`ACTIVE` -> `SWEPT` -> `RECLAIM_ARMED` -> `COOLDOWN` -> `CONSUMED` | `EXPIRED` | `INVALIDATED`):
  - `CONSUMED` occurs **only** on filled entry execution.
  - `INVALIDATED` / `EXPIRED` occurs on `> max_sweep` breakout, reclaim-window expiry, opposing MSS, or session-window cutoff.
  - Transient option-quality / capital / risk rejections enter `COOLDOWN` (`retry_cooldown_sec`, bounded by `max_retries_per_level` and `setup_expiry_bars`) without consuming the underlying level.

---

## 5. Final Decision Register (For BA & Technical Specialist Sign-Off)

| ID | Decision Item | Status | Binding Policy / Recommended Default | Sign-Off Needed |
|---|---|---|---|---|
| **D-01** | **Master Phase Sequencing** | **CONFIRMED** | Phase 1 (`feat/equity-liquidity-sweep`, 3–5 sessions) -> Phase 2 (`feat/phase2-engine-alignment`: `liq_vwap` P0 + alignment, `options_momentum`, `status.sh`) -> Phase 3 (`common/{risk,execution}` + `stock_liq_vwap`). | Scope lock |
| **D-02** | **Engine Separation (`liq_vwap` vs. `stock_liq_vwap`)** | **CONFIRMED** | Existing `liq_vwap` stays `SENSEX`/`NIFTY` index-only; `stock_liq_vwap` built as separate `engines/stock_liq_vwap/` package. | Confirmed |
| **D-03** | **`liq_vwap` Index Strategy Preservation** | **CONFIRMED** | Keep `1m` bars, `5/7`-bar reclaim, `2`-bar reversal, `₹1,200` daily / 1-lot policy, and provisional `₹55` index charge estimate unchanged in Phase 2. | Phase 2 approval |
| **D-04** | **Stock Risk Cap & Contract Cost Formula** | **CONFIRMED** | Enforce strict `₹500/trade` max planned risk on `stock_liq_vwap` using contract-aware brokerage + statutory taxes + slippage (reject if 1 lot `> ₹500`). | Phase 3 approval |
| **D-05** | **Separated Risk & Concurrent Exposure (`stock_liq_vwap`)** | **RECOMMENDED DEFAULT** | `max_concurrent_positions = 1`, `max_open_portfolio_risk <= remaining_daily_headroom`, `daily_max_loss = -₹1,000.0`, `max_daily_full_sls = 2`, `max_daily_trades = 3`, `1` active trade per symbol. | **BA Sign-Off** |
| **D-06** | **Stock Universe & Option Quality Gates (`stock_liq_vwap`)** | **RECOMMENDED DEFAULT** | Configurable `STOCK_LIQ_VWAP_UNIVERSE` verified against `symtoken` `OPTSTK` (`MIN_DTE >= 2`); ATM/1-ITM (1-OTM fallback only if spread `<= 0.5%`), `opt_close > opt_vwap`, `EMA 9 > EMA 26`, min option volume. | **BA + Tech Sign-Off** |
| **D-07** | **Level Consumption Policy Separation** | **CONFIRMED** | `liq_vwap` keeps existing single-fire `used=True` policy; `stock_liq_vwap` uses `COOLDOWN` + `max_retries=2` (`60s` cooldown, `4`-bar reclaim window). *(Optional Phase 2 flag `level_cooldown_enabled=False` on `liq_vwap`.)* | Phase 2/3 approval |
| **D-08** | **Forward-Testing Dual Gate** | **CONFIRMED** | `Stage FT-2` requires `>= 10` sessions **AND** `>= 10` completed paper trades; `Stage FT-3` requires `>= 10–15` sessions **AND** `>= 15–20` trades across `CE` & `PE`. Continue sessions if trade count is short. | Confirmed |
| **D-09** | **Exit Safety & `T18` Conflict Rule** | **CONFIRMED** | Decouple spot/option feed-drop SL checks, `for_order_entry=True`, emergency MARKET exit escalation, `_verify_protective_exit`, restart recovery, and `CONFLICTING_SIGNALS_REJECT` on simultaneous opposing sweeps. | Phase 2 approval |
| **D-10** | **`stock_liq_vwap` Trailing & Target Policy** | **RECOMMENDED DEFAULT** | `+1.5R` cost-protected BE (`entry + actual_cost_per_unit`), `3.0R` target, `15:15` hard square-off (`Spec §6`). | **BA Sign-Off** |

---

## 6. Dependency & Regression-Risk Matrix

| Workstream / Change | Depends On | Existing Files / Tests Touched | Regression Risk | Mitigation |
|---|---|---|---|---|
| **Master Phase 1 (`feat/equity-liquidity-sweep`)** | Running now | `engines/equity_intraday/`, `engines/common/` | **Low** (43/43 passing) | Complete 3–5 sessions before `dev` merge. |
| **Phase 2A: `liq_vwap` P0 Safety + Canonical Telemetry + `FeedHealthMachine`** | Phase 1 -> `dev` | `engines/liquidity_vwap/{models,liquidity_tracker,engine,live_runner}.py`, `tests/test_commit8`, `test_ws5`, `forward_test_runner.py` | **Medium** | Preserve `EngineState` transitions internally (`_to_canonical_lifecycle` mapper); keep `5/7`-bar & `offline_sim` contract intact; add `test_liq_vwap_acceptance.py`. |
| **Phase 2B: `options_momentum` Alignment (`v3_telemetry.jsonl`, `FeedHealthMachine`, optional `10:00`/`11:30` flag)** | Phase 1 -> `dev` (`market_regime_state.json`) | `engines/options_momentum/{engine,screener}.py`, `tests/test_ws3`, `test_ws4` | **Medium** | Keep `10:00`/`11:30` `CE/PE` reassessment behind a separate config flag **disabled by default** until independently approved/validated; keep `OptionsRiskHeadroomGuard` & `validate_order_capital_band` unchanged. |
| **Phase 2C: `status.sh` Unified Summary** | Phase 2A & 2B schemas | `status.sh` | **Low** | Backward-compatible fallback for legacy `pnl` & CSVs. |
| **Shared Layer: `engines/common/{risk,execution}.py`** | Phase 2 / `D-04, D-05` | Additive new files + `__init__.py` export | **Very Low** | Standalone unit tests (`test_common_risk_execution.py`) before wiring. |
| **Master Phase 3: `engines/stock_liq_vwap/`** | Phase 2 FT-2 pass + Shared Layer + `D-05..D-10` | **Zero** touch to `liq_vwap`, `options_momentum`, `equity_intraday` | **Very Low** | Fully isolated package, logs, state file, and CLI runner. |

---

## 7. File-by-File Implementation / Fixes Plan

### Master Phase 2 (`feat/phase2-engine-alignment` — After Phase 1 Merge to `dev`)

| File | Workstream | Planned Changes |
|---|---|---|
| `engines/liquidity_vwap/models.py` | 2A / P0 | Add `state_path` (`logs/liquidity_vwap_state.json`), `estimated_charges_per_trade = 55.0` (provisional index estimate). |
| `engines/liquidity_vwap/liquidity_tracker.py` | 2A | Full-scan `scan_for_sweep` returning conflict indicator (`T18`: reject opposing simultaneous sweeps); add `prune_opposite_levels_on_mss(...)` for `13:30` IST handover (`§4.3`). |
| `engines/liquidity_vwap/engine.py` | 2A / P0 | 1. Preserve `self.state: EngineState` + add `_to_canonical_lifecycle()` for `TelemetryWriter` (`Asia/Kolkata` `+05:30`).<br>2. Deduct provisional `₹55.00` charges in `_exit_position` (`pnl_net`, `daily_realized_pnl`).<br>3. Fix `self.trade_counter >= max_daily_trades` restart bug (`line 576`).<br>4. Enforce `max_sweep` during `_evaluate_1m_confirmation` (`lines 650-653`).<br>5. Add `force_squareoff_eod(now_dt, spot_ltp)` & `expire_stale_window_sweep(now_dt)` (`11:30`/`14:45` cleanup, `T17`); fix `SWEEP_EXPIRED` `"bars"` off-by-one.<br>6. Enforce `for_order_entry=True` on SL/exit LTP fetches, emergency exit escalation (`§4.2`), `_verify_protective_exit`, partial-fill reconciliation (`get_orderbook`), duplicate-order guard, `save_state()` / `reconcile_on_startup()` (`get_positions()`), `config.get_lot_size()` on `expiry_map` fallback, and `CONFLICTING_SIGNALS_REJECT` (`T18`). |
| `engines/liquidity_vwap/live_runner.py` | 2A / P0 | 1. Fix `15:15` loop exit (`lines 659-665`) -> `force_squareoff_eod`.<br>2. Decouple spot/option feed-drop SL & `index_sl_hit` monitoring (`§4.2`, fixing `lines 683, 697`).<br>3. Call `reconcile_on_startup()` at boot; migrate `FeedHealthWatchdog` to `FeedHealthMachine` (`60s` REST cooldown + `rest_rate_limit_lock.json`). |
| `engines/options_momentum/engine.py` & `screener.py` | 2B | Emit `logs/v3_telemetry.jsonl` (`TelemetryWriter`, IST); migrate to `FeedHealthMachine` + `_verify_protective_exit`; keep `10:00` & `11:30` IST `CE <-> PE` MSS reassessment behind a separate flag **disabled by default** until independently approved/validated. |
| `status.sh` | 2C | Unified JSONL summary across `v3_telemetry.jsonl`, `equity_sweep_telemetry.jsonl`, and `liquidity_vwap_telemetry.jsonl` with legacy fallbacks. |
| `tests/test_phase2_alignment.py` & `tests/test_liq_vwap_acceptance.py` *(new)* | 2D / P0 | Regression & `T01–T18` (`liq_vwap`) acceptance suite including 9-to-7 state mapping, `15:15` rollover exit, feed-drop SL/emergency exit, `13:30` MSS pruning, `T18` conflict rejection, restart recovery, and `options_momentum` reassessment. |

### Shared Layer + Master Phase 3 (`engines/stock_liq_vwap/` — Conditional on Phase 2 Validation)

| File | Phase | Planned Changes |
|---|---|---|
| `engines/common/risk.py` *(new)* | Shared | `compute_option_execution_cost(...)` (brokerage + statutory taxes + slippage); `RiskAuthorizer` enforcing strict `₹500` stock-option risk cap, daily loss limit, lot capital, and concurrent exposure (`max_concurrent_positions`, `max_open_portfolio_risk`). |
| `engines/common/execution.py` *(new)* | Shared | `OrderExecutionManager`: duplicate-order guard, partial-fill reconciliation (`get_orderbook`), `_verify_protective_exit` retry/escalation, and startup `get_positions()` reconciliation. |
| `engines/common/__init__.py` | Shared | Export `RiskAuthorizer`, `compute_option_execution_cost`, `OrderExecutionManager`. |
| `tests/test_common_risk_execution.py` *(new)* | Shared | Unit tests for `₹500` cap, actual cost formula, concurrent exposure limits, partial fills, duplicate orders, and exit verification failures. |
| `engines/stock_liq_vwap/{__init__,models,universe,structure,engine,live_runner,eval_report}.py` *(new)* | Phase 3 | Multi-symbol F&O stock options engine (`PDL`/`ORL` -> `CE`, `PDH`/`ORH` -> `PE`, `FSH`/`FSL`/`EQH`/`EQL`, morning & afternoon sessions, `3m` context + `1m` entry, real-volume VWAP/volume/MSS, option spread/VWAP/EMA/momentum, `COOLDOWN`/`max_retries` lifecycle, `₹500` cap, `+1.5R` cost-protected BE, `3R` target, `15:15` square-off, Spec §9 telemetry, Spec §11 report). |
| `tests/test_stock_liq_vwap.py` *(new)* | Phase 3 | Full Spec §10 `T01–T18` replay & simulation tests on `INFY` (both `CE` and `PE`). |

---

## 8. Phase-Wise Acceptance Criteria & Approval Gate

- **Phase 1 Gate:** `43/43` unit tests + `3–5` clean Paper sessions on `feat/equity-liquidity-sweep` (`3c4c763`) before merging to `dev`.
- **Phase 2 Gate:** All existing `43` tests + `test_phase2_alignment.py` + `test_liq_vwap_acceptance.py` green, plus **Stage FT-2** (`>= 10` Paper sessions **AND** `>= 10` completed trades with `0` missed `15:15` exits, `0` orphaned positions, `0` stale-feed SL misses).
- **Phase 3 Gate (Conditional on Phase 2):** `test_common_risk_execution.py` + `test_stock_liq_vwap.py` (`100%` of `T01–T18`), multi-week `1m`/`3m` historical replay, plus **Stage FT-3** (`>= 10–15` Paper sessions **AND** `>= 15–20` completed trades across `CE` & `PE`) meeting Spec §11 benchmarks.

### Formal Approvals Required
1. **Master Phase 2 (`feat/phase2-engine-alignment`):** **Conditionally Approved** (see §9 below) — starts after Master Phase 1 completes `3–5` clean paper sessions and merges into `dev`.
2. **Master Phase 3 (`engines/common/{risk,execution}.py` + `engines/stock_liq_vwap/`):** **Pending / Conditional** on Phase 2 completion gate and separate authorization of `D-05`, `D-06`, `D-10`.

---

## 9. BA Review Cycles & Formal Approval Log

### Review Cycles (`2026-12-04`)
| Cycle | Focus | Outcome | Short Comment |
|---|---|---|---|
| **Cycle 1** | Initial `liq_vwap` alignment audit vs. BA Spec V1.0 | **Audit Accepted** | Confirmed `liq_vwap` supports index `CE`/`PE` sweeps (`09:30–11:30`, `13:30–14:45`), identified missing stock options, `15:15`/exit safety bugs, and `₹500` risk conflict; separated docs requested. |
| **Cycle 2** | Gap Analysis + Master Plan (`Phase 1/2/3` alignment) | **Revisions Requested** | Added `₹500` stock-risk separation, contract-aware cost formula (not flat `₹55`), `COOLDOWN`/retry level lifecycle, decision register, and dependency/regression matrix. |
| **Cycle 3** | Final BA clarifications (9->7 mapping, feed-drop exit escalation, `13:30` MSS pruning, `T18`, `AND` FT gates) | **Phase 2 Conditionally Approved** | All 7 clarifications resolved; **Master Phase 2 approved conditionally** (`10:00`/`11:30` `CE/PE` flag disabled by default); **Master Phase 3 remains pending**. |

### Formal Approval Record — Master Phase 2 (`2026-12-04`)
- **Decision:** **APPROVED CONDITIONALLY** for `feat/phase2-engine-alignment` (after Phase 1 `3–5` session merge to `dev`). **Master Phase 3** remains unstarted and pending Phase 2 validation.
- **Approved Scope:** `liq_vwap` P0 fixes (`15:15` square-off, feed-drop SL monitoring, `for_order_entry=True`, emergency exit + `_verify_protective_exit`, partial-fill/duplicate-order guards, restart open-position & `trade_counter` recovery, `11:30`/`14:45` cleanup, `max_sweep` guard, `13:30` MSS pruning with replay tests, `T18` zero-order conflict reject), canonical 9->7 projection preserving internal `EngineState`, IST telemetry + provisional `₹55` index charge tracking, `status.sh` alignment, and Phase 2 tests.
- **Scope Exclusions:** Keep `options_momentum` `10:00`/`11:30` `CE/PE` reassessment **disabled by default** behind a config flag until separately validated; do **not** implement `stock_liq_vwap` or change `D-05`/`D-06`/`D-10` defaults.
- **Completion Gate:** `43` existing tests + all new Phase 2 acceptance tests passing; evidence for `15:15`, feed-drop SL, exit verification, partial fills, restart recovery, and `13:30` MSS replay; `>= 10` clean paper sessions **AND** `>= 10` completed trades (continue testing if trade count is short; zero missed square-offs, orphaned positions, or unresolved exit failures).
- **Change Control:** Before coding, confirm final Phase 2 task breakdown, affected files/tests, baseline branch/commit, and rollback tag/point. After coding, report changed files, test results, acceptance evidence, and known limitations; do **not** merge to `dev` or enable live trading without separate approval.

---

## 10. Progress & Validation Status Update (`2026-12-06` — `feat/phase2-engine-alignment`)

| Milestone / Round | Outcome (`2026-12-06`) | Key Evidence & Notes |
|---|---|---|
| **Master Phase 2 Core + Adversarial P0/P1** | **Implemented** | `RECOVERY_REQUIRED` multi-orphan state, `EXIT_SUBMISSION_UNKNOWN` non-duplication, `15:15` runner lock, `CONFLICTING_SIGNALS_REJECT` (`T18`), `13:30` MSS pruning, `11:30`/`14:45` sweep cleanup, `status.sh` unified telemetry. |
| **Round 4 & Round 5 (Outage Recovery)** | **Software Complete** | Bounded WS reconnect/backoff & subscription replay in `broker_adapter.py`; `FeedHealthMachine` recovery probes past `FEED_DEAD`; duplicate BUY/SELL guards and pending LIMIT preservation across all three engines; historical candle backfill; [`docs/INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md`](./INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md). |
| **Round 6 & Round 6A (Critical Connectivity)** | **PASS (Software + Localhost PTY Boot)** | Configured `openalgo.api(..., timeout=8.0)` (`OPENALGO_HTTP_TIMEOUT`), synced `is_ws_healthy()` with SDK `connected` & `authenticated`, added single-flight reconnect generation tracking, verified `openalgo` PTY/`tmux` startup (`HTTP=200` in 5s, Analyze Mode active, clean `SIGINT` shutdown), and added [`tests/test_round6a_connectivity.py`](../tests/test_round6a_connectivity.py). Full suite: **`87/87` unit tests passing (`OK`)** + offline `forward_test_runner.py` passing. |
| **Round 6B (Authenticated Market-Weekday Validation)** | **PENDING (Blocked at Preconditions)** | Checked `2026-12-06` (`Sun Dec 6 15:42 IST`): market closed (weekend), OpenAlgo stopped (`HTTP=000`), and Fyers daily access token expired (requires interactive OAuth login on next market weekday). Paper/Analyze defaults remain enabled. |
| **Broker-Side Protective SL Integration** | **PENDING (Separate Workstream)** | `BrokerAdapter.place_stoploss_order()` exists as an unintegrated helper; normal workflows still use software-managed SL monitoring until dedicated lifecycle validation (placement on confirmed fill, exact qty, breakeven/trailing modification, cancellation before exit, and unknown-status recovery) is completed. |
| **Master Phase 3 & Live Trading Approval** | **PENDING / NOT APPROVED** | `engines/stock_liq_vwap/` remains unstarted; live trading remains disabled until Round 6B, Stage FT-2 (`>= 10` sessions **AND** `>= 10` completed trades), and formal sign-off complete. |
