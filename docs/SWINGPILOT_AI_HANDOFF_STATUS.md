# SwingPilot – AI Handoff Update
## Connectivity, Round 7 Post-Market Fixes, Dec 8 Session 1 & Shadow Observer P1 Status

**Update date:** 8 December 2026 (`post-market / EOD`)  
**Trading Branch:** `dev` @ `8c375b51cf8b0d2649d4368cde1824dc8221dab0` *(Round 7 Post-Market BA Fixes merged)*  
**Isolated Research Branch:** `feature/shadow-observer-p1` @ `3504fb80351cb9481beb3a4fe5986f6b4b3edbda` *(worktree `~/trading-projects/option-trailing-algo-p1`, NOT merged to `dev`)*  
**Project:** SwingPilot – `option-trailing-algo`  
**Purpose:** Canonical knowledge-base & NotebookLM status handoff covering completed software/connectivity remediations (`Rounds 5–7`), `2026-12-08` Market Session 1 evidence & `COMPLETE` EOD archive, isolated Shadow Observer P1 completion commit, current forward-validation standing, tomorrow (`2026-12-09`) pre-market readiness gates, and immutable safety guardrails.

---

## 1. Project Overview

SwingPilot is an automated trading system for Indian markets with three independent trading engines:

1. **Options Momentum V4.0** (`engines/options_momentum/engine.py`)
2. **Cash Equity Liquidity Sweep V2.1** (`engines/equity_intraday/engine.py`)
3. **Liquidity Sweep + VWAP (`LIQ_VWAP`)** (`engines/liquidity_vwap/live_runner.py` + `engines/liquidity_vwap/engine.py`)

Alongside the three active Paper/Analyze engines, **Shadow Observer P1** (`shadow_observer/`) exists on the strictly isolated worktree/branch `feature/shadow-observer-p1` as an **offline-only (`allow_live_api=False`)** EOD-to-morning volatility context classifier with zero order placement, zero live API polling, and zero edits to core engine risk or execution logic.

**Non-Negotiable Safety Policy:** All live-market operation remains **Paper / Analyze Mode (`analyze_mode: true`)**. Strategy risk caps, position sizing, and `LIVE` mode authorizations never change without explicit Project Owner sign-off.

---

## 2. Remediation & Engineering History (`Rounds 4–7`)

### Rounds 4–6A Summary (Preserved Baseline)
- **Round 4:** Identified outage-recovery, duplicate-order, `120s` SDK timeout, and unintegrated protective SL gaps. (`NOT APPROVED` for live.)
- **Round 5 (`83` tests):** Added bounded WS reconnect/replay, `FEED_DEAD` recovery, broker position/orderbook reconciliation, orphan adoption, Equity pending-order preservation, per-iteration exception resilience, and `BrokerAdapter.place_stoploss_order()` (unintegrated).
- **Round 6 & 6A (`87/87` tests):** Added configurable `OPENALGO_HTTP_TIMEOUT=8.0s` across all `BrokerAdapter` REST methods, `modify_order()`, `is_ws_healthy()`, single-flight WS reconnect/generation-tracked subscription replay, and PTY/`tmux` OpenAlgo gateway verification.

### Round 6B Execution & Dec 7 Baseline (`96/96` tests)
- **7 December 2026:** Fixed Equity V2.1 outage-recovery coalescing, 429 retry handling, and Opening Range (`09:15–10:15 IST`) hydration recovery (`engines/equity_intraday/engine.py`).
- Implemented read-only EOD collector (`collect_eod.sh` + `scripts/eod_collect.py`) and 4-report framework (`docs/EOD_AI_REPORT_GENERATION_PROMPT.md`).
- **2026-12-07 Classification:** **`SESSION 1 — PARTIAL / BASELINE ACTIVATION`** (tracking began `12:26:50 IST`); excluded from the `5–6` full forward-validation session target.
- Immutable artifacts preserved: `backups/baseline_2026-12-07_round6b/SHA256SUMS.txt` (`3/3 OK`) and `logs/eod_archive/2026-12-07/` (`30/30 OK`, `VERIFIED_FLAT`).

### Round 7 – Post-Market BA Fixes (`8 December 2026`, `dev` @ `8c375b5`, **`102/102` tests PASS**)
Following post-market root-cause analysis of the `2026-12-08` session (`f236d35`), six targeted fixes were implemented and verified in `tests/test_round7_ba_fixes.py` (`6` new regression tests + `96` existing = **`102/102` OK**) before fast-forward merging onto `dev` (`8c375b51cf8b0d2649d4368cde1824dc8221dab0`):

1. **`LIQ_VWAP` Bar-Close Quote Evaluation + Pre-Trade 1R Headroom Guard:**
   - `_manage_open_position()` passes `eval_dt=now` (`quote_dt`) during live `1m` bar rollover so `HH:MM:58` WebSocket ticks are not falsely rejected as `future_timestamp(-60s)` `QUOTE_WARN` skips (genuine future ticks `+20s` ahead of `eval_dt` still fail closed).
   - Pre-trade 1R headroom guard computes `planned_1r_loss = (opt_risk * qty) + estimated_charges_per_trade`; blocks entries exceeding `remaining_headroom` with **`ABORT_INSUFFICIENT_HEADROOM`** (capped at `|daily_max_loss|` even when intraday P&L is positive).
2. **Options Depth Parsing & `NO_DEPTH_LTP_ONLY` Fallback:**
   - `BrokerAdapter._parse_depth_payload()` parses L2 `bids`/`asks` lists and nested `depth.buy`/`sell` payloads; `fetch_on_demand_depth()` provides bounded REST fallback when depth is missing.
   - `OPTIONS_ALLOW_NO_DEPTH_FALLBACK=TRUE` permits `NO_DEPTH_LTP_ONLY` progression when L2 depth is absent in both runtime (`evaluate_option_spread_and_depth`) and `screener.py`, while strictly rejecting valid L2 quotes with wide spreads (`SPREAD_TOO_WIDE`).
3. **Spot Market-Structure Directional Bias & Midday Reassessment:**
   - Replaced fragile negative-breadth tie-breaking during `SIDEWAYS` regimes with `resolve_market_structure_direction()` in `engines/options_momentum/screener.py` / `morning_launch.py` (prioritizing `spot > PDH` $\rightarrow$ `CE` and `spot < PDL` $\rightarrow$ `PE`).
   - Enabled `OPTIONS_ENABLE_MIDDAY_REASSESSMENT=TRUE` for spot-MSS reassessment checkpoints (`10:00`, `10:30`, `11:30`, `12:30` IST when flat).
4. **Structured Options Candidate Telemetry:**
   - Added `CANDIDATE_EVALUATED` / `CANDIDATE_REJECTED` emission (`evaluate_and_emit_candidate_telemetry`) to `logs/v3_telemetry.jsonl` and registered `CANDIDATE_REJECTED` in `scripts/eod_collect.py` (`QUALIFIED_OR_REJECTED_EVENTS`).

---

## 3. Market Session Record — 8 December 2026 (`f236d35` Runtime)

- **Archive Integrity:** `logs/eod_archive/2026-12-08/` collected at `15:21:28 IST`, **`completeness: COMPLETE`**, `warnings: []`, **`30/30` files `SHA256` `OK`**.
- **Broker Snapshot:** **`broker_status: VERIFIED_FLAT`**, `analyze_mode: true`, `open_positions: []`, `open_orders: []`, `rate_limit_lock_before.active: false` (prior Dec 7 lock expired).
- **Per-Engine Outcomes *(executed on pre-Round-7 `dev` @ `f236d35`)*:**
  - **Options Momentum V4.0:** `0` trades (`₹0.00`); hydrated `SENSEX10DEC2684100PE` ladder (`morning_launch.py` selected `PE` on `-0.066%` breadth); blocked across `09:32–13:30 IST` with `NO_DEPTH` and `midday_reassessment_enabled: false` (both diagnosed & resolved in Round 7 `8c375b5`).
  - **Cash Equity Liquidity Sweep V2.1 (`ANALYZE`):** `0` trades (`₹0.00`); Opening Range (`09:15–10:15`) locked for `TECHM`, `TITAN`, `HDFCBANK`, `BAJFINANCE`; `MSS_INVALIDATED` structural invalidations & `BAJFINANCE` `RECLAIM_WINDOW_EXPIRED` (`VOLUME_BELOW_1X_SMA20`); `3` brief feed stale/resumed transitions recovered cleanly; clean handover at `13:15:57 IST` (`SESSION_HANDOVER_1315_NO_POSITION`).
  - **Liquidity Sweep + VWAP (`PAPER`):** `1` trade (`T01` `SENSEX10DEC2684300PE` entered `13:35:00 IST` @ `₹260.0`, `sl=211.24`, `target=406.28`, `FRESH_SWING_HIGH`; closed `14:28:48 IST` @ `₹210.55`, `FULL_STOP_LOSS`, net **`-₹1,044.00`** after `₹55.00` charges). Logged `45` false `future_timestamp` `QUOTE_WARN` skips during `T01` management (root cause fixed post-market in Round 7 `8c375b5`).
- **Forward-Validation Counting Note:** Dec 8 (`f236d35` pre-Round-7 runtime) closed `COMPLETE` and `VERIFIED_FLAT`; per governance policy, post-market Round 7 (`8c375b5`) requires clean full-session forward validation on `dev @ 8c375b5` toward the `5–6` eligible session target without claiming strategy profitability or permanent edge from small samples.

---

## 4. Isolated Shadow Observer P1 Status (`feature/shadow-observer-p1` @ `3504fb8`)

- **Branch & Commit:** `feature/shadow-observer-p1` @ `3504fb80351cb9481beb3a4fe5986f6b4b3edbda` (`15` approved files, parent `1b70436`, isolated worktree `/home/zahsay/trading-projects/option-trailing-algo-p1`). **Clean working tree; NOT merged into `dev`.**
- **Offline Capabilities Implemented:**
  - `shadow_observer/manual_input.py`: Pure-stdlib `--init-templates` CSV/JSON starter generator and `--convert` importer (`"manual-data-based"` provenance, blanks preserved as `None`).
  - `shadow_observer/controller.py`: Added `--validate-only`, `--instrument {ALL,NIFTY,SENSEX}`, `--format {json,text,both}`, and execution clock provenance while keeping wall-clock IST freshness enforcement intact.
  - `shadow_observer/classifier.py` & `models.py`: Preserved original `R1`–`R7` thresholds and `min_distinct_families=2`, adding explicit **`evidence_status="LIMITED_EVIDENCE"`** and capping 2-family (`R1` + `R3`) confidence at **`"LOW"`** with clear non-equivalence warnings.
  - `shadow_observer/collectors.py` & `validator.py`: Auto-derivation for `atm_strike` & `dte`, `MISSING_BAR_INTERVAL` checks, and expiry/DTE consistency validation.
  - **Verification:** `32/32` P1 tests (`tests/test_shadow_observer_p1.py` + 14-case `tests/test_shadow_observer_p1_nifty_manual.py`) and `128/128` full worktree tests passing offline with `allow_live_api=False`.
- **Mandatory P1 Boundary Statements:**
  - **`REAL_MARKET_VALIDATION_PENDING`** — Local Dec 7 / Dec 8 trading archives omit NIFTY index EOD/Morning bars, India VIX, and ATM IV; waiting for user-supplied real NIFTY EOD + morning (`09:20–09:30 IST`) CSV/JSON data for controlled offline replay.
  - **`PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION`** — All volatility thresholds remain provisional and uncalibrated; zero live OpenAlgo/Fyers/NSE/Sensibull API polling added.

---

## 5. Outstanding Critical Safety Issue – Broker-Side Protective Stop-Loss

All three trading engines continue using **software-managed stop-loss monitoring** (option/spot SL evaluated on polling loops with emergency exits). `BrokerAdapter.place_stoploss_order()` remains an unintegrated helper and is **not** wired into normal entry/BE/trailing/exit lifecycles. Broker-side protective SL lifecycle integration + verification remains **mandatory before any live-trading approval**.

---

## 6. Next Action – 2026-12-09 Pre-Market Readiness & Controlled Next Steps

1. **Automated `2026-12-09 08:55–09:14 IST` Pre-Market Readiness Check Only** *(do NOT launch engines or enable `LIVE` trading without explicit Owner authorization)*:
   - Verify OpenAlgo Analyze Mode (`analyze_mode: true`), Fyers token auth, WebSocket health, `VERIFIED_FLAT` `positionbook`/`orderbook`, inactive REST `429` lock, `dev @ 8c375b5` (`102/102` tests baseline), `SHA256SUMS` (`Round 6B 3/3 OK`, `Dec 7 30/30 OK`, `Dec 8 30/30 OK`), and zero duplicate/unexpected processes.
2. **Forward Validation on `dev @ 8c375b5`:** After explicit user launch approval, verify Round 7 post-market fixes in live Analyze/Paper market hours (`OPTIONS_ALLOW_NO_DEPTH_FALLBACK`, spot-structure directional bias + midday reassessment, `CANDIDATE_EVALUATED`/`CANDIDATE_REJECTED` telemetry, zero false `LIQ_VWAP` `future_timestamp` warns, and `ABORT_INSUFFICIENT_HEADROOM` compliance).
3. **Controlled NIFTY Real-Market Offline Replay on P1 (`feature/shadow-observer-p1` @ `3504fb8`):** After market close / whenever the user supplies Dec 7 EOD + Dec 8 morning (or subsequent real NIFTY) data, run offline `manual_input` + `controller --validate-only` / replay in isolated `--data-root` as the first step toward the 10-session calibration plan.

---

## 7. Current Project Readiness Summary

| Area | Current Assessment (`2026-12-08`) |
|---|---|
| Connectivity & Outage Remediations (`Rounds 5, 6A, 6B`) | **PASS** (Paper/Analyze; Round 6B baseline `3/3` SHA256 `OK`) |
| Round 7 Post-Market BA Fixes (`dev` @ `8c375b5`) | **PASS** (Code & regression tests verified: **`102/102` OK**; live Analyze-mode behavior awaits next market session) |
| Read-Only EOD Collector & Archives (`collect_eod.sh`) | **PASS** (`2026-12-07` `30/30 OK`; `2026-12-08` `30/30 OK`, `COMPLETE`, `VERIFIED_FLAT`) |
| Dec 7 Session (`12:26:50+ IST`) | **`SESSION 1 — PARTIAL / BASELINE ACTIVATION`** (excluded from full-session count) |
| Dec 8 Session (`f236d35` runtime) | `COMPLETE` / `VERIFIED_FLAT` archived (`Options 0T ₹0`, `Equity 0T ₹0`, `LIQ_VWAP 1T -₹1,044`) |
| Shadow Observer P1 (`feature/shadow-observer-p1` @ `3504fb8`) | Offline commit **DONE** (`32/32` P1 / `128/128` suite PASS, `allow_live_api=False`, NOT merged); **`REAL_MARKET_VALIDATION_PENDING`**, **`PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION`** |
| Master Phase 2 Stage FT-2 (`>= 10` sessions & `>= 10` trades) | **PENDING** |
| Broker-side protective SL integration | **PENDING** (Unwired helper only; mandatory before live trading) |
| Live trading approval | **NOT APPROVED** (Paper/Analyze only) |

---

## 8. Instructions for NotebookLM / AI Assistants

Use this document as the latest authoritative project status snapshot (`2026-12-08`):

1. Keep `dev` (`8c375b5`, trading engines, `102/102` tests) strictly distinct from `feature/shadow-observer-p1` (`3504fb8`, offline research, `32/32` P1 / `128/128` worktree tests, `allow_live_api=False`, unmerged).
2. Never claim Shadow Observer P1 is real-market validated (`REAL_MARKET_VALIDATION_PENDING`) or threshold-calibrated (`PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION`).
3. Never claim strategy profitability or completed multi-session forward validation from `102/102` unit tests or single/partial market sessions (`Dec 7` / `Dec 8`).
4. Never report broker-side protective SL (`place_stoploss_order()`) as integrated, and never recommend enabling `LIVE` real-money trading.
5. Preserve all immutable EOD archives (`2026-12-07`, `2026-12-08`) and Round 6B baseline checksums (`SHA256SUMS`).
6. Explain status clearly in beginner-friendly Hinglish/English when supporting the project owner while preserving exact technical facts.
