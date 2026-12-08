# Shadow Observer P1 — Validation Results (`NIFTY`-First + Manual Fixture Workflow)

- **Worktree / Branch:** `/home/zahsay/trading-projects/option-trailing-algo-p1` (`feature/shadow-observer-p1`)
- **Base Commit:** `1b70436ea0f0ae31ff98bb5ddf13f627b2c5d4e1` (uncommitted per guardrail)
- **Protected `dev` Branch:** `/home/zahsay/trading-projects/option-trailing-algo` (`dev` @ `8c375b51cf8b0d2649d4368cde1824dc8221dab0`) — untouched

---

## 1. Validation Status Separation

| Milestone | Status | Details |
|---|---|---|
| **1. Implementation Complete** | **COMPLETE (Offline P1 Scope)** | CSV/JSON workflow, auto-derivation, missing-interval & expiry/DTE guards, `LIMITED_EVIDENCE` safeguard, trader-facing reports. |
| **2. Synthetic Tests Passed** | **COMPLETE (`32/32` P1, `128/128` full worktree)** | All deterministic `StaticFixtureProvider` NIFTY scenarios, wall-clock freshness rejection, and isolation checks passed. |
| **3. Real-Market Validation** | **`REAL_MARKET_VALIDATION_PENDING`** | Dec 7 `NIFTY` OHLC and Dec 8 `09:20–09:30 IST` real market observations are not present in local archives and have NOT been fabricated. |
| **4. Threshold Calibration** | **PENDING** | Thresholds remain `PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION`; classifier is NOT production-calibrated. |

---

## 2. Automated Test Suite Results (Final Code Run)

| Suite | Command | Result | Duration |
|---|---|---|---|
| P1 + NIFTY Manual Suite | `../option-trailing-algo/venv/bin/python -m unittest tests.test_shadow_observer_p1 tests.test_shadow_observer_p1_nifty_manual -v` | **`32 / 32 OK`** | `4.592s` |
| Full Worktree Regression | `../option-trailing-algo/venv/bin/python -m unittest discover -s tests -q` | **`128 / 128 OK`** | `9.759s` |

---

## 3. Reconciled `NIFTY`-First Validation Matrix (14 Distinct Synthetic Cases)

All cases below are **synthetic offline fixtures** (`StaticFixtureProvider`, `instruments=("NIFTY",)`), run deterministically with `TEST_INJECTED` `reference_now_ist = 2026-12-08T09:29:00+05:30` (except wall-clock checks in `test_04`).

### A. Rule-by-Rule Observed Values for Cases 1–4
- **Case 1 (`HIGH`):** `R1=1.6154%` (`HIGH`), `R2=30.3057%` (`HIGH`), `R3=0.9615%` (`HIGH`), `R4=57.7862%` (`HIGH`), `R5=1.9068x` (`HIGH`), `R6=21.2` (`HIGH`), `R7=23.5%` (`HIGH`) $\rightarrow$ All `5/5` families `HIGH`.
- **Case 2 (`NORMAL`):** `R1=0.8462%` (`NORMAL`), `R2=12.8618%` (`NORMAL`), `R3=0.25%` (`NORMAL`), `R4=16.3292%` (`NORMAL`), `R5=1.2696x` (`NORMAL`), `R6=14.9` (`NORMAL`), `R7=15.1%` (`NORMAL`) $\rightarrow$ All `5/5` families `NORMAL`.
- **Case 3 (`LOW`):** `R1=0.3462%` (`LOW`), `R2=2.5082%` (`LOW`), `R3=0.0769%` (`LOW`), `R4=1.1648%` (`LOW`), `R5=0.4644x` (`LOW`), `R6=10.6` (`LOW`), `R7=9.8%` (`LOW`) $\rightarrow$ All `5/5` families `LOW`.
- **Case 4 (`Isolated Opening Gap`):** `R3=0.85%` (`HIGH`); all other 6 rules (`R1, R2, R4, R5, R6, R7`) `NORMAL` $\rightarrow$ `OPENING_GAP=HIGH`, `4/5` families `NORMAL`.

### B. Full 14-Case Expected vs. Actual Matrix

| # | Case | Test Location | Expected Regime / Confidence / Evidence | Actual Outcome | Status |
|---|---|---|---|---|---|
| 1 | **HIGH volatility** (`5/5` `HIGH`) | `test_01` (#1) | `HIGH VOLATILITY` / `HIGH` / `FULL_EVIDENCE` | `HIGH VOLATILITY` / `HIGH` / `FULL_EVIDENCE` | **PASS** |
| 2 | **NORMAL volatility** (`5/5` `NORMAL`) | `test_01` (#2) | `NORMAL VOLATILITY` / `HIGH` / `FULL_EVIDENCE` | `NORMAL VOLATILITY` / `HIGH` / `FULL_EVIDENCE` | **PASS** |
| 3 | **LOW volatility** (`5/5` `LOW`) | `test_01` (#3) | `LOW VOLATILITY` / `HIGH` / `FULL_EVIDENCE` | `LOW VOLATILITY` / `HIGH` / `FULL_EVIDENCE` | **PASS** |
| 4 | **Isolated opening gap** (`R3=HIGH`, rest `NORMAL`) | `test_01` (#4) | `NORMAL VOLATILITY` / `HIGH` / `FULL_EVIDENCE` | `NORMAL VOLATILITY` / `HIGH` / `FULL_EVIDENCE` | **PASS** |
| 5 | **Missing morning candles** (`bars=[]`) | `test_01` (#5) | `NORMAL VOLATILITY` (`4/5`, `R4`/`R5` unavailable) | `NORMAL VOLATILITY` (`4/5`, `morning_realized_vol_pct` unavailable) | **PASS** |
| 6 | **Missing daily history** (`bars=[]`, `prior_daily_closes=[]`) | `test_01` (#6) | `NORMAL VOLATILITY` (`4/5`, `R2`/`R5` unavailable) | `NORMAL VOLATILITY` (`4/5`, `eod_realized_vol_pct` & ratio unavailable) | **PASS** |
| 7 | **Missing India VIX** | `test_01` (#7) | `NORMAL VOLATILITY` (`4/5`, `R6` unavailable) | `NORMAL VOLATILITY` (`4/5`, `india_vix` unavailable) | **PASS** |
| 8 | **Missing ATM IV** | `test_01` (#8) | `NORMAL VOLATILITY` (`4/5`, `R7` & `iv_direction` unavailable) | `NORMAL VOLATILITY` (`4/5`, `atm_iv_pct` unavailable) | **PASS** |
| 9 | **Stale EOD snapshot** (`> 4d` age) | `test_01` (#9) | `INSUFFICIENT DATA` (`STALE_DATA`) | `INSUFFICIENT DATA` (`STALE_DATA`, `NONE`) | **PASS** |
| 10 | **Stale Morning snapshot** (`> 300s` age) | `test_01` (#10) | `INSUFFICIENT DATA` (`STALE_DATA`) | `INSUFFICIENT DATA` (`STALE_DATA`, `NONE`) | **PASS** |
| 11 | **Insufficient evidence families** (`2/5` when `min=3`) | `test_01` (#11) | `INSUFFICIENT DATA` (`INSUFFICIENT_EVIDENCE`) | `INSUFFICIENT DATA` (`INSUFFICIENT_EVIDENCE`, `NONE`) | **PASS** |
| 12 | **Minimum 2-family (`LIMITED_EVIDENCE` default)** | `test_01` (#12) | `NORMAL VOLATILITY` / `LOW` / `LIMITED_EVIDENCE` (`2/5`) | `NORMAL VOLATILITY` / `LOW` / `LIMITED_EVIDENCE` (`2/5`) | **PASS** |
| 13 | **Missing candle interval** (`09:21` omitted) | `test_03` | `INSUFFICIENT DATA` (`MISSING_BAR_INTERVAL`) | `INSUFFICIENT DATA` (`MISSING_BAR_INTERVAL`, `NONE`) | **PASS** |
| 14 | **DTE / expiry mismatch** (`dte=5` vs `2`) | `test_03` | `INSUFFICIENT DATA` (`is_valid=False`) | `INSUFFICIENT DATA` (`is_valid=False`, `NONE`) | **PASS** |

*(Additional non-matrix verification tests in `tests/test_shadow_observer_p1_nifty_manual.py`: `test_02` CSV templates + auto-derived `atm_strike=26100.0` / `dte=2` + no zero-substitution; `test_04` CLI `--instrument NIFTY --validate-only` & wall-clock post-`15:30 IST` `STALE_DATA` rejection; `test_05` AST zero-live-API/trading import guard.)*
