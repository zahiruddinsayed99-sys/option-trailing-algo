# SwingPilot – AI Handoff Update
## Connectivity, Outage Recovery & Round 6B Validation Status

**Update date:** 6 December 2026 (`15:49 IST`)  
**Branch:** `feat/phase2-engine-alignment`  
**Project:** SwingPilot – `option-trailing-algo`  
**Purpose:** Canonical knowledge-base & NotebookLM status handoff covering all completed software/connectivity remediations, current validation status, outstanding risks, and Round 6B next steps.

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

## 3. Round 6B – Latest Status (6 December 2026)

Round 6B was scoped to perform authenticated OpenAlgo/Fyers Analyze-Mode validation across all three engines on a market weekday.

On **Sunday, 6 December 2026 (~15:42 IST)**, precondition verification showed:

| Check | Observed Result |
|---|---|
| Market availability | Blocked – Sunday (weekend; NSE/BSE/NFO/BFO closed) |
| Fyers authentication | Blocked – stored daily OAuth token expired; interactive user login required |
| OpenAlgo gateway | Stopped (`no server running on /tmp/tmux-1001/default`, `HTTP=000`) |
| `config.py` safety defaults | `EQUITY_PAPER_MODE = True`, `LIQUIDITY_VWAP_PAPER_MODE = True` (Options Momentum uses `is_analyze_or_paper_mode(strategy="V3_Momentum_Engine")` / OpenAlgo `analyze_mode`) |
| Options Momentum validation | **NOT RUN** |
| Equity Intraday validation | **NOT RUN** |
| LIQ_VWAP validation | **NOT RUN** |

Preconditions were not met, so execution cleanly stopped without declaring mocked tests as live validation.

**Round 6B verdict: PENDING – Preconditions not met (Not a software regression).**

---

## 4. Next Action – Round 6B Authenticated Validation (Next Market Weekday)

During live Indian market hours (`09:15–15:30 IST`):

1. Start OpenAlgo in an interactive `tmux` PTY:
   ```bash
   tmux new-session -d -s openalgo -c ~/trading-projects/openalgo "source venv/bin/activate && python3 app.py; exec bash"
   ```
2. Complete the daily Fyers OAuth login through the OpenAlgo web UI (`http://127.0.0.1:5000`).
3. Verify OpenAlgo reports an authenticated Fyers session and **Analyze Mode** is active (`analyze_mode: true`).
4. Confirm effective Paper/Analyze routing for all three engines before starting.
5. Verify live quotes, `positionbook`, and `orderbook`.
6. Start all three engines and verify live tick ingestion, CPU/memory stability, logs, and REST rate-limit behavior.
7. Execute controlled WebSocket disconnect/reconnect validation: bounded backoff, single subscription replay, `FEED_DEAD` -> `FEED_LIVE` (`FEED_RESUMED`) recovery, and broker reconciliation + historical candle backfill before entries unlock.
8. Validate Analyze-mode entry/exit submissions, pending cancellation/partial-fill/ambiguous-response handling, and confirm zero duplicate BUY/SELL orders with matching final broker/engine state.
9. Only after phases 1–4 pass, run a controlled home-network interruption test in Paper/Analyze mode verifying process survival, entry blocking, position tracking, and post-outage reconciliation.

### Mandatory Evidence for Round 6B Sign-Off

- Timestamped logs for all three engines.
- OpenAlgo connection and Fyers authentication status.
- Live quote timestamps and WebSocket tick evidence.
- Before/after broker `positionbook` and `orderbook`.
- Reconnection, backoff, and subscription replay traces.
- Feed-health state transition logs and post-outage reconciliation evidence.
- Explicit separate **PASS / FAIL** verdict for Options Momentum, Equity Intraday, and LIQ_VWAP (plus Stage FT-2 tracking: `>= 10` sessions **AND** `>= 10` completed paper trades).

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
| Authenticated Analyze-mode validation (Round 6B) | **PENDING** (Weekend / expired Fyers token) |
| Three-engine live outage recovery validation | **PENDING** (Round 6B) |
| Master Phase 2 Stage FT-2 gate (`>= 10` sessions & `>= 10` trades) | **PENDING** |
| Broker-side protective SL integration | **PENDING** (Unwired helper only) |
| Master Phase 3 (`stock_liq_vwap`) | **PENDING** (Blocked on Phase 2 gate) |
| Live trading approval | **NOT APPROVED** (Paper/Analyze only) |

### Key Guardrails Against Premature Sign-Off

- Unit-test PASS (`87/87`) does **not** prove authenticated broker connectivity.
- Localhost gateway boot (`HTTP=200`) does **not** prove Fyers authentication or live WebSocket ticks.
- Broker WS connection alone does **not** prove all three engines recover independently.
- Analyze/Paper validation does **not** authorize live real-money trading without separate approval.

---

## 7. Instructions for NotebookLM / AI Assistants

Use this document as the latest authoritative project status snapshot (`2026-12-06`):

1. Preserve the exact boundary between implemented fixes, mocked/unit tests (`87/87`), localhost unauthenticated PTY gateway checks, and pending authenticated market-hours validation.
2. Never report Round 6B or live outage-recovery validation as passed yet.
3. Never report broker-side protective SL (`place_stoploss_order()`) as integrated.
4. Never recommend enabling live real-money trading (`LIVE` mode).
5. Do not alter existing strategy rules, risk caps, or position-sizing parameters unless explicitly authorized.
6. Keep pending work (`Round 6B`, `Stage FT-2`, `Protective SL`, `Master Phase 3`) clearly separated from completed software milestones (`Rounds 5 & 6A`).
7. When explaining progress to the project owner, use clear, beginner-friendly Hinglish while keeping technical status exact.
