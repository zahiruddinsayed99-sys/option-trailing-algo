# SwingPilot – Lightweight Technical Specification (TS)

**Scope:** Codebase layout, broker/feed architecture, state persistence, telemetry, and daily operations.  
**Last Verified Against Code:** 2026-12-06 (`feat/equity-liquidity-sweep` @ `ff871ec`)  
**Update Rule:** Edit this file **only** when modules, broker interfaces, state/log formats, or ops commands change.

---

## 1. Repository & Module Architecture

```text
option-trailing-algo/
├── config.py                     # Mode, windows, risk limits, SENSEX/NIFTY lot rollover, daily_targets loader
├── broker_adapter.py             # Unified OpenAlgo WS/REST + SIMULATION adapter, 429 guard, order/book helpers
├── morning_launch.py             # Pre-market screener runner -> daily_targets.json -> tmux session launcher
├── status.sh                     # Health + tmux + CSV/JSONL daily summary check
├── engines/
│   ├── common/
│   │   ├── lifecycle.py          # Canonical 7-state EnginePhase, 6-state EngineSubstate, IST TelemetryWriter
│   │   └── feed_health.py        # FeedHealthMachine (15s/35s default; 30s/60s equity), cross-process 429 lock, _verify_protective_exit
│   ├── equity_intraday/          # Cash Equity Sweep V2.1 (screener.py, levels.py, engine.py)
│   ├── liquidity_vwap/           # 1-lot Index Sweep + VWAP (models.py, liquidity_tracker.py, engine.py, live_runner.py, forward_test_runner.py)
│   └── options_momentum/         # V4.0 Options Momentum (screener.py, engine.py)
└── tests/                        # unittest suite (43 tests passing via ./venv/bin/python -m unittest discover -s tests -q)
```

---

## 2. Core Technical Infrastructure

### 2.1 Broker Gateway (`broker_adapter.py:BrokerAdapter`)
- **Modes:** `SIMULATION` (synthetic deterministic prices, 0 network calls) vs. `OPENALGO` (local gateway `http://127.0.0.1:5000`, WebSocket primary + throttled REST fallback).
- **Analyze/Paper Order Safety:** In Analyze/Paper mode (`_is_analyze_or_paper_mode`), `place_market_order` converts orders into `0.05`-tick-aligned marketable `LIMIT` orders (`ltp ± 0.2%`).
- **Passive Streaming vs. Entry Probes:**
  - `get_quote(..., allow_rest=False)` reads WS cache (`<= 15.0s` fresh; `15–30s` tagged `stale_cache=True`; `> 30s` returns `None`) without REST traffic.
  - `for_order_entry=True` rejects `stale_cache` quotes.
- **Cross-Process HTTP 429 Guard:** Any REST 429/error triggers a `60.0s` global cooldown persisted in `logs/rest_rate_limit_lock.json` (`engines/common/feed_health.py`), halting REST probes across all tmux engines simultaneously.

### 2.2 Feed Health & Exit Verification (`engines/common/feed_health.py`)
- **`FeedHealthMachine`:** 4-state tracker (`FEED_LIVE` -> `FEED_STALE` -> `FEED_RECOVERING` -> `FEED_DEAD`) with `60.0s` REST probe cooldown.
  - Default thresholds: `15.0s` stale / `35.0s` dead.
  - Cash-equity thresholds (`EquitySweepEngine`): `30.0s` stale / `60.0s` dead; when `allow_rest=False`, evaluates quote age directly (`broker.get_ws_tick_age` / `exchange_ts` / `now_mono`) so `15–29s` midday gaps stay `FEED_LIVE`.
  - *(Note: `liquidity_vwap` currently uses `FeedHealthWatchdog` (`30s` stale) in `live_runner.py`; migration to `FeedHealthMachine` is approved for Master Phase 2.)*
- **`_verify_protective_exit`:** Checks `orderbook`/`orderstatus` completion **and** `positionbook`/`openposition` `netqty == 0` before clearing an active position (`429`-safe).

### 2.3 State Persistence, Caches & Telemetry Logs

| File | Producer | Purpose |
|---|---|---|
| `daily_targets.json` | `morning_launch.py` | Daily options strikes/lot/expiry + equity watchlist & `PDH`/`PDL` |
| `logs/active_options_config.json` | `options_momentum/screener.py` | Selected index, expiry, lot size, candidate strikes |
| `logs/pdh_pdl_cache.json` | `liquidity_vwap/live_runner.py` | Daily index `PDH`/`PDL` cache |
| `logs/equity_atr_cache.json`, `logs/equity_pdh_pdl_cache.json` | `equity_intraday/screener.py` | Lazy ATR-14 & Top-4 `PDH`/`PDL` caches (avoids 30-stock REST bursts) |
| `logs/equity_sweep_state.json` | `equity_intraday/engine.py` | Restart reconciliation (`phase`, `pending_limit`, `active_position`, `used_levels`, `mss_invalidated_levels`) |
| `logs/market_regime_state.json` | `equity_intraday/levels.py` | Per-symbol `MSS_INVALIDATED` state & `trend_bias` |
| `logs/rest_rate_limit_lock.json` | `engines/common/feed_health.py` | Cross-process `60s` REST 429 cooldown lock |
| `v3_paper_trades_log.csv`, `equity_paper_trades_log.csv` | `options_momentum`, `equity_intraday` | Trade-level CSV ledgers & restart P&L recovery |
| `logs/equity_sweep_telemetry.jsonl`, `logs/liquidity_vwap_telemetry.jsonl` | `equity_intraday`, `liquidity_vwap` | Event-level JSONL audit streams (`TelemetryWriter` IST `+05:30` for equity) |

---

## 3. Daily Operations & Troubleshooting Commands

- **Pre-market dry run (`09:08–09:13` IST):** `source venv/bin/activate && python3 morning_launch.py --dry-run`
- **Launch all engines in tmux (`algo_sess0`):** `python3 morning_launch.py` *(windows: `options`, `equity`, `liq_vwap`)*
- **Health & daily P&L check:** `./status.sh`
- **Run full test suite:** `./venv/bin/python -m unittest discover -s tests -q` *(must pass before any commit/launch)*
- **Common failure checks:**
  1. `OpenAlgo: DOWN` in `./status.sh` -> Verify OpenAlgo server on `:5000` and Fyers login before launching.
  2. `429 cooldown active` -> Wait `60s` (`logs/rest_rate_limit_lock.json`); avoid running multiple screeners back-to-back without `morning_launch.py` pacing.
  3. `0` trades or unexpected skips -> Inspect `reject_reason` / `ABORT_*` in `logs/equity_sweep_telemetry.jsonl` and `logs/liquidity_vwap_telemetry.jsonl`.

---

## 4. Roadmap Reference

- **Master Phase 2** (`feat/phase2-engine-alignment`) and **Master Phase 3** (`engines/stock_liq_vwap/`): tracked in [`docs/LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md`](./LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md).
