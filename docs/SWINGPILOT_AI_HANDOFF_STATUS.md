# SwingPilot – AI Handoff Update
## Connectivity, Outage Recovery, Round 6B & EOD Reporting Status

**Update date:** 7 December 2026 (`15:52 IST`)  
**Branch:** `dev` (merging `feat/phase2-engine-alignment`)  
**Project:** SwingPilot – `option-trailing-algo`  
**Purpose:** Canonical knowledge-base & NotebookLM status handoff covering all completed software/connectivity remediations, Round 6B verification, the EOD evidence & AI reporting pipeline, current forward-validation baseline, and remaining gates.

---

## 1. Project Overview

SwingPilot is an automated trading system for Indian markets with three independent trading engines:

1. **Options Momentum** (`engines/options_momentum/engine.py`)
2. **Equity Intraday** (`engines/equity_intraday/engine.py`)
3. **LIQ_VWAP** (`engines/liquidity_vwap/live_runner.py` + `engines/liquidity_vwap/engine.py`)

The system uses Python, OpenAlgo, Fyers, WebSocket market feeds, broker REST APIs (`broker_adapter.py`), and `tmux`-based runtime management.

The current engineering priority is to make the system resilient to:
- Internet disconnections.
- Broker API timeouts.
- WebSocket disconnects and authentication failures.
- Missed market data during outages.
- Duplicate orders during uncertain broker responses.
- Incorrect position and order-state assumptions after recovery.

**Important:** Existing strategy logic, entry/exit rules, risk limits, position sizing, and live-mode settings remain unchanged unless separately authorized.

---

## 2. Remediation History

### Round 4 – Initial Outage and Recovery Audit

The audit identified significant reliability weaknesses:

- No bounded broker reconnection and subscription replay.
- `FEED_DEAD` state could block subsequent recovery attempts.
- Options engine lacked full duplicate-order protection on uncertain responses.
- Equity engine had risks around pending LIMIT cancellation uncertainty and startup reconciliation.
- Historical candle backfill after recovery was incomplete.
- Runner loops lacked per-iteration exception resilience.
- All three engines relied on software-managed stop-loss protection.
- No complete outage recovery runbook existed.

**Conclusion:** Not approved for live trading.

### Round 5 – Critical Outage Remediation

Implemented substantial software improvements across all three engines and `broker_adapter.py`:

- Bounded WebSocket reconnect/backoff and subscription replay.
- `FEED_DEAD` recovery probes allowing recovery back to `FEED_LIVE` (`FEED_RESUMED` event).
- Broker position and orderbook reconciliation before unlocking entries.
- Options state persistence and orphan-position adoption.
- Equity pending-order preservation on cancellation uncertainty.
- Startup API-error blocking and `RECOVERY_REQUIRED` / `EXIT_SUBMISSION_UNKNOWN` exposure tracking.
- Per-iteration exception handling across all runner loops.
- Historical candle backfill after feed recovery.
- Added `BrokerAdapter.place_stoploss_order()` helper and Hinglish disconnect recovery runbook (`docs/INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md`).

However, the protective stop-loss helper was not integrated into normal entry and trailing workflows.

**Testing:** 83 tests passed (mocked/synthetic).  
**Limitation:** OpenAlgo was unavailable during attempted validation; real authenticated broker recovery was not demonstrated.

### Round 6 – Controlled Connectivity Validation

The validation attempt identified critical environmental and SDK limitations:

- OpenAlgo gateway was not running cleanly in non-interactive background invocations.
- Fyers daily access token had expired.
- `BrokerAdapter` initialization took approximately `7.18` seconds.
- A position request exceeded `12.8` seconds and was terminated at `20` seconds.
- OpenAlgo SDK (`openalgo==2.2.1`) defaulted to a `120.0`-second HTTP REST timeout.
- Authenticated Fyers WebSocket recovery could not be tested.
- Broker-side protective SL remained unintegrated.

**Conclusion:** Round 6 failed because required live/localhost connectivity conditions and bounded REST timeouts were missing.

### Round 6A – Critical Connectivity Remediation (`PASS` — Software & Localhost Gateway Boot)

Implemented across `broker_adapter.py`, `engines/liquidity_vwap/engine.py`, `engines/liquidity_vwap/live_runner.py`, and `tests/test_round6a_connectivity.py`:

**A. Bounded REST timeout (`R6-01`)**
- Added configurable `OPENALGO_HTTP_TIMEOUT` defaulting to `8.0` seconds (`self._rest_timeout_sec`) passed to `openalgo.api(..., timeout=...)`.
- Covered all `BrokerAdapter` REST endpoints (`positionbook`, `orderbook`, quotes, `multiquotes`, history, order placement, modification via new `modify_order()`, cancellation, and `analyzerstatus`).
- Added defensive error-dict handling in `fetch_intraday_history` (`timeout_error` returns `[]`).
- Preserved conservative `submission_unknown` / `EXIT_SUBMISSION_UNKNOWN` handling so timeouts never trigger automatic duplicate `BUY` or `SELL` retries.

**B. WebSocket health synchronization & watchdog wiring (`R6-03`)**
- Added `BrokerAdapter.is_ws_healthy()` verifying both SDK `.connected` and `.authenticated` flags and clearing stale cached `ws_connected=True` on desync.
- Added single-flight `_reconnect_lock`, `_attempt_single_ws_connect()`, and connection-generation tracking (`_ws_conn_generation` / `_ws_replayed_generation`) so reconnects replay subscriptions once per connection without duplicate `subscribe_quote` calls (including inside `resubscribe_quote()`).
- Wired `FeedHealthWatchdog.poll_fresh_ltp` (`engines/liquidity_vwap/live_runner.py`) and `SharedBrokerBridge.fetch_ws_ltp` (`engines/liquidity_vwap/engine.py`) to `is_ws_healthy()`.

**C. OpenAlgo startup investigation & localhost PTY probe (`R6-02`)**
- Identified that `Flask-SocketIO==5.6.1` (`async_mode="threading"`, `FLASK_DEBUG='False'`) raises `RuntimeError: The Werkzeug web server is not designed to run in production` when launched without a TTY (`not sys.stdin.isatty()`).
- Verified interactive PTY / `tmux` startup booted OpenAlgo to `HTTP=200` within `5s`, confirmed Analyze Mode (`analyze_mode: True`), tested REST endpoints (`positionbook`, `orderbook`), confirmed clean `401`/expired-token cooldown handling, and verified clean `SIGINT` shutdown (`HTTP=000`) — without modifying OpenAlgo application code or installing packages.

**Testing results (verified after final edits):**
- **`87/87` unit tests passed** (`./venv/bin/python -m unittest discover -s tests -v`: Ran 87 tests in `5.288s`, `OK`), including 4 new Round 6A connectivity/timeout/desync tests.
- Offline `forward_test_runner.py` completed cleanly (`T01 +Rs 2,740.00`, `T02 +Rs 2,935.00`, `Total Session Realized PnL: Rs 5,675.00`).
- Localhost OpenAlgo PTY gateway boot & clean shutdown verified in Analyze Mode.

**Important limitation:**
Fyers daily OAuth token was expired during the weekend probe (`Failed to extract HSM key from access token — access token has expired or is invalid`), so authenticated live market ticks, WebSocket reconnect replay with real broker traffic, and Analyze-mode order submission could not yet be exercised.

**Round 6A verdict:** **PASS** for software remediation and localhost OpenAlgo gateway boot readiness only.

---

## 3. Round 6B Execution & Dec 7 Baseline Activation (7 December 2026)

### Round 6B Authenticated Validation & Equity Startup/Outage Fixes (`PASS` — Paper/Analyze)

On **Monday, 7 December 2026**, authenticated OpenAlgo Analyze Mode (`analyze_mode: true`) and live market-hours checks ran across the system:

- Fixed Equity V2.1 outage-recovery coalescing, 429 retry handling, and startup Opening Range (`09:15–10:15 IST`) candle hydration recovery (`engines/equity_intraday/engine.py`, tests `tests/test_equity_sweep_v2.py`, `tests/test_internet_outage_recovery.py`).
- Verified isolated OpenAlgo connectivity, clean live Equity engine restart, and Phase 5 WAN outage-recovery retest.
- Latest full unit test suite after all code edits: **`96/96` unit tests passed** (`./venv/bin/python -m unittest discover -s tests`: Ran 96 tests in `5.803s`, `OK`), including 4 new EOD collector unit tests (`tests/test_eod_collector.py`).

### EOD Data Collection & 4-Report AI Validation Framework (`PASS` — Implemented & First Production Archive Verified)

Implemented read-only daily evidence collection and standardized reporting:
- `collect_eod.sh` + `scripts/eod_collect.py` (`tests/test_eod_collector.py`): captures `tmux` scrollback (`complete` vs `PARTIAL` tracking), IST-filtered CSV/JSONL telemetry, runtime states, `forward_test_telemetry.jsonl` isolation, sequential 429-aware one-shot OpenAlgo broker snapshot (`VERIFIED_FLAT` / `VERIFIED_OPEN` / `NOT_VERIFIED`), immutable `logs/eod_archive/<YYYY-MM-DD>/` + `SHA256SUMS`, and convenience bundle `logs/today_eod_raw.txt`.
- `docs/EOD_AI_REPORT_GENERATION_PROMPT.md`: standardized 4-report audit framework (`Options Momentum`, `Equity Intraday`, `LIQ_VWAP`, `Consolidated SwingPilot System Audit`) with strict `NOT_CAPTURED` / `NOT_VERIFIED` grounding, event lifecycle separation (`DETECTED`, `QUALIFIED_OR_REJECTED`, `EXECUTED`), `MSS_LEVELS_PRUNED` structural classification, 429 monitoring, and `Opportunity Visibility / Feed Availability` metrics.
- Controlled first production run executed for `2026-12-07`: `logs/eod_archive/2026-12-07/` archived (`30/30` files `SHA256` `OK`), `broker_status = VERIFIED_FLAT`, `completeness = COMPLETE`.

### December 7 Session Classification (`SESSION 1 — PARTIAL / BASELINE ACTIVATION`)

- Active forward-testing tracking began at **`12:26:50 IST`** on `2026-12-07` after live monitoring handover and Round 6B baseline stabilization.
- Per audit review, `2026-12-07` is classified strictly as **`SESSION 1 — PARTIAL / BASELINE ACTIVATION`** and does **not** count toward the **`5–6` full forward-validation sessions** (`0 / 5–6` full sessions completed so far).
- Accepted `2026-12-07` partial-session reports, Round 6B baseline checksums (`backups/baseline_2026-12-07_round6b/SHA256SUMS.txt`, `3/3 OK`), and the `2026-12-07` archive (`30/30 OK`) remain immutable.

---

## 4. Next Action – Full Forward-Validation Sessions (`5–6` Eligible Sessions)

At the next eligible market open (`08:55–09:14 IST`, pre-market readiness checks only before explicit user launch authorization):

1. Verify OpenAlgo Analyze Mode (`analyze_mode: true`) and authenticated Fyers session at `http://127.0.0.1:5000`.
2. Re-verify immutable Round 6B baseline and `2026-12-07` archive `SHA256` checksums.
3. Confirm broker `positionbook` and `orderbook` are `VERIFIED_FLAT`, REST `429` lock (`logs/rest_rate_limit_lock.json`) is inactive, and all three engines remain in approved Paper/Analyze defaults without strategy/risk/sizing/cooldown modifications.
4. Only after explicit user review and launch authorization, start `morning_launch.py` (`algo_sess0`), monitor live feed health/429 behavior across the full market day, run `./collect_eod.sh` at `~15:20 IST`, and generate the four EOD validation reports toward the `5–6` full forward-validation session target.
5. Keep Options candidate-level rejection telemetry documented as a future telemetry-only backlog item (no strategy logic changes during forward validation).

---

## 5. Outstanding Critical Safety Issue – Protective Stop-Loss

Normal trading workflows across all three engines still rely on **software-managed stop-loss monitoring** (option/spot SL checked on polling loops and protected by emergency market/limit exits).

`BrokerAdapter.place_stoploss_order()` exists as an unintegrated helper, **not** wired into normal entry, breakeven, trailing, and exit lifecycles.

Future integration remains a separate workstream requiring independent lifecycle validation:

1. Protective SL placement immediately after confirmed entry fill.
2. Exact filled quantity matching (including partial fills).
3. Safe modification (`modify_order`) or replacement during breakeven and trailing without uncovered gaps.
4. SL cancellation and broker position reconciliation before manual/target/EOD exits.
5. Safe recovery on unknown SL order status without duplicate orders.
6. Local process crash or extended internet-outage behavior while an exchange/broker-side SL is open.

Do not mark broker-side protective SL resolved merely because `place_stoploss_order()` exists.

---

## 6. Current Project Readiness Summary

| Area | Current Assessment |
|---|---|
| Initial outage audit (Round 4) | Major gaps identified |
| Software outage remediation (Round 5) | Substantial improvements implemented (`83` mocked tests) |
| Initial localhost connectivity attempt (Round 6) | Failed – environment + 120s SDK timeout discovered |
| Critical connectivity remediation (Round 6A) | **PASS** (Software + Localhost PTY gateway boot; `87/87` unit tests) |
| Authenticated Analyze-mode validation & WAN retest (Round 6B) | **PASS** (Paper/Analyze mode; `96/96` unit tests passing) |
| Read-only EOD collector & 4-report framework (`collect_eod.sh`) | **PASS** (`2026-12-07` archive `30/30` SHA256 `OK`, `VERIFIED_FLAT`) |
| Forward-validation full sessions (`5–6` eligible sessions) | **`0 / 5–6` FULL SESSIONS** (`2026-12-07` = `SESSION 1 — PARTIAL / BASELINE ACTIVATION`, not counted) |
| Master Phase 2 Stage FT-2 gate (`>= 10` sessions & `>= 10` trades) | **PENDING** |
| Broker-side protective SL integration | **PENDING** (Unwired helper only; mandatory before live trading) |
| Master Phase 3 (`stock_liq_vwap`) | **PENDING** (Blocked on Phase 2 gate) |
| Live trading approval | **NOT APPROVED** (Paper/Analyze only) |

### Key Guardrails Against Premature Sign-Off

- Unit-test PASS (`96/96`) does **not** by itself substitute for multi-session forward validation.
- Partial baseline activation (`2026-12-07`) does **not** count toward the `5–6` full forward-validation sessions.
- Broker-side protective SL integration remains a mandatory separate workstream before any live-trading approval.
- Analyze/Paper validation does **not** authorize live real-money trading without separate explicit authorization.

---

## 7. Instructions for NotebookLM / AI Assistants

Use this document as the latest authoritative project status snapshot (`2026-12-07`):

1. Preserve the exact boundary between implemented fixes/tests (`96/96`), Round 6B Paper/Analyze verification, `2026-12-07` partial baseline activation (`0 / 5–6` full sessions counted), and remaining multi-session forward validation.
2. Never mark `2026-12-07` (`SESSION 1 — PARTIAL / BASELINE ACTIVATION`) as a full forward-validation session.
3. Never report broker-side protective SL (`place_stoploss_order()`) as integrated.
4. Never recommend enabling live real-money trading (`LIVE` mode).
5. Do not alter existing strategy rules, risk caps, cooldown settings, or position-sizing parameters unless explicitly authorized.
6. Keep pending work (`5–6` Full Forward-Validation Sessions, `Stage FT-2`, `Protective SL`, `Master Phase 3`) clearly separated from completed milestones (`Rounds 5, 6A, 6B`, `EOD Collector Framework`).
7. When explaining progress to the project owner, use clear, beginner-friendly Hinglish while keeping technical status exact.
