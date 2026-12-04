# SwingPilot Master Implementation, Alignment & Forward-Testing Plan

**Prepared For:** Independent Business Analyst & Tech Specialist Review  
**Reference Documents:**
- [`docs/SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md`](./SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md)
- [`docs/LIQ_VWAP_GAP_ANALYSIS_REPORT.md`](./LIQ_VWAP_GAP_ANALYSIS_REPORT.md)

**Date:** 2026-12-04  
**Status:** Unified Master Plan Only — **No New Code Changes Implemented**

---

## 1. Current Project Baseline & Master Phase Alignment

This document reconciles the **existing Master Project Plan** (Phase 1 Equity V2.1 -> Phase 2 Engine Alignment) with the **BA Review & Stock Options Expansion Roadmap** (`liq_vwap` P0 safety fixes -> Shared Risk/Execution Controls -> `stock_liq_vwap` for `INFY`-type individual-stock options):

| Master Phase | Branch / Scope | Current Status (`2026-12-04`) | Gate to Next Step |
|---|---|---|---|
| **Master Phase 1** | `feat/equity-liquidity-sweep`: Cash Equity Liquidity Sweep V2.1 (`engines/equity_intraday/`) + `engines/common/` (`FeedHealthMachine`, `_verify_protective_exit`, `TelemetryWriter`) | **LIVE IN PAPER/ANALYZE MODE** — Day 1 completed cleanly (`0` trades, `₹0.00`, `13:15` handover); EOD polish (`3c4c763`: `MSS_INVALIDATED` dedup + `30s/60s` equity feed threshold) committed | Complete **Days 2–4 (`3–5` clean Paper Mode sessions)**, then merge `feat/equity-liquidity-sweep` -> `dev` |
| **Master Phase 2** | `feat/phase2-engine-alignment` (cut from `dev` after Phase 1 merge): Align `liquidity_vwap`, `options_momentum`, and `status.sh` onto `engines/common/` **+ BA P0 safety hardening on `liq_vwap`** | **QUEUED NEXT** (`options_momentum` & `liquidity_vwap` untouched on proven baseline during Phase 1 validation) | `tests/test_phase2_alignment.py` + `tests/test_liq_vwap_acceptance.py` green + **10** clean `liq_vwap` paper sessions |
| **Master Phase 3** | Shared Risk/Execution Layer (`₹500/trade` strict cap) + **New `engines/stock_liq_vwap/`** (`INFY`-type individual-stock options reversal) | **PROPOSED (Pending BA & Tech Specialist Approval)** | Replay + `T01–T18` pass + **10–15** clean paper sessions (`>= 15–20` trades across `CE` & `PE`) |

---

## 2. Forward-Testing Continuation Plan on Present Code

### 2.1 Empirical Baseline (`2026-11-30` to `2026-12-04`)
From `logs/liquidity_vwap_telemetry.jsonl` (50 lines across 5 live paper sessions):

| Date | Index | `PRE_MARKET_SET` | `SWEEP_DETECTED` | `SWEEP_EXPIRED` | `ABORT_CAPITAL_BAND` | `ENTRY_FILLED` | `POSITION_CLOSED` |
|---|---|---|---|---|---|---|---|
| `2026-11-30` | `SENSEX` | 11 | 0 | 0 | 0 | 0 | 0 |
| `2026-12-01` | `SENSEX` | 2 | 7 | 6 | 0 | 0 | 0 |
| `2026-12-02` | `NIFTY` | 2 | 4 | 3 | 0 | 0 | 0 |
| `2026-12-03` | `NIFTY` | 1 | 3 | 2 | 1 | 0 | 0 |
| `2026-12-04` | `SENSEX` | 1 | 4 | 2 | 1 | 0 | 0 |
| **Total (5 Days)** | **—** | **17** | **18** | **13** | **2** | **0** | **0** |

### 2.2 Recommended Forward-Testing Sessions
1. **Stage FT-1 — Present Baseline Observation (Days 2–4 / Next `2–4` Sessions, Paper Mode Only):**
   - Keep `feat/equity-liquidity-sweep` (`Equity V2.1` + EOD polish `3c4c763`) completing its **3–5 day Paper Mode batch**, while existing `liq_vwap` and `options_momentum` continue running **untouched** in Paper/Analyze mode during tech-specialist review.
   - Collect additional `liq_vwap` sweep-to-reclaim and `ABORT_CAPITAL_BAND` diagnostics before merging `feat/equity-liquidity-sweep -> dev`.
   - *Safety rule:* Keep `LIQUIDITY_VWAP_PAPER_MODE=True` strictly (`Analyze` mode only) until Master Phase 2 / P0 safety fixes are deployed.
2. **Stage FT-2 — Post-Phase 2 Index Validation (`10` Full Market Sessions, Target `>= 10` Completed Paper Trades):**
   - Run after `feat/phase2-engine-alignment` (Master Phase 2 + BA P0 safety hardening) merges.
   - Proves `15:15` square-off, SL monitoring during feed drops, `_verify_protective_exit`, partial fills, restart recovery (`trade_counter` + open position), `₹55` net-charge accounting, and `options_momentum` `10:00`/`11:30` `CE <-> PE` MSS reassessment.
3. **Stage FT-3 — Post-Phase 3 `stock_liq_vwap` Validation (`10–15` Market Sessions, Target `>= 15–20` Paper Trades across `CE` & `PE`):**
   - Proves the separate `stock_liq_vwap` individual-stock options engine under Spec §11 metrics before any live capital consideration.

---

## 3. Direct Answers to the 8 BA Review Questions

### Q1. Which P0 bugs should be fixed immediately (combined into Master Phase 2 Kickoff)?
1. **`15:15` Hard Square-Off Bypass (`engines/liquidity_vwap/live_runner.py:659-665`):** At `now_t >= 15:15`, `current_bar.timestamp` is still `15:14`, so `engine.on_1m_bar(current_bar)` skips `t >= 15:15` (`engine.py:547`) and `live_runner.py` breaks out with an open position; `line 663` also passes `spot_ltp = 0.0` when `current_bar is None`.
2. **Blind Spot During Feed Interruptions (`live_runner.py:678-697`):** `continue` on stale spot (`line 683`) skips `check_open_position_tick` (`pos.option_sl` / `pos.option_target`), and `continue` on stale option (`line 697`) skips `current_bar` and `index_sl_hit`.
3. **Stale Cache on SL Checks & Unsafe Exit Price Fallback (`engine.py:811-813, 857-861`):** `_manage_open_position` calls `fetch_live_ltp` without `for_order_entry=True`; `_exit_position` falls back to `pos.option_entry` on quote failure.
4. **Unverified Exits & Missing Partial-Fill Reconciliation (`engine.py:442-476`):** `place_exit_order` does not call `_verify_protective_exit`; `place_entry_order` ignores `filled_quantity` and `get_orderbook()`.
5. **Restart Recovery Gaps (`engine.py:576`, `live_runner.py:585-594`):**
   - `on_1m_bar` checks `len(self.closed_positions) >= max_daily_trades` instead of `self.trade_counter >= max_daily_trades` (resets on restart).
   - No open-position state file or `get_positions()` reconciliation on restart.
6. **Session-Boundary `active_sweep` Cleanup, `max_sweep` Guard & Log Off-By-One (`engine.py:586-595, 650-661`):** Sweeps armed before `11:30`/`14:45` linger orphaned (`T17`), `_evaluate_1m_confirmation` never checks `overshoot > max_sweep` on Bars `1..N`, and `SWEEP_EXPIRED` logs `"bars": 8` after `7` bars.

### Q2. Which fixes could affect existing tested behaviour?
| Proposed Change | Existing Behaviour / Test Affected | Risk & Mitigation |
|---|---|---|
| Changing `sweep.level.used = True` on `ABORT_CAPITAL_BAND` / `ABORT_OPTION_VWAP` (`engine.py:698, 728`) | `test_commit8_liq_vwap_v2.py` asserts `eng.position is None` on `ABORT_OPTION_VWAP`; `forward_test_runner.py` relies on single-fire consumption. | **Require explicit BA approval** before changing abort consumption; keep existing behavior unless approved. |
| Calling `for_order_entry=True` inside `_manage_open_position` (`engine.py:811`) | Safe in `SIMULATION` / `offline_sim=True`; in live mode falls back to cooldown-guarded REST instead of `15–30s` `stale_cache`. | Pair with `FeedHealthMachine` (`60s` REST cooldown + `rest_rate_limit_lock.json`). |
| Deducting `ESTIMATED_CHARGES_PER_TRADE` (`₹55.00`) in `liq_vwap` (`pnl_net` & `daily_pnl`) | Changes exact `realized_pnl` values (`2795.0 -> 2740.0`) in `forward_test_runner.py` assertions/logs if `cost=55.0` applies to `FORWARD_TEST` too. | Apply `₹55` net-charge deduction cleanly and update `forward_test_runner.py` / `test_phase2_alignment.py` expectations explicitly after BA/Phase 2 sign-off. |
| Adding `max_sweep` guard in `_evaluate_1m_confirmation` & `13:30` MSS pruning | Could invalidate deep multi-bar sweeps if a test intentionally pushes `sweep_extreme > max_sweep` after Bar 0. | Verify `test_commit8_liq_vwap_v2.py` (`16 pts <= 45 pts` NIFTY `max_sweep`) remains well inside bounds. |
| Modifying `sweep_expiry_candles` (`5/7 -> 4`) or adding `₹500/trade` cap on index `liq_vwap` | **Directly breaks** `test_commit8_liq_vwap_v2.py:64-86` (`5/7`-bar window) and `NIFTY` 1-lot index trades (`10` pt SL = `₹650 > ₹500`). | **Keep `liq_vwap` index rules untouched**; enforce `₹500/trade` and V1.0 rules in `stock_liq_vwap` + shared `RiskAuthorizer`. |

### Q3. Which components can safely be reused for `stock_liq_vwap`?
- `engines/common/feed_health.py`: `FeedHealthMachine` (`30s` stale / `60s` dead cash-equity thresholds), `_verify_protective_exit`, `is_cross_process_rate_limited`, `trigger_cross_process_rate_limit`.
- `engines/common/lifecycle.py`: `EnginePhase`, `EngineSubstate`, `TelemetryWriter` (`Asia/Kolkata` `+05:30` JSONL), `recover_daily_stats_from_telemetry`.
- `engines/equity_intraday/levels.py`: `SymbolLevelEngine`, `EquityLevel`, `LevelType` (`PDH`/`PDL`/`ORH`/`ORL`/`EQH`/`EQL`/`FSH`/`FSL`), `cluster_levels`, non-look-ahead 5-bar fractals, and MSS tracking.
- `engines/equity_intraday/screener.py` & `engines/options_momentum/screener.py`: PDH/PDL disk cache patterns, `_open_symtoken_ro`, `_parse_expiry_date` (extended to `OPTSTK` on `NFO`).
- `broker_adapter.py`: `subscribe_batch`, `get_quote(allow_rest=False/True, for_order_entry=...)`, `get_multiquotes`, `fetch_on_demand_depth`, `place_market_order`, `place_limit_order`, `get_orderbook`, `get_positions`, `fetch_intraday_history`.

### Q4. What new modules and files are required?
- **In Master Phase 2 (`feat/phase2-engine-alignment`):**
  - New test file: `tests/test_phase2_alignment.py`
  - New acceptance test file: `tests/test_liq_vwap_acceptance.py`
  - *(Optional/Recommended during Phase 2 or Phase 3 Prep)* Shared execution/risk helpers: `engines/common/execution.py` and `engines/common/risk.py`, plus `tests/test_common_risk_execution.py`
- **In Master Phase 3 (`stock_liq_vwap` Expansion):**
  - `engines/stock_liq_vwap/__init__.py`
  - `engines/stock_liq_vwap/models.py`
  - `engines/stock_liq_vwap/universe.py`
  - `engines/stock_liq_vwap/structure.py`
  - `engines/stock_liq_vwap/engine.py`
  - `engines/stock_liq_vwap/live_runner.py`
  - `engines/stock_liq_vwap/eval_report.py`
  - `tests/test_stock_liq_vwap.py`

### Q5. What are the dependencies and implementation order?
```text
Stage FT-1: Finish Days 2-4 Paper Mode Batch on feat/equity-liquidity-sweep (3-5 sessions)
   │   [Merge feat/equity-liquidity-sweep -> dev]
   ▼
Master Phase 2 (feat/phase2-engine-alignment):
   ├── Workstream A: liquidity_vwap P0 Safety Fixes + Master Phase 2 Alignment
   │     (15:15 fix, feed-drop SL fix, _verify_protective_exit, partial fills, restart recovery,
   │      trade_counter fix, max_sweep confirmation guard, 13:30 MSS pruning, ₹55 net charges,
   │      TelemetryWriter + FeedHealthMachine migration)
   ├── Workstream B: options_momentum Alignment
   │     (v3_telemetry.jsonl + IST clocks, 10:00 & 11:30 CE<->PE MSS reassessment,
   │      FeedHealthMachine + _verify_protective_exit)
   ├── Workstream C: status.sh Unified JSONL Summary (v3 + equity + liq_vwap + CSV fallback)
   └── Workstream D: tests/test_phase2_alignment.py + tests/test_liq_vwap_acceptance.py
   │
   ├──► Stage FT-2: Validate stabilized liq_vwap + aligned engines (10 Paper sessions)
   ▼
Shared Risk & Execution Layer (engines/common/risk.py + execution.py):
   │   [Strict ₹500/trade risk authorizer, actual contract lot-size, cost/slippage, spread/liquidity]
   ▼
Master Phase 3 (engines/stock_liq_vwap/):
   │   [Configurable F&O stock universe, 3m context + 1m entry, PDH/PDL/ORH/ORL/swings,
   │    real-volume underlying VWAP + volume + MSS, option validation, T01-T18 replay suite]
   ▼
Stage FT-3: Forward Validation of stock_liq_vwap (10-15 Paper sessions + Spec §11 report)
```

---

## 4. Complete File-by-File Implementation Plan

### Master Phase 2 — Alignment + P0 Safety (`feat/phase2-engine-alignment`, after `feat/equity-liquidity-sweep` -> `dev`)

| File | Workstream | Exact Planned Changes | Preserves / Guards |
|---|---|---|---|
| `engines/liquidity_vwap/models.py` | A / P0 | Add `state_path` (`logs/liquidity_vwap_state.json`) and `estimated_charges_per_trade` (`55.0` from `config.ESTIMATED_CHARGES_PER_TRADE`). | Preserves existing `EngineConfig` window & sweep defaults. |
| `engines/liquidity_vwap/liquidity_tracker.py` | A | Add `prune_opposite_levels_on_mss(...)` at `13:30` IST handover when spot prints confirmed MSS; keep zero-synthetic-VWAP guard (`volume <= 0`) and `2n+1` fractal logic intact. | Preserves `on_1m_candle` & `scan_for_sweep` signature compatibility. |
| `engines/liquidity_vwap/engine.py` | A / P0 | 1. **Canonical 7-State + IST Telemetry:** Map states to `EnginePhase`/`EngineSubstate` and emit unified `Asia/Kolkata` JSONL via `TelemetryWriter` (`mfe_r`, `mae_r`, `pnl_net`, `reject_reason`).<br>2. **Real Net P&L:** Deduct `₹55.00` round-trip charges in `_exit_position` (`pnl_net`, `daily_realized_pnl`).<br>3. **Restart `trade_counter` Fix:** Enforce `self.trade_counter >= self.cfg.max_daily_trades` in `on_1m_bar`.<br>4. **`max_sweep` Guard:** In `_evaluate_1m_confirmation`, invalidate sweep (`used=True`) if `sweep_extreme` exceeds `max_sweep`.<br>5. **`15:15` & Boundary Safety:** Add `force_squareoff_eod(now_dt, spot_ltp)` and `expire_stale_window_sweep(now_dt)` across `11:30`/`14:45` (`T17`); fix `SWEEP_EXPIRED` `"bars"` count.<br>6. **Execution & Restart Hardening:** Migrate `SharedBrokerBridge` to `FeedHealthMachine` + `_verify_protective_exit` (`orderbook` + `positionbook`), pass `for_order_entry=True` on SL/exit LTP fetches, handle partial fills (`get_orderbook`), add duplicate-order guard, persist `logs/liquidity_vwap_state.json`, reconcile `get_positions()` on startup, and enforce `config.get_lot_size()` on `expiry_map` fallback. | Preserves `5/7`-bar reclaim window, `ABORT_CAPITAL_BAND`, `ABORT_OPTION_VWAP`, and `offline_sim=True` unit tests. |
| `engines/liquidity_vwap/live_runner.py` | A / P0 | 1. Replace standalone `FeedHealthWatchdog` with `engines/common/feed_health.py:FeedHealthMachine` (`30s/60s` or `60s` REST cooldown + `logs/rest_rate_limit_lock.json`).<br>2. Fix `15:15` loop exit (`lines 659-665`) to invoke `engine.force_squareoff_eod(now, last_spot_ltp)`.<br>3. Decouple `engine.position` SL/target monitoring from `if not is_fresh_tick: continue` (`line 683`) / `if not opt_fresh: continue` (`line 697`).<br>4. Call `engine.reconcile_on_startup()` before entering loop. | Preserves `FORWARD_TEST` telemetry exclusion and `--skip-history` / `--paper` / `--live` CLI. |
| `engines/options_momentum/engine.py` & `screener.py` | B | 1. Emit canonical 7-state `Asia/Kolkata` telemetry to `logs/v3_telemetry.jsonl` via `TelemetryWriter` alongside `v3_paper_trades_log.csv`, replacing naive `datetime.now()` with `ZoneInfo("Asia/Kolkata")`.<br>2. Add cool-down-gated directional reassessment at **`10:00` IST** and **`11:30` IST** (`in_trade == False` only): if spot breaks confirmed intraday `FSH`/`FSL` + crosses `Spot VWAP` + Sensex-30 breadth flips (reading `logs/market_regime_state.json`), run **1** rate-limit-safe re-screen to swap `CE <-> PE` strikes within `[₹4,000, ₹5,500]/lot`.<br>3. Replace `MAX_QUOTE_FAILURES = 10` and unverified exit with `FeedHealthMachine` + `_verify_protective_exit`. | Zero impact when `in_trade == True` or `429`-locked; preserves `OptionsRiskHeadroomGuard` & `validate_order_capital_band`. |
| `status.sh` | C | Update parser to summarize `logs/v3_telemetry.jsonl`, `logs/equity_sweep_telemetry.jsonl`, and `logs/liquidity_vwap_telemetry.jsonl` uniformly, with fallback for legacy `pnl` fields and CSV logs. | Read-only status diagnostic; preserves existing 1-line summary readability. |
| `tests/test_phase2_alignment.py` & `tests/test_liq_vwap_acceptance.py` *(new)* | D / P0 | Test `liq_vwap` `₹55` charge deduction, restart `trade_counter` cap, `15:15` rollover square-off, feed-drop SL monitoring, `11:30`/`14:45` `active_sweep` cleanup, `max_sweep` confirmation invalidation, `13:30` MSS pruning, partial fills, `_verify_protective_exit`, restart open-position recovery, `options_momentum` `10:00`/`11:30` `CE <-> PE` rotation (blocked when `in_trade` or `429`), and `status.sh` JSONL parsing. | Keeps all `43` existing tests green (`./venv/bin/python -m unittest discover -s tests -q`). |

### Shared Risk/Execution Layer + Master Phase 3 — New `stock_liq_vwap` Engine

| File | Phase | Exact Planned Changes |
|---|---|---|
| `engines/common/execution.py` *(new)* | Shared Layer | Reusable `OrderExecutionManager`: duplicate-order guard, marketable-LIMIT / LIMIT execution, partial-fill reconciliation (`get_orderbook`), `_verify_protective_exit` retry/escalation, and startup `get_positions()` reconciliation. |
| `engines/common/risk.py` *(new)* | Shared Layer | Reusable `RiskAuthorizer`: enforces strict per-trade max risk (`₹500.0` for `stock_liq_vwap`) separating per-trade risk, daily loss cap, and lot capital; `(entry - sl) * lot_qty * lots + est_charges + slippage`; rejects whenever 1 lot exceeds `₹500`. |
| `tests/test_common_risk_execution.py` *(new)* | Shared Layer | Unit tests for `₹500` rejection, cost/slippage buffers, partial fills, duplicate-order block, and exit verification failures. |
| `engines/stock_liq_vwap/{__init__,models,universe,structure,engine,live_runner,eval_report}.py` *(new)* | Phase 3 | Dedicated multi-symbol individual-stock options reversal engine (`INFY`-type workflows): configurable F&O stock universe, `OPTSTK` `symtoken` eligibility/lot/strike-step, 3m context (`PDH`/`PDL`/`ORH`/`ORL`/swings, real-volume VWAP, volume ratio, protected-swing MSS) + 1m entry confirmation (`<= 4` bars), option spread/volume/EMA/VWAP validation, strict `₹500/trade` risk enforcement, `+1.5R` cost-protected BE, `3R` target, `15:15` square-off, Spec §9 telemetry, and Spec §11 metrics evaluator. |
| `tests/test_stock_liq_vwap.py` *(new)* | Phase 3 | Full Spec §10 `T01–T18` historical replay & deterministic simulation tests (bullish `PDL->CE` & bearish `PDH->PE` on `INFY`). |

---

## 5. Readiness Evidence & Explicit Approvals Needed

### Q6 & Q7. Verification, Replay & Forward-Test Evidence Required
1. **Unit & Regression Gate:** All existing `43` tests + `test_phase2_alignment.py` + `test_liq_vwap_acceptance.py` + `test_common_risk_execution.py` + `test_stock_liq_vwap.py` (`T01–T18`) passing.
2. **Historical Replay Evidence (`stock_liq_vwap`):** Multi-week replay on `1m` + `3m` F&O stocks (`INFY`, `RELIANCE`, `TCS`, etc.) proving zero look-ahead bias and reporting Spec §11 metrics separately for `CE` vs. `PE`, `PDH` vs. `PDL`, `ORH` vs. `ORL`, and early vs. afternoon sessions.
3. **Paper-Trading Evidence:**
   - **Master Phase 1 (`Equity V2.1`):** `3–5` clean Paper Mode sessions before merging `feat/equity-liquidity-sweep -> dev`.
   - **Master Phase 2 (`liq_vwap` + `options_momentum`):** `10` clean sessions post-Phase 2 (`0` missed `15:15` exits, `0` orphaned positions, `0` stale-feed SL skips).
   - **Master Phase 3 (`stock_liq_vwap`):** `10–15` clean sessions (`>= 15–20` completed paper trades across `CE` & `PE`) with observed slippage/charges matching assumptions.

### Q8. Explicit Approvals Required Before Coding
1. **Master Phase 1 Continuation:** Confirm finishing Days 2–4 (`3–5` sessions) on `feat/equity-liquidity-sweep` (`3c4c763`) before merging to `dev`.
2. **Master Phase 2 + P0 Scope Approval:** Approve combining BA's P0 safety fixes (`15:15` exit, feed-drop SL, `_verify_protective_exit`, partial fills, restart open-position recovery, boundary cleanup) with Master Phase 2 (`feat/phase2-engine-alignment` for `liquidity_vwap` + `options_momentum` + `status.sh`).
3. **Risk & Strike Decisions (`D1`/`D2`):** Confirm keeping `₹1,200` daily / `1`-lot capital band on index `liq_vwap` while enforcing strict `₹500/trade` on `stock_liq_vwap`, and decide whether `ABORT_CAPITAL_BAND`/`ABORT_OPTION_VWAP` should keep permanently marking `PDH`/`PDL` `used=True` or apply a cooldown.
4. **Master Phase 3 Authorization:** Approve scaffolding `engines/common/{execution,risk}.py` and `engines/stock_liq_vwap/` after Master Phase 2 sign-off.
