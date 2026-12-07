# SwingPilot — P1 Shadow Observer Architecture

- **Package Root:** `shadow_observer/`
- **Test Suite:** `tests/test_shadow_observer_p1.py`
- **Storage Root:** `shadow_data/p1/` (completely separate from `logs/`)

---

## 1. Architectural Principles

1. **Strict Process & Code Isolation:** `shadow_observer` is a standalone Python 3.12 standard-library-only package. Neither `engines/*`, `broker_adapter.py`, `config.py`, nor `morning_launch.py` imports or calls `shadow_observer`, and `shadow_observer` imports none of them.
2. **No Proxy Trading Engine:** Contains zero order routing, position tracking, SL/trailing logic, or broker state mutation.
3. **Pure Standard Library Dependencies:** Uses only Python 3.12 stdlib (`dataclasses`, `datetime`, `json`, `math`, `hashlib`, `logging`, `os`, `argparse`, `abc`), avoiding external package installation or timezone-data fragility across WSL and Windows.
4. **Per-Instrument Fault Isolation:** `NIFTY` and `SENSEX` are collected, validated, classified, and stored inside independent `try/except` boundaries so a failure on one instrument is logged as `PARTIAL_FAILURE` / `INSUFFICIENT DATA` without interrupting the other.

---

## 2. Logical Components & Module Map

```text
shadow_observer/
  __init__.py      # Public package exports
  config.py        # ShadowObserverConfig, ThresholdCalibrationConfig, IST tz, holidays
  models.py        # EODSnapshot, MorningSnapshot, ValidationResult, ClassificationResult
  metrics.py       # Log-return annualized RV, range %, gap %, finite-number guards
  providers.py     # SnapshotDataProvider ABC, StaticFixtureProvider, MockDataProvider
  collectors.py    # EODSnapshotCollector, MorningSnapshotCollector
  validator.py     # Trading calendar, OHLCV sanity, IST window & staleness validation
  classifier.py    # VolatilityClassifier (7 transparent rules + rule_trace output)
  storage.py       # ShadowStorage (atomic writes, path-guard, dedup) + isolated logger
  reporting.py     # ShadowReportGenerator (per-session + 10-session summary JSON/MD)
  controller.py    # ShadowObserverController + offline CLI entrypoint
```

### Data Flow
1. `SnapshotDataProvider` (`StaticFixtureProvider` or `MockDataProvider`) supplies `RawEODInput` / `RawMorningInput`.
2. `EODSnapshotCollector` / `MorningSnapshotCollector` normalize raw inputs into typed snapshots, compute range, gap, realized volatility, VIX/IV deltas, and record `missing_optional_fields`.
3. `validator.validate_eod_snapshot` / `validate_session_pair` verify trading-day eligibility, OHLCV invariants, timestamp presence, `09:20–09:30 IST` window compliance, and staleness bounds.
4. `VolatilityClassifier.classify` evaluates `R1`–`R7` deterministically and outputs `ClassificationResult` with full `rule_trace`.
5. `ShadowStorage` persists snapshots, deduplicated state (`observer_state.json`), JSONL history, and logs strictly under `shadow_data/p1/`.
6. `ShadowReportGenerator` writes `p1_session_<YYYY-MM-DD>.json/.md` and `p1_experiment_summary.json/.md`.

---

## 3. Failure Paths & Safety Boundaries

| Failure Scenario | Handling | Impact on Existing Engines |
|---|---|---|
| Provider exception on `SENSEX` or `NIFTY` | Caught per-instrument; logged to `shadow_observer_p1.log`; recorded in `partial_failures` + `INSUFFICIENT DATA` | **Zero** |
| Missing `india_vix`, `atm_iv`, or spot `volume=0` | Recorded in `missing_optional_fields`; remaining metrics classify if `>= min_required_metrics` | **Zero** |
| Stale data / missing timestamp / invalid OHLCV or bars | Fail-closed rejection by `validator.py` (including EOD freshness, EOD/morning windows, and duplicate/out-of-order/wrong-date bars); classified as `INSUFFICIENT DATA`; invalid morning snapshot not saved | **Zero** |
| Duplicate snapshot / repeated run | Detected via `(instrument, trading_date)` + `content_hash()` in `observer_state.json` under `_locked_transaction()` (`fcntl.flock` on POSIX; PID/owner-verified `O_EXCL` lockfile with `.reclaim` dead-PID & `RELEASE_FAILED` recovery on Windows); skipped idempotently | **Zero** |
| Windows lock release failure | Release verifies `lock_path` removal after `_remove_with_sharing_retry()`; any failure preserves `lock_release_diagnostic.json` + `.observer_state.lock.release_failed` (`status=RELEASE_FAILED`), logs `CRITICAL`, and raises `ShadowLockReleaseError`. Subsequent writers distinguish `RELEASE_FAILED` from active live-PID locks | **Zero** |
| Symlink / path traversal / interrupted crash | Symlinks rejected (`islink` + `realpath`), tokens validated (`[A-Za-z0-9_-]+`), `commonpath` containment enforced; corrupt `observer_state.json` quarantined and reconciled bidirectionally via `reconcile_from_disk()` without silently discarding valid records | **Zero** |
| Attempt to configure `data_root` under `logs/`, `engines/`, or `backups/` | Blocked immediately by `ShadowStorage._assert_safe_root()` (`ValueError`) | **Zero** |
| Attempt to instantiate controller with `allow_live_api=True` | Blocked immediately by `ShadowObserverController.__init__()` (`RuntimeError`) | **Zero** |

---

## 4. Storage Recovery & Lock Release Policy (`shadow_observer/storage.py`)

### 4.1 Deterministic JSONL $\leftrightarrow$ State Reconciliation (`reconcile_from_disk`)
Records are compared deterministically by normalized `(INSTRUMENT:YYYY-MM-DD)` key and canonical SHA-256 content hash:

| Discrepancy Situation | Authoritative Source | Recovery & Preservation Action |
|---|---|---|
| State key present, missing from JSONL (`state_only`) | `observer_state.json` (committed first inside `_locked_transaction`) | Rebuild JSONL atomically including record (`recovered_to_jsonl`). |
| JSONL key present, missing from State (`jsonl_only`) | `p1_classifications.jsonl` valid record | Recover record into `observer_state.json` + `eligible_sessions` (`recovered_to_state`) atomically. |
| Same-key content conflict (`state_jsonl_mismatch`) | `observer_state.json` | Keep State record in State and rebuilt JSONL; preserve displaced valid JSONL record in `state/reconciliation_conflicts.jsonl` (`conflicting_records`). |
| Internal JSONL duplicate differing content (`jsonl_internal_duplicate_conflict`) | State if present, else latest valid JSONL line | Collapse JSONL to canonical line on atomic rebuild; preserve prior displaced valid JSONL record in `state/reconciliation_conflicts.jsonl`. |
| Identical duplicate JSONL lines | Canonical single record | Deduplicate atomically on rebuild (`deduplicated_jsonl_keys`). |
| Corrupt/truncated JSONL syntax (`discarded_corrupt_jsonl`) | Valid records only | Strip invalid syntax during atomic JSONL rebuild; preserve raw corrupt lines in `state/p1_classifications.corrupt.<TS>.jsonl`. |

Repeated `reconcile_from_disk()` calls are strictly idempotent (clean no-op when State and JSONL match, and `reconciliation_conflicts.jsonl` deduplicates by conflict signature).

### 4.2 Windows `O_EXCL` Lock Release Verification & Recovery
- **Active Live-PID Locks Never Broken:** Locks with `status="ACTIVE"` (or legacy locks without `status`) owned by a live local PID (`_is_process_alive(pid) is True`) are **never** deleted regardless of elapsed age.
- **Release Verification & Loud Surfacing:** On exiting `_excl_lock_transaction()`, `ShadowStorage` removes `self.lock_path` via `_remove_with_sharing_retry()` and verifies the lockfile is no longer present for `my_token`. If removal returns `False` or the lockfile remains present, it best-effort marks `status="RELEASE_FAILED"`, atomically writes `.observer_state.lock.release_failed` and `state/lock_release_diagnostic.json`, logs `CRITICAL`, and raises `ShadowLockReleaseError`.
- **Completed-vs-Active Disambiguation & Recovery:** Subsequent writers check `status` and `.observer_state.lock.release_failed`. A `RELEASE_FAILED` lock is never misreported as an `"active shadow storage lock"`: if the transient hold has cleared, the next writer reclaims it under the `.observer_state.lock.reclaim` exclusive guard and updates `lock_release_diagnostic.json` to `recovery_status="RECOVERED"`; if still unremovable, it raises `ShadowLockReleaseError`.

---

## 5. Storage & Logging Layout

All P1 outputs reside strictly under `shadow_data/p1/` (or test temp dir):
- `shadow_data/p1/snapshots/eod_<INSTRUMENT>_<YYYY-MM-DD>.json`
- `shadow_data/p1/snapshots/morning_<INSTRUMENT>_<YYYY-MM-DD>.json`
- `shadow_data/p1/state/observer_state.json`
- `shadow_data/p1/state/reconciliation_conflicts.jsonl` (archived displaced valid conflicting records)
- `shadow_data/p1/state/lock_release_diagnostic.json` (lock release failure & recovery diagnostics)
- `shadow_data/p1/reports/p1_session_<YYYY-MM-DD>.json` and `.md`
- `shadow_data/p1/reports/p1_experiment_summary.json` and `.md`
- `shadow_data/p1/reports/p1_classifications.jsonl`
- `shadow_data/p1/logs/shadow_observer_p1.log` (`logging.Logger("shadow_observer.p1")` with `propagate=False`)
