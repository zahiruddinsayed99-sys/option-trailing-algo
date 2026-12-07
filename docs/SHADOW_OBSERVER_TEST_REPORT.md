# SwingPilot — P1 Shadow Observer Test & Isolation Verification Report

- **Date:** `2026-12-07`
- **Branch:** `feature/shadow-observer-p1` (`badca1cd20084f8b7ed68b7061d1169017dd7892`)
- **Worktree:** `/home/zahsay/trading-projects/option-trailing-algo-p1`
- **Live API Calls Made:** `0`

---

## 1. P1 Offline Test Suite Results (`tests/test_shadow_observer_p1.py`)

Executed across **both** environments after final code edits:
- **WSL Python 3.12.3 (`venv/bin/python -m unittest tests/test_shadow_observer_p1.py -v`):** **`14 / 14` PASSED** in `0.098s` (`OK`)
- **Windows Python 3.12 (`python.exe .../tests/test_shadow_observer_p1.py -v`):** **`14 / 14` PASSED** in `1.297s` (`OK`)

### Covered Offline Scenarios (`14` Tests)

| Test Case | Scenario Covered | Outcome |
|---|---|---|
| `test_01_valid_complete_snapshots_and_regimes` | Valid complete EOD + Morning snapshots (`NIFTY`, `SENSEX`), `NORMAL VOLATILITY`, JSON/MD report files | **PASS** |
| `test_02_high_and_low_volatility_classifications` | `HIGH VOLATILITY` (`NIFTY`) and `LOW VOLATILITY` (`SENSEX`) rule differentiation | **PASS** |
| `test_03_missing_india_vix_still_classifies_gracefully` | Missing `india_vix` recorded in `missing_optional_metrics`, still classifies | **PASS** |
| `test_04_missing_atm_iv_still_classifies_gracefully` | Missing `atm_iv` recorded (`iv_direction="UNAVAILABLE"`), still classifies | **PASS** |
| `test_05_stale_data_and_outside_window_rejected` | Stale timestamp (`STALE_DATA`) and outside `09:20–09:30 IST` (`OUTSIDE_OBSERVATION_WINDOW`) -> `INSUFFICIENT DATA` | **PASS** |
| `test_06_missing_timestamps_rejected` | Missing/blank `source_timestamp_ist` (`MISSING_TIMESTAMP`) -> `INSUFFICIENT DATA` | **PASS** |
| `test_07_invalid_or_incomplete_ohlcv_rejected` | `high < low`, `NaN` close, and negative volume (`INVALID_OHLCV`) -> `INSUFFICIENT DATA` | **PASS** |
| `test_08_different_trading_dates_and_expiry_contexts` | `0-DTE` vs multi-day expiry context + inverted-date rejection | **PASS** |
| `test_09_market_holidays_and_weekends_excluded` | Saturday (`WEEKEND_SATURDAY`) & Christmas (`MARKET_HOLIDAY`) excluded from eligible count | **PASS** |
| `test_10_duplicate_snapshots_and_restart_idempotency` | Duplicate EOD/Morning deduplication (`DUPLICATE_IDENTICAL`, `DUPLICATE_SKIPPED`) + disk reload after restart | **PASS** |
| `test_11_partial_collection_failure_and_recovery` | `SENSEX` exception isolated as `PARTIAL_FAILURE` while `NIFTY` succeeds; next session recovers cleanly | **PASS** |
| `test_12_insufficient_data_when_below_min_metrics` | Insufficient metric count (`< min_required_metrics`) -> `INSUFFICIENT DATA` | **PASS** |
| `test_13_static_fixture_provider_replay` | End-to-end JSON fixture replay via `StaticFixtureProvider` | **PASS** |
| `test_14_isolation_and_zero_trading_dependency_guards` | Blocks `allow_live_api=True`, blocks writes to `logs/`, AST-verifies zero trading/broker imports, verifies protected engines do not import `shadow_observer` | **PASS** |

---

## 2. Full Existing Regression Suite (WSL Python 3.12.3 `venv`)

- **Command:** `/home/zahsay/trading-projects/option-trailing-algo/venv/bin/python -m unittest discover -s tests -v` (in `/home/zahsay/trading-projects/option-trailing-algo-p1`)
- **Result:** **`110 / 110` tests PASSED** in `5.414s` (`OK`) — comprising all `96` existing SwingPilot baseline tests plus the `14` new P1 Shadow Observer tests, with `0` skips and `0` modifications to existing tests or dependencies.
- **Note on Windows Python 3.12:** Existing engine tests were intentionally **not** run on Windows Python 3.12 because the project dependencies (`tzdata`, `openalgo`, etc.) live in the WSL Linux `venv` (earlier discovery on Windows Python 3.12 errored on `ZoneInfo("Asia/Kolkata")` due to missing `tzdata`). Only the stdlib-only P1 test suite ran on both Windows Python 3.12 (`14/14`) and WSL `venv` (`14/14`).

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

---

## 4. Resource Usage Benchmark (10-Session Offline Batch)

- **Elapsed time:** `467.37 ms`
- **Current traced memory:** `199.1 KB`
- **Peak traced memory:** `908.5 KB`
