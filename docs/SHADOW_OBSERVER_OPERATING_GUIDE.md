# SwingPilot — P1 Shadow Observer Operating Guide (Offline Mode)

> [!CAUTION]
> **Live Market Collection Disabled:** P1 Shadow Observer is authorized for **offline development and fixture/historical replay only**. Do **NOT** run live polling during market hours or disturb December 8 pre-market readiness checks and the `5–6` session forward-validation baseline.

---

## 1. Prerequisites & Isolation Rules

- Work inside the isolated feature worktree (`/home/zahsay/trading-projects/option-trailing-algo-p1`, branch `feature/shadow-observer-p1`).
- Never merge `feature/shadow-observer-p1` into `dev` or modify the original `dev` working directory during validation.
- All P1 outputs write exclusively under `shadow_data/p1/` (or `--data-root` override). Never point `--data-root` at `logs/`, `engines/`, or `backups/`.

---

## 2. Running the Offline Test Suite

### Full Regression + P1 Suite (WSL `venv`)
```bash
cd /home/zahsay/trading-projects/option-trailing-algo-p1
/home/zahsay/trading-projects/option-trailing-algo/venv/bin/python -m unittest discover -s tests -v
```

### P1 Offline Tests Only (Pure Stdlib Python 3.12)
```bash
python3 tests/test_shadow_observer_p1.py -v
```

---

## 3. Running Offline Fixture Replay

Prepare a fixture directory containing:
- `<fixture_dir>/eod/NIFTY_<YYYY-MM-DD>.json` and `SENSEX_<YYYY-MM-DD>.json`
- `<fixture_dir>/morning/NIFTY_<YYYY-MM-DD>.json` and `SENSEX_<YYYY-MM-DD>.json`

Run:
```bash
python3 -m shadow_observer.controller \
  --fixture-dir /path/to/fixtures \
  --eod-date 2026-12-07 \
  --morning-date 2026-12-08 \
  --data-root /tmp/shadow_p1_run
```

Outputs created under `--data-root`:
- `snapshots/eod_<INSTRUMENT>_<DATE>.json`
- `snapshots/morning_<INSTRUMENT>_<DATE>.json`
- `state/observer_state.json`
- `reports/p1_session_<DATE>.json` and `.md`
- `reports/p1_experiment_summary.json` and `.md`
- `reports/p1_classifications.jsonl`
- `logs/shadow_observer_p1.log`

---

## 4. Future Live-Screening Governance (Pending Separate Approval)

Before any live 10-session screening is authorized:
1. Complete the existing `5–6` full forward-validation sessions on the `dev` baseline (`0 / 5–6` completed as of `2026-12-07`).
2. Obtain explicit Project Owner sign-off on `docs/SHADOW_OBSERVER_API_IMPACT_ASSESSMENT.md` and the safe data-sharing mechanism (post-market EOD reuse vs. passive morning cache read).
3. Calibrate `ThresholdCalibrationConfig` only after collecting 10 eligible sessions; review `GO/NO-GO` before considering P2.
