# Shadow Observer P1 — Completion Report (`feature/shadow-observer-p1`)

- **Worktree / Branch:** `/home/zahsay/trading-projects/option-trailing-algo-p1` (`feature/shadow-observer-p1`)
- **Base Commit:** `1b70436ea0f0ae31ff98bb5ddf13f627b2c5d4e1` (working-tree additions uncommitted per task guardrail)
- **Live Trading / API Guard:** `allow_live_api=False` enforced; **0** live API/broker/OpenAlgo/NSE/Sensibull calls
- **Protected `dev` Branch:** Untouched (`8c375b51cf8b0d2649d4368cde1824dc8221dab0`)

---

## 1. Current P1 Validation Status (Strict Distinction)

| Dimension | Status | Notes |
|---|---|---|
| **Implementation Complete** | **YES (P1 Offline Scope)** | Manual CSV/JSON workflow, auto-derivation, fail-closed validation, `LIMITED_EVIDENCE` safeguard, trader reports, and NIFTY scenarios complete. |
| **Synthetic Tests Passed** | **YES** | Deterministic synthetic NIFTY matrix + P1 + full worktree tests passed offline under controlled & wall-clock checks. |
| **Real-Market Validation** | **`REAL_MARKET_VALIDATION_PENDING`** | Local Dec 7 / Dec 8 archives omit NIFTY EOD/Morning and `09:20–09:30 IST` ticks/VIX/IV; awaiting user-supplied real CSV/JSON exports. |
| **Threshold Calibration** | **PENDING** | All bounds remain `PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION`; NOT calibrated or production-ready. |

---

## 2. Initial Inspection & Gaps Identified

1. **ATM Strike & DTE Auto-Derivation Missing (`collectors.py`):** Previously left `None` when omitted.
2. **Missing Interval & Expiry/DTE Consistency Checks (`validator.py`):** `MISSING_BAR_INTERVAL` and `_validate_expiry_and_dte` were absent.
3. **Two-Family Minimum Evidence Labeling Missing (`models.py`, `classifier.py`, `reporting.py`):** Default `min_distinct_families=2` allowed minimum OHLC-only classification (`EOD_PRICE_VOLATILITY` `R1` + `OPENING_GAP` `R3`) to report `confidence="MEDIUM"` without an explicit `LIMITED_EVIDENCE` warning.
4. **Manual CSV/JSON Fixture & Pre-Validation CLI Missing (`manual_input.py`, `controller.py`):** Added template creation, CSV-to-fixture importer, `--instrument`, and `--validate-only`.
5. **Trader-Facing Report Completeness (`reporting.py`):** Added EOD/Morning timestamps, provenance (`manual-data-based`, `WALL_CLOCK_IST` vs `TEST_INJECTED`), `[OBSERVED]`/`[CALCULATED]`/`[UNAVAILABLE]` tags, `R1`–`R7` table, and `5`-family table.
6. **NIFTY Fixture Alignment & Matrix Reconciliation (`tests/test_shadow_observer_p1_nifty_manual.py`):** Re-calibrated synthetic NIFTY `HIGH`, `NORMAL`, `LOW`, and isolated `OPENING_GAP` bars so every rule `R1`–`R7` genuinely lands inside its intended threshold band, and reconciled all test cases cleanly.

---

## 3. Changes Implemented

| Module | Summary of Change |
|---|---|
| `shadow_observer/models.py` | Added `evidence_status` field on `ClassificationResult` (`FULL_EVIDENCE`, `PARTIAL_EVIDENCE`, `LIMITED_EVIDENCE`, `INSUFFICIENT_EVIDENCE`). |
| `shadow_observer/classifier.py` | Enforces explicit `LIMITED_EVIDENCE` tagging and caps 2-family classifications (`2/5` distinct families, `5/7` rules missing) at `confidence="LOW"` with clear non-equivalence explanation; keeps thresholds untouched. |
| `shadow_observer/collectors.py` | Added `derive_atm_strike` (`NIFTY=50`, `SENSEX=100` rounding) and `derive_dte` (`expiry_date - trading_date`); tracks derived fields in `raw_metadata["derived_fields"]`. |
| `shadow_observer/validator.py` | Added `MISSING_BAR_INTERVAL` gap check in `validate_intraday_bars` and `_validate_expiry_and_dte` consistency checks across EOD, Morning, and EOD-Morning cross-checks. |
| `shadow_observer/providers.py` | Propagates top-level `"data_source"` into `raw_metadata["data_source"]`. |
| `shadow_observer/manual_input.py` | Pure-stdlib template writer (`--init-templates`) and CSV-to-StaticFixture converter (`--convert`) tagging `"manual-data-based"` and preserving blanks/`NA` as `None`. |
| `shadow_observer/controller.py` | Added `validate_fixtures()`, `--instrument {ALL,NIFTY,SENSEX}`, `--validate-only`, `--format {json,text,both}`, and `execution_clock` tracking without weakening wall-clock freshness. |
| `shadow_observer/reporting.py` | Surfaces `evidence_status`, timestamps, provenance, `[OBSERVED]`/`[CALCULATED]`/`[UNAVAILABLE]`/`[TEST_INJECTED]`, `R1`–`R7` table, and `5`-family table in Markdown & CLI text output. |
| `tests/test_shadow_observer_p1.py` | Updated `_sample_eod`/`_sample_morning` default `dte=None` for DTE-expiry consistency across multi-date tests. |
| `tests/test_shadow_observer_p1_nifty_manual.py` | Deterministic NIFTY scenario matrix (`R1`–`R7` & 5-family assertions), CSV/JSON workflow tests, missing-interval/DTE-mismatch tests, CLI wall-clock tests, and `LIMITED_EVIDENCE` check. |

---

## 4. Exact Classifier Dependency Audit (`R1`–`R7`)

| Field / Input | Dependency Class | Rules / Families Fed | Context / Exact Code Reality |
|---|---|---|---|
| `eod.daily_range_pct` *(from `index_high`, `index_low`, `index_close`)* | Direct classifier metric *(calculated)* | `R1_EOD_RANGE_PCT` $\rightarrow$ `EOD_PRICE_VOLATILITY` | Calculated in `collectors.py`; evaluated directly in `classifier.py`. |
| `eod.realized_vol_pct` *(from EOD `bars` $\ge 3$, else `prior_daily_closes` $\ge 3$)* | Direct classifier metric *(calculated)* | `R2_EOD_RV_PCT` $\rightarrow$ `EOD_PRICE_VOLATILITY`; denominator of `R5` | If both EOD `bars` and `<3` closes are omitted, `R2` and `R5` stay `UNAVAILABLE`. |
| `morning.opening_gap_pct` *(from `morning.open_price`, `eod.index_close`)* | Direct classifier metric *(calculated)* | `R3_OPENING_GAP_ABS_PCT` $\rightarrow$ `OPENING_GAP` | Mandatory OHLC minimum always computes this. |
| `morning.morning_realized_vol_pct` *(from Morning `bars` $\ge 3$ in `09:15–09:30`)* | Direct classifier metric *(calculated)* | `R4_MORNING_RV_PCT` & `R5` $\rightarrow$ `MORNING_INTRADAY_VOL` | Only unlocked by valid Morning intraday `bars` ($\ge 3$). |
| `morning.india_vix` / `eod.india_vix` | Direct classifier input | `R6_INDIA_VIX_LEVEL` $\rightarrow$ `INDIA_VIX` | Morning vs EOD `india_vix` also computes `india_vix_change_from_eod_pct` surge check in `R6`. |
| `morning.atm_iv_pct` / `eod.atm_iv_pct` | Direct classifier input | `R7_ATM_IV_PCT` $\rightarrow$ `ATM_IV` | Morning vs EOD `atm_iv_pct` computes `iv_change_from_eod_pts` in `R7`. |
| `index_open`, `morning_high`, `morning_low`, `morning_price` | Validation + context | None | Checked for OHLC sanity; `morning_price` also helps derive `atm_strike` & `atm_straddle_pct_of_spot`. |
| `india_vix_prev_close` | **Context-only** | **None (`R6` ignores it)** | Computes EOD `india_vix_change` / `_pct` only; `R6` surge compares Morning VIX against prior EOD `india_vix`. |
| `atm_ce_premium`, `atm_pe_premium` | **Context-only** | **None** | Computes `atm_straddle_premium` and `atm_straddle_pct_of_spot` for research notes only; does NOT affect `R7` or any family. |
| `index_volume`, `futures_or_option_volume` | **Context-only** | **None** | Populates `initial_volume` / `volume_source` (`>= 0` checked); NO classifier rule evaluates volume. |
| `expiry_date`, `dte`, `atm_strike` | **Validation & Context-only** | **None** | Validated for date/DTE consistency (`atm_strike` and `dte` auto-derived when omitted); NO rule evaluates strike, expiry, or DTE. |
| `atm_ce_symbol`, `atm_pe_symbol`, `futures_context` | **Context / Unused by classifier** | **None** | Preserved in snapshots/metadata for research traceability only. |

---

## 5. Two-Family Minimum Evidence Behavior (`min_distinct_families = 2`)

- **Permitted by default?** **Yes** (`ThresholdCalibrationConfig.min_distinct_families = 2`, `min_required_metrics = 2`).
- **What mandatory OHLC-only input evaluates:** `EOD_PRICE_VOLATILITY` (`R1` only) + `OPENING_GAP` (`R3`), leaving `5/7` rules (`R2`, `R4`, `R5`, `R6`, `R7`) and `3/5` distinct families (`MORNING_INTRADAY_VOL`, `INDIA_VIX`, `ATM_IV`) unavailable.
- **Safeguard implemented:** Two-family classifications are explicitly tagged **`evidence_status="LIMITED_EVIDENCE"`**, **`confidence` is capped at `"LOW"`**, and both `confidence_explanation` and `summary_reasons` explicitly warn that a 2-family result is **not equivalent** to a populated 5-family observation.

---

## 6. Exact Workflow Commands

```bash
cd /home/zahsay/trading-projects/option-trailing-algo-p1

# 1. Generate blank CSV/JSON manual templates
../option-trailing-algo/venv/bin/python -m shadow_observer.manual_input \
  --init-templates --out-dir /tmp/shadow_manual_work --instrument NIFTY \
  --eod-date 2026-12-07 --morning-date 2026-12-08

# 2. Convert trader-filled CSVs (+ optional bars CSVs) into StaticFixtureProvider JSONs
../option-trailing-algo/venv/bin/python -m shadow_observer.manual_input \
  --convert --fixture-dir /tmp/shadow_manual_fixtures \
  --eod-csv /tmp/eod_input.csv --morning-csv /tmp/morn_input.csv \
  --eod-bars-csv /tmp/eod_bars.csv --morning-bars-csv /tmp/morn_bars.csv

# 3. Validate inputs cleanly (no snapshot writes; uses live wall-clock IST)
../option-trailing-algo/venv/bin/python -m shadow_observer.controller \
  --fixture-dir /tmp/shadow_manual_fixtures \
  --eod-date 2026-12-07 --morning-date 2026-12-08 \
  --instrument NIFTY --validate-only --data-root /tmp/shadow_p1_val

# 4. Run full offline classification & readable trader report (wall-clock IST; fails closed if >300s stale)
../option-trailing-algo/venv/bin/python -m shadow_observer.controller \
  --fixture-dir /tmp/shadow_manual_fixtures \
  --eod-date 2026-12-07 --morning-date 2026-12-08 \
  --instrument NIFTY --format both --data-root /tmp/shadow_p1_run
```
