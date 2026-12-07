# SwingPilot — P1 Shadow Observer Test & Isolation Verification Report

- **Date:** `2026-12-07`
- **Branch:** `feature/shadow-observer-p1` (based on `badca1cd20084f8b7ed68b7061d1169017dd7892`)
- **Worktree:** `/home/zahsay/trading-projects/option-trailing-algo-p1`
- **Live API Calls Made:** `0`

---

## 1. P1 Offline Test Suite Results (`tests/test_shadow_observer_p1.py`)

Executed across **both** environments after all Run 6 targeted storage recovery corrections:
- **WSL Python 3.12.3 (`venv/bin/python -m unittest tests/test_shadow_observer_p1.py -v`):** **`27 / 27` PASSED** (`OK`)
- **Windows Python 3.12 (`python.exe .../tests/test_shadow_observer_p1.py -v`):** **`27 / 27` PASSED** in `229.688s` (`OK`)

### Covered Offline Scenarios (`27` Tests)

| Test Case | Scenario Covered | Outcome |
|---|---|---|
| `test_01` – `test_14` | Core EOD/morning snapshots, regimes, missing VIX/IV, staleness, invalid OHLCV, calendar/holidays, idempotency, partial failure, fixture replay, AST isolation guards | **PASS** |
| `test_15_stale_eod_timestamp_despite_acceptable_calendar_gap` | Stale EOD timestamp rejected via `reference_now_ist` despite acceptable calendar gap (`STALE_DATA`) + out-of-EOD-window rejected (`OUTSIDE_EOD_WINDOW`) | **PASS** |
| `test_16_invalid_ohlcv_bars_rejected_even_with_valid_snapshot_ohlc` | Invalid EOD/morning bar OHLCV fails closed (`INVALID_BAR_OHLCV`) even when snapshot OHLC/VIX/IV are valid | **PASS** |
| `test_17_duplicate_and_out_of_order_intraday_bars_rejected` | Duplicate bar timestamps (`DUPLICATE_BAR_TIMESTAMP`) and out-of-order bars (`OUT_OF_ORDER_BARS`) fail closed | **PASS** |
| `test_18_out_of_window_bars_and_rv_vs_snapshot_window_distinction` | Verifies `09:15–09:30` RV window vs `09:20–09:30` snapshot window; rejects pre-open (`09:12`) and lookahead (`09:33`) bars (`OUTSIDE_BAR_WINDOW`) | **PASS** |
| `test_19_bars_from_wrong_trading_date_rejected` | EOD or morning bars from a mismatched trading date fail closed (`BAR_DATE_MISMATCH`) | **PASS** |
| `test_20_correlated_metric_family_voting_and_confidence` | Verifies `R4+R5` and `R1+R2` consolidate into distinct evidence families (`distinct_families_count`), non-independence disclaimer, and `LOW` confidence on opposing `HIGH`/`LOW` conflicts | **PASS** |
| `test_21_storage_path_traversal_and_symlink_protection` | Rejects `../` path traversal tokens and symlinked root/subdirectories | **PASS** |
| `test_22_interrupted_persistence_and_recovery_consistency` | Quarantines corrupt `observer_state.json`, cleans orphan `.tmp` files, rebuilds index via `reconcile_from_disk()`, preserves idempotency | **PASS** |
| `test_23_default_cli_and_omitted_reference_timestamp_enforces_freshness` | Verifies normal CLI `main()` & omitted `reference_now_ist` generate current IST timestamp once and reject stale EOD & stale morning snapshots | **PASS** |
| `test_24_excl_lockfile_concurrency_active_over_10s_and_dead_pid_recovery` | Verifies `O_EXCL` lockfile never breaks a live PID lock held `>10s` (`25s`), safely reclaims dead-PID lock, and serializes 2 concurrent writer processes with 0 overlaps | **PASS** |
| `test_25_controlled_crash_recovery_snapshot_state_jsonl_and_concurrent` | Verifies crash during snapshot `os.replace`, crash between state update and JSONL append, restart `reconcile_from_disk()`, and idempotency | **PASS** |
| `test_26_complete_bidirectional_jsonl_state_reconciliation` | Verifies bidirectional JSONL↔State recovery, same-key conflict detection (`state_jsonl_mismatch` & `jsonl_internal_duplicate_conflict`), `reconciliation_conflicts.jsonl` archival, corrupt JSONL quarantine, atomic rebuild, and restart idempotency | **PASS** |
| `test_27_windows_lock_release_retry_failure_and_subsequent_recovery` | Verifies Windows sharing-violation retry success, `ShadowLockReleaseError` + diagnostics on failed/silent unlink, `RELEASE_FAILED` vs active disambiguation, and subsequent live-PID writer recovery | **PASS** |

---

## 2. Full Existing Regression Suite (WSL Python 3.12.3 `venv`)

- **Command:** `/home/zahsay/trading-projects/option-trailing-algo/venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v` (in `/home/zahsay/trading-projects/option-trailing-algo-p1`)
- **Result:** **`123 / 123` tests PASSED** in `13.572s` (`OK`) — comprising all `96` existing baseline tests plus all `27` P1 Shadow Observer tests, with `0` skips and `0` modifications to existing tests or dependencies.
- **Note on Windows Python 3.12:** Existing engine tests were not run on Windows Python 3.12 because project dependencies (`tzdata`, `openalgo`, etc.) reside in the WSL Linux `venv`. All `27` stdlib-only P1 tests (including native `os.name == 'nt'` file-handle sharing contention, `RELEASE_FAILED` surfacing/recovery, and 2-process concurrency) ran and passed on Windows Python 3.12 as well as WSL `venv`.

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
