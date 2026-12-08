# SwingPilot — P1 Shadow Observer Post-Market Offline Test Report (`2026-12-08`)

- **Date / Time (IST):** `2026-12-08 15:36–15:41 IST` (post-market, after `algo_sess0` and `openalgo` `tmux` cleanup)
- **Worktree:** `/home/zahsay/trading-projects/option-trailing-algo-p1`
- **Branch / Commit:** `feature/shadow-observer-p1` @ `1b70436`
- **Interpreter:** `/home/zahsay/trading-projects/option-trailing-algo/venv/bin/python`
- **Live API Calls / Broker Polling:** `0` (`allow_live_api=False`)
- **Active Trading Baseline:** `/home/zahsay/trading-projects/option-trailing-algo` (`dev` @ `f236d35`) — untouched

---

## 1. Automated Test Suite Results

| Suite | Command | Result | Duration |
|---|---|---|---|
| P1 Offline Suite | `../option-trailing-algo/venv/bin/python -m unittest tests.test_shadow_observer_p1 -v` | **`27 / 27` OK** | `4.070s` |
| Full Worktree Regression | `../option-trailing-algo/venv/bin/python -m unittest discover -s tests -q` | **`123 / 123` OK** | `9.080s` |
| Offline CLI Help | `../option-trailing-algo/venv/bin/python -m shadow_observer.controller --help` | **`exit 0`** *(benign `<frozen runpy>` `RuntimeWarning` only)* | — |

---

## 2. Controlled Offline Scenario Verification

### A. Live-API Guardrail Verification
- **Check:** Instantiated `ShadowObserverController` with `ShadowObserverConfig(data_root="/tmp/shadow_p1_replay_out", allow_live_api=True)`.
- **Observed Outcome:** **PASS** — raised `RuntimeError` (`Live API polling is blocked in P1 Shadow Observer without an approved API-impact sign-off.`).

### B. Test A — Synthetic Fixture Replay (`StaticFixtureProvider`, Injected `09:29:00+05:30` IST Window)
- **Fixtures & Scope:** Synthetic static JSON fixtures (`eod/<INSTRUMENT>_2026-12-07.json` and `morning/<INSTRUMENT>_2026-12-08.json`) replayed into isolated `--data-root /tmp/shadow_p1_replay_out` (*synthetic fixture results; not live market observations*).
- **Observed Classification Results:**
  - **`NIFTY`:** `status=SAVED`, `validation=VALID`, `regime=HIGH VOLATILITY`, `confidence=HIGH`, `5` distinct evidence families (`EOD_PRICE_VOLATILITY=HIGH`, `OPENING_GAP=HIGH`, `MORNING_INTRADAY_VOL=HIGH`, `INDIA_VIX=HIGH`, `ATM_IV=NORMAL`), `7` rules evaluated.
  - **`SENSEX`:** `status=SAVED`, `validation=VALID`, `regime=NORMAL VOLATILITY`, `confidence=HIGH`, `5` distinct evidence families (`EOD_PRICE_VOLATILITY=LOW`, `OPENING_GAP=NORMAL`, `MORNING_INTRADAY_VOL=LOW`, `INDIA_VIX=NORMAL`, `ATM_IV=NORMAL`), `7` rules evaluated.
- **Generated Isolated Artifacts:** `p1_classifications.jsonl`, `p1_experiment_summary.json`, `p1_experiment_summary.md`, `p1_session_2026-12-08.json`, `p1_session_2026-12-08.md`.

### C. Test B — Wall-Clock CLI Stale-Data Protection (`15:40:41+05:30` IST)
- **Command:**
  ```bash
  ../option-trailing-algo/venv/bin/python -m shadow_observer.controller \
    --fixture-dir /tmp/shadow_p1_fixtures \
    --eod-date 2026-12-07 \
    --morning-date 2026-12-08 \
    --data-root /tmp/shadow_p1_cli_out
  ```
- **Observed Outcome:** **PASS (`exit 0`)**
  - Both `NIFTY` and `SENSEX` failed closed at the freshness gate: `status="STALE_DATA"` (`Morning snapshot is stale (22361.8s > max 300.0s)`), `regime="INSUFFICIENT DATA"`, `confidence="NONE"`, `completed_eligible_sessions=0`.
  - No classification leakage and zero modifications to production logs/state.

---

## 3. Post-Test Isolation, Cleanup & Integrity Verification

- Temporary `/tmp/shadow_p1_fixtures`, `/tmp/shadow_p1_replay_out`, and `/tmp/shadow_p1_cli_out` directories removed after verification.
- Worktree test side-effect (`logs/liquidity_vwap_state.json` inside `option-trailing-algo-p1`) restored cleanly (`git status -s` clean for tracked runtime files).
- Main trading repository (`/home/zahsay/trading-projects/option-trailing-algo`, `dev` @ `f236d35`) checksums verified unchanged:
  - **Round 6B Baseline (`backups/baseline_2026-12-07_round6b/SHA256SUMS.txt`):** **`3/3` `OK`**
  - **Dec 7 EOD Archive (`logs/eod_archive/2026-12-07/SHA256SUMS`):** **`30/30` `OK`**
  - **Dec 8 EOD Archive (`logs/eod_archive/2026-12-08/SHA256SUMS`):** **`30/30` `OK`**
- Confirmed zero active `tmux` sessions (`no tmux`).
