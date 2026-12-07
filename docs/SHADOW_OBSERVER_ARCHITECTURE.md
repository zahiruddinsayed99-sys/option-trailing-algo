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
| Duplicate snapshot / repeated run | Detected via `(instrument, trading_date)` + `content_hash()` in `observer_state.json` under `_locked_transaction()` (`fcntl.flock` on POSIX; PID/owner-verified `O_EXCL` lockfile with `.reclaim` dead-PID recovery on Windows); skipped idempotently | **Zero** |
| Symlink / path traversal / interrupted crash | Symlinks rejected (`islink` + `realpath`), tokens validated (`[A-Za-z0-9_-]+`), `commonpath` containment enforced; corrupt `observer_state.json` quarantined and bidirectionally rebuilt against snapshots + JSONL via `reconcile_from_disk()`, orphan `.tmp` cleaned | **Zero** |
| Attempt to configure `data_root` under `logs/`, `engines/`, or `backups/` | Blocked immediately by `ShadowStorage._assert_safe_root()` (`ValueError`) | **Zero** |
| Attempt to instantiate controller with `allow_live_api=True` | Blocked immediately by `ShadowObserverController.__init__()` (`RuntimeError`) | **Zero** |

---

## 4. Storage & Logging Layout

All P1 outputs reside strictly under `shadow_data/p1/` (or test temp dir):
- `shadow_data/p1/snapshots/eod_<INSTRUMENT>_<YYYY-MM-DD>.json`
- `shadow_data/p1/snapshots/morning_<INSTRUMENT>_<YYYY-MM-DD>.json`
- `shadow_data/p1/state/observer_state.json`
- `shadow_data/p1/reports/p1_session_<YYYY-MM-DD>.json` and `.md`
- `shadow_data/p1/reports/p1_experiment_summary.json` and `.md`
- `shadow_data/p1/reports/p1_classifications.jsonl`
- `shadow_data/p1/logs/shadow_observer_p1.log` (`logging.Logger("shadow_observer.p1")` with `propagate=False`)
