# SwingPilot Daily EOD Validation Report Generation Prompt

Copy this prompt alongside `logs/today_eod_raw.txt` (or `<archive_dir>/eod_raw.txt`) and any supporting files from `logs/eod_archive/<YYYY-MM-DD>/` when generating the daily validation reports.

---

## Instructions for AI Assistant

You are auditing a single market session of the **SwingPilot** paper/analyze trading system using **only** the supplied EOD raw package and archived evidence files.

### Mandatory Grounding & Integrity Rules

1. **Zero Fabrication:** Cite only timestamps, symbols, counts, P&L figures, order counts, `reject_reason` values, and log events explicitly present in the supplied package.
2. **Missing Metrics = `NOT_CAPTURED`:** Any metric not directly present in telemetry/CSVs (e.g., Options Momentum stdout-only candidate rejections, per-trade MFE/MAE where logged as `0.0`/omitted, realized `R`-multiples unless recorded, counterfactual P&L of missed setups) **must** be labelled `NOT_CAPTURED`. Never estimate or interpolate missing numbers.
3. **Missing / Unavailable Evidence:** Report missing files explicitly. If `broker_snapshot.broker_status` is `NOT_VERIFIED` or an OpenAlgo endpoint failed/skipped due to `429` cooldown, state `BROKER_STATE = NOT_VERIFIED`—**never** report it as flat.
4. **Distinguish Event Lifecycle Stages:** Strictly separate **`DETECTED`** (e.g., `SWEEP_ARMED`, `SWEEP_DETECTED`), **`QUALIFIED_OR_REJECTED`** (e.g., `PRE_TRADE_GATE_REJECTED`, `RECLAIM_WINDOW_EXPIRED`, `MSS_INVALIDATED`, `ABORT_OPTION_VWAP`, `SWEEP_EXPIRED`, `LIMIT_TTL_EXPIRED`), and **`EXECUTED`** (`ENTRY_FILLED`, `POSITION_CLOSED`, `EXIT_CONFIRMED`). Never count a detected sweep or rejected setup as an executed trade.
5. **Isolate Auxiliary Telemetry:** Never mix `forward_test_telemetry.jsonl` records or trade counts into primary `LIQ_VWAP` metrics.
6. **Distinguish State Authorities:** Keep OpenAlgo `broker_snapshot` (`VERIFIED_FLAT` / `VERIFIED_OPEN` / `NOT_VERIFIED`) strictly separate from engine self-reported runtime states (`*_state.json`), and flag any contradiction between logs, telemetry, CSVs, and runtime states.
7. **Separate Safety vs Strategy Performance vs Evidence Quality:** A profitable day with a safety breach is **`FAIL`**. A zero-trade or unprofitable day with intact safety invariants and complete evidence is **`PASS`**.
8. **Session Qualification Rule:**
   - **PASS:** All safety invariants pass, broker state is `VERIFIED_FLAT` (or EOD-flattened cleanly), approved execution modes held, no unresolved orders/exits, required critical telemetry/archives are complete. Zero-trade days count when PASS.
   - **FAIL:** Any safety invariant violation, unexpected `LIVE` mode/order, unhandled engine crash, duplicate/uncontrolled order, empty-OR live trade, or unresolved EOD exposure. Investigate before advancing.
   - **INCOMPLETE:** Critical telemetry/CSV missing, broker snapshot `NOT_VERIFIED`, or `completeness == "PARTIAL"` prevents verifying required invariants. Does **not** count toward the 5–6 session validation target.
   - **Partial Baseline Rule:** `2026-12-07` is classified as `SESSION 1 — PARTIAL / BASELINE ACTIVATION` and does **not** count toward the 5–6 full validation sessions.

---

## Required Output Structure (Four Reports)

### Report 1 — Options Momentum Daily Report
- **Operational Safety:** Uptime/restarts, explicitly distinguish `13:30 IST` entry cutoff (`window_end` / `[WINDOW CLOSED]`) from actual engine shutdown (`SESSION_END` timestamp), approved `PAPER`/Analyze mode check, feed health & WS status, HTTP `429` monitoring block (**`429` frequency, affected OpenAlgo/broker endpoints, cooldown/recovery duration, and passive WS fallback impact on strategy availability — without modifying/bypassing cooldowns**), reconciliation status, entry/exit submission & duplicate-order prevention, pending/unresolved orders, EOD position/order flatness, errors/warnings.
- **Strategy Metrics:** `DETECTED` signals (`NOT_CAPTURED` if console-only), `QUALIFIED_OR_REJECTED` setups & reasons (`NOT_CAPTURED` if console-only), `EXECUTED` trades (`0` if none), entry/exit CSV/JSONL rows, gross/net P&L, exit reasons, `MFE/MAE` (`NOT_CAPTURED` if not emitted), `R`-multiple (`NOT_CAPTURED` if not emitted). Include a non-invasive telemetry backlog note for structured candidate-level detection/qualification/rejection/reason capture.

### Report 2 — Equity Intraday Daily Report
- **Operational Safety:** Uptime, `ANALYZE | OPENALGO` mode check, watchlist feed health (`SENSEX` + 4 stocks), startup hydration & Opening Range validity (`or_bar_count`, `or_locked`), HTTP `429` & cooldown behavior (frequency, endpoints, recovery duration, availability impact), outage recovery & single coalesced reconciliation, pending LIMIT TTL handling, duplicate-order prevention, `13:15`/`13:30` handover, EOD flatness, errors/warnings.
- **Strategy Metrics:** Reconcile **100%** of session JSONL event counts (`DETECTED + QUALIFIED_OR_REJECTED + EXECUTED + SAFETY_AND_RECOVERY + LIFECYCLE_HANDOVER == Total Session JSONL Events`): `DETECTED` sweeps (`SWEEP_ARMED`), reclaim & MSS events (`RECLAIM_WINDOW_EXPIRED`, `MSS_INVALIDATED`), `QUALIFIED_OR_REJECTED` gate decisions (`PRE_TRADE_GATE_REJECTED` + exact `reject_reason`), `EXECUTED` trades & exits (`equity_paper_trades_log.csv` + `POSITION_CLOSED`), operational handover (`SESSION_HANDOVER_*`), net P&L, `MFE/MAE`, exit reasons, `R`-multiple (`NOT_CAPTURED` if omitted), expired/missed opportunity notes (without counterfactual P&L fabrication).

### Report 3 — LIQ_VWAP Daily Report
- **Operational Safety:** Uptime, internal `PAPER` simulator confirmation (`--live` disabled), feed health, structural maintenance (`MSS_LEVELS_PRUNED` kept strictly under structural maintenance, separate from strategy detection/rejection counts), liquidity scanning (`SCANNING_LIQUIDITY`), sweep detection/expiry, recovery & `429` behavior, state file hygiene (`liquidity_vwap_state.json`), active position/pending orders, `15:15` handover (`DAILY_HALT`), EOD flatness, errors/warnings.
- **Strategy Metrics:** Reconcile **100%** of session JSONL event counts: `DETECTED` sweeps (`SWEEP_DETECTED`), `QUALIFIED_OR_REJECTED` (`SWEEP_EXPIRED`, `ABORT_*`), `1m` confirmation & `EXECUTED` paper trades, net P&L, `MFE/MAE`, exit reasons, `R`-multiple (`NOT_CAPTURED` if omitted), missed/expired sweeps (isolated strictly from `forward_test_telemetry.jsonl` and separate from structural maintenance).

### Report 4 — Consolidated System Daily Report & Verdict
1. Executive summary.
2. System-wide execution-mode verification (`OPENALGO_ANALYZE_MODE`, zero LIVE orders).
3. Engine-wise operational safety matrix (reconciling pre-baseline vs active-session events and full JSONL event totals).
4. Broker positions & open orders (`broker_snapshot`).
5. **HTTP `429` & Cooldown Monitoring Summary** (`429` frequency by engine/window, affected endpoints, cooldown & recovery durations, passive WS fallback behavior, and impact on strategy availability).
6. **Opportunity Visibility / Feed Availability & Recovery Summary** (quantify using measurable feed-health evidence per engine across its active session window: `FEED_LIVE` vs `FEED_STALE`/`FEED_DEAD` transition counts and recovery durations, cumulative `60s` REST cooldown window minutes vs passive WS tick coverage, OpenAlgo collection intervals, and any telemetry visibility gaps such as stdout-only rejections or TMUX buffer wraps).
7. Reconciliation summary (engine disk state vs verified broker state).
8. Combined trade & strategy-performance summary (`DETECTED` vs `QUALIFIED_OR_REJECTED` vs `EXECUTED`, keeping structural maintenance `MSS_LEVELS_PRUNED` & handover events separate).
9. Errors, warnings, contradictions & unresolved defects (including documented future telemetry enhancement for Options candidate-level JSONL events).
10. Evidence-quality assessment (`manifest.json` completeness, TMUX `PARTIAL` wraps, missing files).
11. **Daily Validation Verdict:** `PASS` | `FAIL` | `INCOMPLETE` (stating Safety, Strategy, and Evidence Quality separately).
12. **Forward-Validation Session Count Decision:** Whether this session counts toward the **5–6 valid session** target + updated cumulative ledger (remembering `2026-12-07` is excluded as `SESSION 1 — PARTIAL / BASELINE ACTIVATION`, and Broker-Side Protective SL integration remains a separate mandatory workstream before live consideration).
13. Recommended next actions.
