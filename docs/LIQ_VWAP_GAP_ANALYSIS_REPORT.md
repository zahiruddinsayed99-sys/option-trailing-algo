# `liq_vwap` Implementation Alignment & Gap Analysis Report

**Review Target:** `engines/liquidity_vwap/` (`models.py`, `liquidity_tracker.py`, `engine.py`, `live_runner.py`, `forward_test_runner.py`) + shared `config.py`, `broker_adapter.py`, `engines/options_momentum/screener.py`, `morning_launch.py`  
**Specification Baseline:** [`docs/SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md`](./SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md) (BA Specification V1.0)  
**Review Date:** 2026-12-04  
**Code Modification Status:** **Read-Only Audit — No Code Modified**

---

## Executive Summary

The existing `liq_vwap` engine is a **9-state, 1-minute, single-index (`SENSEX`/`NIFTY`), 1-lot option-buying engine** designed for paper/analyze operation. It already supports **both** bullish (`PDL`/`FSL` -> `CE`) and bearish (`PDH`/`FSH` -> `PE`) reversal workflows across **both** an early-session `PDH`/`PDL` window (`09:30–11:30` IST) and an afternoon `FSH`/`FSL` window (`13:30–14:45` IST) on the active index.

### BA Triage Summary

| Area | Assessment | Priority | Architectural Scope |
|---|---|---|---|
| Bullish/bearish sweep detection (`PDH`/`PDL`/`FSH`/`FSL`) | Already implemented | Preserve | Existing `liq_vwap` (`SENSEX`/`NIFTY`) |
| Index early-session (`09:30–11:30`) & afternoon (`13:30–14:45`) workflows | Already implemented | Preserve | Existing `liq_vwap` (`SENSEX`/`NIFTY`) |
| `15:15` square-off timestamp-rollover bug | Potential serious bug | **Critical (P0)** | Existing `liq_vwap` (`live_runner.py`) |
| Protective exit verification & partial-fill handling | Missing | **Critical (P0)** | Shared execution layer + `liq_vwap` |
| Restart open-position recovery & reconciliation | Missing | **Critical (P0)** | Shared execution layer + `liq_vwap` |
| SL monitoring during feed drops & stale-price exit fallback | Bug / execution risk | **Critical (P0)** | Existing `liq_vwap` (`live_runner.py`, `engine.py`) |
| Session-boundary (`11:30`/`14:45`) `active_sweep` cleanup | Bug identified | **High (P0/P1)** | Existing `liq_vwap` (`engine.py`) |
| `₹500` per-trade risk enforcement & cost/slippage buffer | Missing (distinct from `₹1,200` daily index cap) | **Critical before stock expansion** | Shared risk layer + `stock_liq_vwap` |
| Protected swing / MSS confirmation | Missing | **High** | `stock_liq_vwap` (and optional BA decision for `liq_vwap`) |
| Underlying VWAP and volume gates | Missing (`volume == 0` on spot index) | **High** | `stock_liq_vwap` (3m/1m stock volume) |
| Option quality validation (spread %, EMA, volume/momentum, IV) | Incomplete (capital band + option VWAP only) | **High** | Shared option validator + `stock_liq_vwap` |
| Individual-stock options (`INFY`-type early-session workflows) | Missing | **New development** | Separate `stock_liq_vwap` engine (do **not** overload `LiquidityVWAPEngine`) |

Across **5 live paper-mode sessions (`2026-11-30` to `2026-12-04`)** recorded in `logs/liquidity_vwap_telemetry.jsonl`, **`0` live paper trades have executed** (`18` `SWEEP_DETECTED`, `13` `SWEEP_EXPIRED`, `2` `ABORT_CAPITAL_BAND`).

---

## A. Existing Functionality – Implemented and Tested

| Capability | Actual Implementation | File / Symbol Evidence | Test / Log Evidence |
|---|---|---|---|
| **Bi-directional Sweep Detection (`PDH`/`PDL` & `FSH`/`FSL`)** | Scans high levels (`is_high=True` -> `PE`) and low levels (`is_high=False` -> `CE`) when wick overshoot is in `[min_sweep, max_sweep]` points; marks `lvl.used = True` if overshoot `> max_sweep`. | `engines/liquidity_vwap/liquidity_tracker.py:117-146` (`LiquidityTracker.scan_for_sweep`) | `tests/test_commit8_liq_vwap_v2.py:36-86`; `engines/liquidity_vwap/forward_test_runner.py:58-91`; `logs/liquidity_vwap_telemetry.jsonl:14-50` |
| **Non-Look-Ahead 1m Fractal Marking & Live Dedup** | `2n+1` (`n=5`, 11-bar) pivot confirmed only after `i+5` close; rejects out-of-order timestamps and deduplicates repeated timestamps. | `engines/liquidity_vwap/liquidity_tracker.py:46-115` (`on_1m_candle`, `_detect_fresh_fractals`) | `engines/liquidity_vwap/forward_test_runner.py:74-103` |
| **Dynamic Index Selection (`MIN_DTE >= 2`) & Lot Rollover** | Picks `SENSEX` (`BFO`) if nearest expiry DTE `>= 2`, else rotates to `NIFTY` (`NFO`); calendar rollover switches `SENSEX` lot `20 -> 25` for expiries `>= 2027-01-01`. | `engines/liquidity_vwap/engine.py:65-118` (`SharedBrokerBridge.select_active_index_and_expiry`); `config.py:123-173` (`get_lot_size`) | `tests/test_commit9_lot_rollover.py:13-114`; `engines/liquidity_vwap/forward_test_runner.py:32-37` |
| **Reclaim Window (5 vs. 7 1m Bars)** | `5`-bar base expiry (`sweep_expiry_candles`), extended to `7` bars (`sweep_expiry_extended_candles`) when penetration `>= 0.05%` (`sweep_penetration_pct_threshold`). | `engines/liquidity_vwap/engine.py:638-662` (`_effective_sweep_expiry_candles`, `_evaluate_1m_confirmation`) | `tests/test_commit8_liq_vwap_v2.py:64-86` |
| **Zero-Synthetic Spot VWAP & Option Strike VWAP Gate** | Keeps `tracker.vwap = None` when spot `volume <= 0` (never fabricates equal-weight spot VWAP); enforces `opt_close > opt_vwap` on selected option's 1m/3m history. | `engines/liquidity_vwap/liquidity_tracker.py:66-85`; `engines/liquidity_vwap/engine.py:298-361, 720-735` (`fetch_option_vwap`, `_enter_trade`) | `tests/test_commit8_liq_vwap_v2.py:36-63` |
| **Closest-to-ATM Capital-Band Strike Selection** | Iterates strikes closest-to-ATM first and picks first contract with `min_cap <= ltp * qty <= max_cap` (`₹4,000–₹5,500`, or `₹1,500–₹2,500` on `IS_EXPIRY_DAY`); rejects `stale_cache`. | `engines/liquidity_vwap/engine.py:220-296` (`select_option_strike_in_capital_band`) | `tests/test_commit8_liq_vwap_v2.py:87-100`; `logs/liquidity_vwap_telemetry.jsonl:38, 45` |
| **Daily Loss Cap & Telemetry Stats Recovery** | Halts at `daily_max_loss = -1200.0` (headroom check before entry + bar circuit breaker); startup recovers today's non-`FORWARD_TEST` `POSITION_CLOSED` P&L, `FULL_STOP_LOSS` count, and trade count. | `engines/liquidity_vwap/engine.py:573-584, 754-768`; `engines/liquidity_vwap/live_runner.py:293-324, 585-594` | `tests/test_commit8_liq_vwap_v2.py:102-115` |
| **Feed-Health Watchdog & 429 Cooldown Respect** | `FeedHealthWatchdog` (30s stale threshold, blocks `stale_cache`, 30s resubscribe cooldown, 60s REST cooldown, requires `ws_tick_ts > stale_since` to resume). | `engines/liquidity_vwap/live_runner.py:26-206` (`FeedHealthWatchdog`); `broker_adapter.py:430-470` | `tests/test_ws5_liq_vwap_watchdog.py:78-166` |
| **Single-Fire Level Lock** | Marks `sweep.level.used = True` on entry, expiry, over-extension, or pre-trade abort. | `engines/liquidity_vwap/engine.py:658, 698, 714, 728, 747, 756, 790` | `engines/liquidity_vwap/forward_test_runner.py:96-119` |
| **Paper/Analyze Mode & Tmux Orchestration** | `paper_mode` defaults to `True`; `morning_launch.py` supports `--liq-vwap-only` / `--no-restart`; `status.sh` parses `logs/liquidity_vwap_telemetry.jsonl`. | `engines/liquidity_vwap/models.py:46-48`; `morning_launch.py:80-166`; `status.sh:42-70` | `logs/liquidity_vwap_telemetry.jsonl` (`PAPER` entries) |

---

## B. Implemented But Not Adequately Validated

1. **Position Management (`+1.5R` BE, `+3.0R` Target, Option SL, Index Stop Level, `check_open_position_tick`):**
   - Implemented in `engines/liquidity_vwap/engine.py:617-636, 806-842`, but **zero unit tests in `tests/`** test `_manage_open_position`, `FULL_STOP_LOSS`, `BREAKEVEN_STOP`, `index_sl_hit`, or `check_open_position_tick`. Only `BREAKEVEN_ARMED_1_5R` and `TARGET_3R_HIT` are exercised in the offline script `forward_test_runner.py:67-91`.
2. **`ABORT_CHASE_GUARD` (`opt_risk / opt_ltp > 0.25`) & Daily Headroom Abort (`remaining_headroom < planned_loss`):**
   - Implemented in `engines/liquidity_vwap/engine.py:745-768`, with **no unit tests** in `tests/`.
3. **Circuit Breakers (`max_daily_full_sls == 2`, `max_daily_trades == 3`, `15:15` `HARD_SQUAREOFF_1515`):**
   - `daily_max_loss` is tested (`tests/test_commit8_liq_vwap_v2.py:102-105`), whereas `max_daily_full_sls == 2`, `max_daily_trades == 3`, and `HARD_SQUAREOFF_1515` with an open position have **no unit tests** (`forward_test_runner.py` ends flat after 2 wins).
4. **Live/OpenAlgo `SharedBrokerBridge` REST & Order Paths:**
   - `select_option_strike_in_capital_band` (`get_multiquotes` + `valid_depth` branch, `engine.py:266-296`), `fetch_option_vwap` (`1m`/`3m` history fetch, `engine.py:314-361`), `place_entry_order`, and `place_exit_order` (`paper_mode=False`, `engine.py:442-476`) have **no unit tests** (`test_commit8` uses `offline_sim=True`).
5. **Pre-Market PDH/PDL Resolution, 1m Hydration & 429 Backoff:**
   - `_resolve_pdh_pdl`, `_hydrate_today_1m_bars`, and `_fetch_history_with_429_retry` (`live_runner.py:361-547`) have **no unit tests**.
6. **Live Paper Trade Execution Proof:**
   - Empirical logs (`logs/liquidity_vwap_telemetry.jsonl`, 50 lines across `2026-11-30` to `2026-12-04`) show **`0` executed trades** (`0` `ENTRY_FILLED`, `0` `POSITION_CLOSED`), meaning end-to-end live-market entry, BE, SL, and exit have **never executed** in live paper mode yet.

---

## C. Missing Functionality (vs. BA Specification V1.0)

1. **Individual Stock / Multi-Symbol Derivatives Universe & F&O Eligibility (Spec §2 & §8):**
   - `EngineConfig.supported_indices` (`models.py:51-56`), `SharedBrokerBridge` (`engine.py:65-218, 502`), and `live_runner.py:574-575` are hardwired to a single index (`SENSEX`/`BFO` or `NIFTY`/`NFO`).
   - **Missing:** Configurable stock F&O universe, F&O eligibility verification, per-stock lot-size/strike-step lookup, and multi-symbol tracking loop. Consequently, **early-session individual-stock sweeps (e.g., `INFY`) cannot run in `liq_vwap`**.
   - *Context:* Early-session **index** `PDH`/`PDL` sweeps (`09:30–11:30`) *are* already supported in `liq_vwap`; individual-stock **cash equity** (non-options) sweeps are implemented separately in `engines/equity_intraday/`.
2. **Additional Liquidity Reference Levels & Separated Lifecycle States (Spec §3):**
   - `LiquidityType` (`models.py:27-31`) only defines `PDH`, `PDL`, `FRESH_SWING_HIGH`, `FRESH_SWING_LOW`. **Missing:** `ORH`, `ORL`, `EQH`, `EQL`, configurable equal-level tolerance, `source` metadata, and separated level lifecycle vs. setup rejection states (`FRESH`/`ACTIVE` -> `SWEPT` -> `RECLAIM_ARMED` -> `COOLDOWN` -> `CONSUMED` / `EXPIRED` / `INVALIDATED` with `retry_count` & `max_retries`).
3. **Protected-Swing Structure Break / MSS Gate (Spec §4 B4 & §5 A4):**
   - No tracking of last valid protected swing high/low (`FSH`/`FSL`) or displacement break confirmation prior to entry.
4. **Underlying VWAP & Volume Confirmation (Spec §4 B5/B6 & §5 A5/A6):**
   - No underlying VWAP retest/rejection gate (disabled on 0-volume spot indices) and **no volume confirmation** (`volume >= mult * rolling_avg`) anywhere in `liq_vwap` (`live_runner.py:707` hardcodes `volume=0.0` on live 1m bars).
5. **Option Quality Gates (Spec §4 B7 & §5 A7):**
   - Missing: explicit bid/ask **spread %** threshold (`select_option_strike_in_capital_band` checks `valid_depth` boolean only), **EMA 9/26 alignment**, **option volume** check, **premium momentum** check, and **IV/premium suitability** check.
6. **`₹500` Per-Trade Risk Sizing, Actual Cost Formula & Concurrent Exposure Controls (Spec §6):**
   - No `₹500` planned-risk cap, no dynamic lot/risk-limit check from stop distance and actual lot size, no separation between per-trade risk, daily loss limit, lot capital, and **concurrent exposure controls**, and no contract-aware transaction-cost/slippage formula (`config.ESTIMATED_CHARGES_PER_TRADE = 55.0` is a flat index-option placeholder unused in `engines/liquidity_vwap/` and cannot be assumed universally for stock options).
7. **Execution Hardening & Restart Open-Position Reconciliation (Spec §6 Additional Controls):**
   - Missing: **protective exit verification** (`_verify_protective_exit` in `engines/common/feed_health.py:385` is unused), **partial-fill handling**, **duplicate-order guard**, **broker position reconciliation**, and **restart recovery for an open position** (no state JSON file, no `get_positions()` / `get_orderbook()` calls).
8. **Missing State Machine States & Audit Telemetry Fields (Spec §7 & §9):**
   - Missing states: `RECLAIM_CONFIRMED`, `ENTRY_READY`, `ORDER_PENDING`, `POSITION_CLOSED`, `LEVEL_CONSUMED`, `LEVEL_EXPIRED`, `SETUP_INVALIDATED`, `FEED_UNHEALTHY`, `TIME_EXIT`, `ORDER_REJECTED`.
   - `_log_event` (`engine.py:523-533`) uses timezone-naive `datetime.now().isoformat()` (no `+05:30`) and omits direction, reclaim timestamp/price, structure-break flag, VWAP value/relation, volume ratio, strike/expiry, spread, order ID/status, trailing changes, and feed-health status.
9. **Segmented Performance Metrics (Spec §11):**
   - No automated reporting split by CE vs. PE, PDH vs. PDL, ORH vs. ORL, morning vs. afternoon, MFE/MAE, false sweeps, or feed failures.

---

## D. Logic That Differs From the Proposed Specification

| Dimension | BA Specification V1.0 | Actual `liq_vwap` Implementation | Source Reference |
|---|---|---|---|
| **Candle Timeframe** | Signal candles (3m/intraday) | **1m** finalized bars (`candles_1m`) | `liquidity_tracker.py:23` |
| **Session Window Scope** | Configurable early + afternoon + individual stocks | `09:30–11:30` scans **`PDH`/`PDL` only**; `11:30–13:30` marks `FSH`/`FSL` only; `13:30–14:45` scans **`FSH`/`FSL` only**; index-only | `engine.py:586-595` |
| **Reclaim Window** | Max **4** subsequent signal candles | **5** 1m candles (`sweep_expiry_candles`), extended to **7** if penetration `>= 0.05%` | `models.py:82-84`; `engine.py:638-662` |
| **Sweep Tolerance** | Configurable minimum distance/tolerance | Fixed index **points** (`NIFTY 5–45`, `SENSEX 15–130`), not percentage | `models.py:76-81` |
| **Structure Break** | Break past last valid protected swing high/low | **2-bar candle-color reversal** breaking `prev_candle.low`/`high` + reclaiming `sweep.level.price` | `engine.py:670-675` |
| **VWAP Gate** | Underlying price vs. Session VWAP (+ retest) | **Option strike chart** `opt_close > opt_vwap`; underlying spot VWAP disabled when `volume == 0` | `engine.py:720-735`; `liquidity_tracker.py:67-85` |
| **Strike Selection** | ATM/ITM strike validation | Capital band `₹4,000–₹5,500/lot` closest-to-ATM — frequently selects **OTM** strikes or aborts (`ABORT_CAPITAL_BAND`) | `engine.py:220-296` |
| **Risk Cap & Sizing** | Max **₹500** planned risk/trade incl. costs/slippage | Fixed **1 lot**; **no ₹500 cap**; checks `opt_risk / opt_ltp <= 25%` and `planned_loss <= remaining_headroom` vs. **`₹1,200` daily loss cap** (`cost = 0`) | `models.py:90-105`; `engine.py:745-768` |
| **Option SL Derivation** | Derived from underlying structure -> option stop + buffer | Fixed **`0.5` delta** (`round(max(idx_risk, 5.0) * 0.5, 2)`) regardless of strike moneyness/delta | `engine.py:737-746` |
| **Breakeven Protection** | Move SL to BE at `+1.5R` **with cost protection** | Moves SL to exact `pos.option_entry` at `+1.5R` (**cost-to-cost, zero fee buffer**) | `engine.py:819-827` |

---

## E. Potential Bugs, Race Conditions, and Execution Risks

1. **HIGH — `15:15` Hard Square-Off Bypass Risk (`live_runner.py:659-665`):**
   - At `now_t >= 15:15`, `live_runner.py` calls `engine.on_1m_bar(current_bar)` and immediately executes `break`. At `15:15:00`, `current_bar.timestamp` is still `15:14:00` (bar rollover occurs later at lines `709-719`). Inside `on_1m_bar`, `t = candle.timestamp.time()` is `15:14 < 15:15`, so the square-off block (`engine.py:547-552`) is **skipped** and the process exits with an open position. Additionally, if `current_bar is None` and `engine.position is not None`, line `663` passes `spot_ltp = 0.0` to `check_open_position_tick`.
2. **HIGH — Stale Spot or Option Feed Skips SL/Target Monitoring (`live_runner.py:678-697`):**
   - When spot is stale (`not is_fresh_tick`), `continue` on line `683` skips `check_open_position_tick`, leaving `pos.option_sl` and `pos.option_target` unmonitored. When the option feed is stale, `continue` on line `697` skips `current_bar` updates and `index_sl_hit` checks.
3. **HIGH — Stale Cache Used for SL Checks & Unsafe Exit Price Fallback (`engine.py:811-813, 857-861`):**
   - `_manage_open_position` calls `fetch_live_ltp` without `for_order_entry=True`, allowing `15–30s` `stale_cache` quotes to trigger SL/BE/target. In `_exit_position`, if `fetch_live_ltp` raises `ValueError`, it falls back to `exit_ltp = pos.option_entry`, which in Analyze mode (`BrokerAdapter.place_market_order` -> marketable `LIMIT`) submits an exit limit near `option_entry` instead of current market.
4. **MEDIUM — Orphaned `active_sweep` Across `11:30` / `14:45` Boundaries (`engine.py:586-595`):**
   - A sweep armed at `11:28` or `14:44` hits the `else: return` branch at `11:31` / `14:46` without clearing `self.active_sweep` or emitting `SWEEP_EXPIRED` (violates T17).
5. **MEDIUM — Pre-Entry Transient Aborts Conflate Setup Rejection with Permanent Level Consumption (`engine.py:698, 728`):**
   - `ABORT_CAPITAL_BAND` and `ABORT_OPTION_VWAP` immediately set `sweep.level.used = True` even though no order was placed and the underlying liquidity structure was not invalidated. Confirmed in live log `logs/liquidity_vwap_telemetry.jsonl:44-45` (`2026-12-04 10:07:05`, `SENSEX` `PDL` permanently consumed on `ABORT_CAPITAL_BAND`). Transient option-quality/capital-band failures should be separated from level consumption via configurable cooldown, retry count, and setup expiry rather than destroying the level on first transient reject.
6. **MEDIUM — No Protective Exit Verification, Partial-Fill Accounting, or Restart Open-Position & Trade-Count Recovery (`engine.py:442-476, 576`, `live_runner.py:585-594`):**
   - `place_exit_order` trusts `status == "success"` without calling `_verify_protective_exit` or checking `positionbook`; `place_entry_order` ignores `filled_quantity`; restarting while `IN_POSITION` creates an orphaned broker position (`engine.position = None`).
   - **Restart `trade_counter` bug (`engine.py:576`):** `on_1m_bar` checks `len(self.closed_positions) >= self.cfg.max_daily_trades`, which resets to `0` on restart even though `live_runner.py:588` restores `engine.trade_counter = rec_trades`.
7. **MEDIUM — Missing `max_sweep` Guard During Reclaim Confirmation, No `13:30` MSS Pruning & Arbitrary `T18` Conflict Tie-Break (`liquidity_tracker.py:118`, `engine.py:589-590, 650-653`):**
   - `LiquidityTracker.scan_for_sweep` returns the **first** match in dict-insertion order (`line 118`); a high-volatility outside bar sweeping both high and low levels simultaneously arbitrarily picks whichever level was inserted first instead of rejecting (`T18`).
   - `scan_for_sweep` enforces `overshoot <= max_sweep` on Bar 0, but `_evaluate_1m_confirmation` (`lines 650-653`) updates `sweep.sweep_extreme` on subsequent bars without invalidating the setup if price blows past `max_sweep`.
   - At the `13:30` IST afternoon handover, stale opposite-side `FSH`/`FSL` levels are not pruned when spot prints a confirmed MSS break.
8. **MEDIUM — Missing 1m Bars Skew Fractal Window & `SWEEP_EXPIRED` Off-By-One:**
   - Feed pauses (`>60s`, e.g., `2026-12-03 14:03` -> `14:22` in `logs/liquidity_vwap_telemetry.jsonl:39-40`) leave missing minutes out of `candles_1m`, stretching the `2n+1` fractal window across gaps. Also `SWEEP_EXPIRED` logs `"bars": 8` after `7` bars because `candles_elapsed` is incremented before the `> max_bars` check (`engine.py:655-661`).
9. **LOW — Stale `lot_sizes` Default (`20`) & Synchronous `0.8s` Subscribe Sleep on Entry:**
   - `EngineConfig.lot_sizes` defaults `SENSEX: 20` (`models.py:61`) if `select_active_index_and_expiry` uses `expiry_map` without SQLite lookup for `>= 2027-01-01`. Also `fetch_live_ltp` calls `ensure_subscribed` (`engine.py:407`), causing a `0.8s` sleep inside `BrokerAdapter.ensure_subscribed` (`broker_adapter.py:131`) if the strike was not pre-subscribed.

---

## F. Features That Must Remain Unchanged

1. `MIN_DTE >= 2` dynamic `SENSEX` -> `NIFTY` rotation and `2027-01-01` lot-size calendar rollover (`SharedBrokerBridge.select_active_index_and_expiry`, `config.get_lot_size`).
2. Zero-synthetic-VWAP protection when spot `volume <= 0` (`LiquidityTracker._update_vwap`, `_recompute_last_vwap`).
3. Non-look-ahead `2n+1` fractal pivot confirmation and duplicate/out-of-order 1m timestamp guard (`LiquidityTracker.on_1m_candle`).
4. `FeedHealthWatchdog` 30s stale guard, 30s resubscribe cooldown, 60s REST cooldown, fresh WS timestamp resumption rule, and shared 429 lock (`live_runner.py`, `broker_adapter.py`).
5. `FORWARD_TEST` isolation in `_recover_daily_stats_from_telemetry` (`live_runner.py:293-324`).
6. Paper/Analyze mode defaults (`LIQUIDITY_VWAP_PAPER_MODE=True`, marketable-LIMIT translation in Analyze mode).

---

## G. Recommended Enhancements (Aligned to Master Phase 2 + BA Refinements)

- **Master Phase 2 (`feat/phase2-engine-alignment` — Critical Safety + Engine Alignment, preserving `liq_vwap` index strategy rules):**
  1. **BA P0 Safety on `liq_vwap`:** Fix `15:15` square-off timestamp-rollover bug (`live_runner.py:659-665`), decouple open-position SL/target monitoring from spot/option feed `continue` skips (`live_runner.py:678-697`), clear `active_sweep` on `11:30`/`14:45` cutoffs, pass `for_order_entry=True` on SL/exit LTP fetches, harden `_exit_position` zero-quote fallback, fix `trade_counter` restart bypass (`engine.py:576`), enforce `max_sweep` during `_evaluate_1m_confirmation`, add partial-fill reconciliation (`get_orderbook`), duplicate-order guard, and restart open-position recovery (`get_positions` + state JSON).
  2. **`liquidity_vwap` Master Alignment:** Migrate onto `engines/common/` (`EnginePhase`/`EngineSubstate`, `TelemetryWriter` with IST `+05:30`, `FeedHealthMachine` + `_verify_protective_exit`), compute contract-aware net charges (starting from `ESTIMATED_CHARGES_PER_TRADE = 55.0` for index options only when configured, not assumed universally), and prune opposite-side `FSH`/`FSL` levels on confirmed `13:30` IST MSS. Keep `5/7`-bar reclaim, capital-band, and `₹1,200` daily / 1-lot index strategy rules unchanged unless explicitly approved.
  3. **`options_momentum` & `status.sh` Alignment:** Migrate `options_momentum` onto `TelemetryWriter` (`logs/v3_telemetry.jsonl`, IST), `FeedHealthMachine` + `_verify_protective_exit`, keep `10:00`/`11:30` IST `CE <-> PE` reassessment **separately configurable & disabled by default** until independently approved, and update `status.sh` to parse all JSONL logs uniformly. *(See BA Approval Log in [`LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md` §9](./LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md#9-ba-review-cycles--formal-approval-log).)*
- **Shared Risk, Execution & Level-Lifecycle Controls (Critical Before Stock Expansion):**
  1. Build `engines/common/risk.py` (`RiskAuthorizer`) enforcing strict `₹500` max planned risk/trade for stock options (rejecting if 1 lot exceeds `₹500`), actual contract-specific transaction-cost & slippage calculation (brokerage + statutory STT/exchange/SEBI/stamp/GST + spread slippage — never a hardcoded `₹55` universal assumption), and explicit separation of per-trade risk, daily loss limit, lot capital, and **concurrent exposure controls**.
  2. Build `engines/common/execution.py` (`OrderExecutionManager`) for duplicate-order prevention, partial-fill reconciliation, protective exit verification, and restart position recovery.
  3. Separate **liquidity-level consumption** from **transient setup rejection** using configurable cooldown, setup expiry, and max retry limits (`FRESH/ACTIVE` -> `SWEPT` -> `RECLAIM_ARMED` -> `COOLDOWN` -> `CONSUMED/EXPIRED/INVALIDATED`).
- **Master Phase 3 — New Individual-Stock Options Engine (`engines/stock_liq_vwap/`) & Forward Validation:**
  1. Build a **dedicated `engines/stock_liq_vwap/` package** (do **not** overload `LiquidityVWAPEngine`) supporting configurable F&O stock universe, bullish `PDL`/`ORL` sweep -> reclaim -> bullish MSS -> `CE` and bearish `PDH`/`ORH` sweep -> reclaim -> bearish MSS -> `PE` (plus `FSH`/`FSL`/`EQH`/`EQL`), morning & afternoon structural reversals, **3m context + 1m entry confirmation**, underlying VWAP, volume, MSS, and option quality confirmation.
  2. Run `10–15` dedicated paper-trading sessions measuring `CE` vs. `PE`, `PDH` vs. `PDL`, `ORH` vs. `ORL`, morning vs. afternoon, slippage, drawdown, and expectancy (Spec §11).

---

## H. Acceptance Tests Required Before Approval (`T01–T18`)

| Test | Scenario | Current Status | Gap / Action Required |
|---|---|---|---|
| `T01` | PDH sweep + bearish reclaim + structure break | Partial | 2-bar engulf tested; protected-swing MSS break missing. |
| `T02` | PDL sweep + bullish reclaim + structure break | Partial | 2-bar engulf tested; protected-swing MSS break missing. |
| `T03` | PDH sweep without reclaim | Partial | Add explicit PDH expiry unit test. |
| `T04` | PDL sweep without reclaim | Covered | Verified in `tests/test_commit8_liq_vwap_v2.py:64-75`. |
| `T05` | Reclaim without structure break | Missing | Requires MSS gate decision/implementation + test. |
| `T06` | Structure break without VWAP confirmation | Partial | Option VWAP reject covered; underlying VWAP missing. |
| `T07` | Underlying bearish but PE weak | Partial | Covered via `ABORT_OPTION_VWAP` only; EMA/spread/momentum missing. |
| `T08` | Underlying bullish but CE weak | Partial | Covered via `ABORT_OPTION_VWAP` only; EMA/spread/momentum missing. |
| `T09` | Stale market feed | Partial | `FeedHealthWatchdog` covered; add end-to-end runner entry-block test. |
| `T10` | Duplicate sweep event | Partial | Add explicit unit test for duplicate sweep & duplicate order guard. |
| `T11` | Partial entry fill | Missing | Implement partial-fill reconciliation + unit test. |
| `T12` | Protective SL placement failure | Missing | Integrate `_verify_protective_exit` + failure/429 unit test. |
| `T13` | Restart with open position | Missing | Implement state + `get_positions()` recovery + unit test. |
| `T14` | Daily loss/trade limit reached | Partial | `daily_max_loss` covered; add `max_daily_full_sls == 2` and `max_daily_trades == 3` tests. |
| `T15` | `15:15` square-off | Missing | Fix `live_runner.py:659-665` bug + add `15:15` open-position unit test. |
| `T16` | PDH/PDL already consumed | Partial | Add explicit unit test verifying non-retrigger after trade/expiry. |
| `T17` | Sweep/reclaim after allowed window | Missing | Fix `11:30`/`14:45` `active_sweep` cleanup + add boundary tests. |
| `T18` | Bullish and bearish signals conflict | Missing | Replace first-match dict scan (`liquidity_tracker.py:118`) with full-scan conflict detection (`CONFLICTING_SIGNALS_REJECT`, zero orders) + add unit test. |

---

## Cross-References

- BA Specification: [`docs/SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md`](./SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md)
- Proposed Implementation & Forward-Test Plan: [`docs/LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md`](./LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md)
