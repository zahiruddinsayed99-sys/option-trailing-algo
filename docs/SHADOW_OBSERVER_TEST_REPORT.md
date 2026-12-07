# SwingPilot — P1 Shadow Observer Test & Isolation Verification Report

- **Date:** `2026-12-07`
- **Branch:** `feature/shadow-observer-p1` (based on `badca1cd20084f8b7ed68b7061d1169017dd7892`)
- **Worktree:** `/home/zahsay/trading-projects/option-trailing-algo-p1`
- **Live API Calls Made:** `0`

---

## 1. P1 Offline Test Suite Results (`tests/test_shadow_observer_p1.py`)

Executed across **both** environments after all P1–P5 review fixes:
- **WSL Python 3.12.3 (`venv/bin/python -m unittest tests/test_shadow_observer_p1.py -v`):** **`22 / 22` PASSED** (`OK`)
- **Windows Python 3.12 (`python.exe .../tests/test_shadow_observer_p1.py -v`):** **`22 / 22` PASSED** (`OK`)

### Covered Offline Scenarios (`22` Tests)

| Test Case | Scenario Covered | Outcome |
|---|---|---|
| `test_01_valid_complete_snapshots_and_regimes` | Valid complete EOD + Morning snapshots (`NIFTY`, `SENSEX`), `NORMAL VOLATILITY`, JSON/MD report files | **PASS** |
| `test_02_high_and_low_volatility_classifications` | `HIGH VOLATILITY` (`NIFTY`) and `LOW VOLATILITY` (`SENSEX`) rule differentiation | **PASS** |
| `test_03_missing_india_vix_still_classifies_gracefully` | Missing `india_vix` recorded in `missing_optional_metrics`, still classifies | **PASS** |
| `test_04_missing_atm_iv_still_classifies_gracefully` | Missing `atm_iv` recorded (`iv_direction="UNAVAILABLE"`), still classifies | **PASS** |
| `test_05_stale_data_and_outside_window_rejected` | Stale morning timestamp (`STALE_DATA`) and outside `09:20–09:30 IST` (`OUTSIDE_OBSERVATION_WINDOW`) -> `INSUFFICIENT DATA` | **PASS** |
| `test_06_missing_timestamps_rejected` | Missing/blank `source_timestamp_ist` (`MISSING_TIMESTAMP`) -> `INSUFFICIENT DATA` | **PASS** |
| `test_07_invalid_or_incomplete_ohlcv_rejected` | `high < low`, `NaN` close, and negative volume (`INVALID_OHLCV`) -> `INSUFFICIENT DATA` | **PASS** |
| `test_08_different_trading_dates_and_expiry_contexts` | `0-DTE` vs multi-day expiry context + inverted-date rejection | **PASS** |
| `test_09_market_holidays_and_weekends_excluded` | Saturday (`WEEKEND_SATURDAY`) & Christmas (`MARKET_HOLIDAY`) excluded from eligible count | **PASS** |
| `test_10_duplicate_snapshots_and_restart_idempotency` | Duplicate EOD/Morning deduplication (`DUPLICATE_IDENTICAL`, `DUPLICATE_SKIPPED`) + disk reload after restart | **PASS** |
| `test_11_partial_collection_failure_and_recovery` | `SENSEX` exception isolated as `PARTIAL_FAILURE` while `NIFTY` succeeds; next session recovers cleanly | **PASS** |
| `test_12_insufficient_data_when_below_min_metrics` | Insufficient metric/family count -> `INSUFFICIENT DATA` | **PASS** |
| `test_13_static_fixture_provider_replay` | End-to-end JSON fixture replay via `StaticFixtureProvider` | **PASS** |
| `test_14_isolation_and_zero_trading_dependency_guards` | Blocks `allow_live_api=True`, blocks writes to `logs/`, AST-verifies zero trading/broker imports, verifies protected engines do not import `shadow_observer` | **PASS** |
| `test_15_stale_eod_timestamp_despite_acceptable_calendar_gap` | Stale EOD timestamp rejected via `reference_now_ist` despite acceptable calendar gap (`STALE_DATA`) + out-of-EOD-window rejected (`OUTSIDE_EOD_WINDOW`) | **PASS** |
| `test_16_invalid_ohlcv_bars_rejected_even_with_valid_snapshot_ohlc` | Invalid EOD/morning bar OHLCV fails closed (`INVALID_BAR_OHLCV`) even when snapshot OHLC/VIX/IV are valid | **PASS** |
| `test_17_duplicate_and_out_of_order_intraday_bars_rejected` | Duplicate bar timestamps (`DUPLICATE_BAR_TIMESTAMP`) and out-of-order bars (`OUT_OF_ORDER_BARS`) fail closed | **PASS** |
| `test_18_out_of_window_bars_and_rv_vs_snapshot_window_distinction` | Verifies `09:15–09:30` RV window vs `09:20–09:30` snapshot window; rejects pre-open (`09:12`) and lookahead (`09:33`) bars (`OUTSIDE_BAR_WINDOW`) | **PASS** |
| `test_19_bars_from_wrong_trading_date_rejected` | EOD or morning bars from a mismatched trading date fail closed (`BAR_DATE_MISMATCH`) | **PASS** |
| `test_20_correlated_metric_family_voting_and_confidence` | Verifies correlated `R4+R5` and `R1+R2` consolidate into 1 independent family vote and opposing `HIGH`/`LOW` conflicts downgrade confidence to `LOW` | **PASS** |
| `test_21_storage_path_traversal_and_symlink_protection` | Rejects `../` path traversal tokens and symlinked root/subdirectories | **PASS** |
| `test_22_interrupted_persistence_and_recovery_consistency` | Quarantines corrupt `observer_state.json`, cleans orphan `.tmp` files, rebuilds index from valid snapshots/JSONL via `reconcile_from_disk()`, preserves idempotency | **PASS** |

---

## 2. Full Existing Regression Suite (WSL Python 3.12.3 `venv`)

- **Command:** `/home/zahsay/trading-projects/option-trailing-algo/venv/bin/python -m unittest discover -s tests -v` (in `/home/zahsay/trading-projects/option-trailing-algo-p1`)
- **Result:** **`118 / 118` tests PASSED** in `7.155s` (`OK`) — comprising all `96` existing baseline tests plus all `22` P1 Shadow Observer tests, with `0` skips and `0` modifications to existing tests or dependencies.
- **Note on Windows Python 3.12:** Existing engine tests were not run on Windows Python 3.12 because project dependencies (`tzdata`, `openalgo`, etc.) reside in the WSL Linux `venv`. Only the stdlib-only P1 test suite ran on both Windows Python 3.12 (`22/22`) and WSL `venv` (`22/22`).

---

## 3. Protected-File Hash Verification (`SHA256`)

Verified in `/home/zahsay/trading-projects/option-trailing-algo-p1`:

- **Round 6B Baseline Checksums (`backups/baseline_2026-12-07_round6b/SHA256SUMS.txt`):**
  - `engines/equity_intraday/engine.py`: **OK** (`a656bf3287800ab528de0ff5b19ed349a5e20536fff6ed4b6d6346370f1517d1`)
  - `tests/test_equity_sweep_v2.py`: **OK** (`655e2a6af46ffe7f7f99c2f159d111ee4805678306e6f7a3b6d31021cf709e7e`)
  - `tests/test_internet_outage_recovery.py`: **OK** (`52503c4124262cda28bda0c9359bcc289dab4eff5cf867eff8258c99cd3b8115`)
- **Additional Protected Core Files (Verified Unchanged):**
  - `broker_adapter.py`: `9705f797be5d3531a088d44d8c0e2a7b6e65e1cdf6b19885c4dcee95c7c63462`
  - `config.py`: `b995d12fa762ae32a784a964a5a212286431f7deaf37bfc735bb56f93a8a0845`
  - `engines/options_momentum/engine.py`: `4b2fb21b1ed19446a7be74b976be2e9e800bd8080936b88bf20099647614494f`
  - `engines/liquidity_vwap/engine.py`: `2d1ac9a001127c54813bd93e9746ccaec20f9c7441ef8ce20da13ce10b95a6b2`
  - `engines/liquidity_vwap/live_runner.py`: `fc219fa1103391e56025a5722b7c3cd1cf1ade5ec5140cf2860f431cf5c3b3bc`
