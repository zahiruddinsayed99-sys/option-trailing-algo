# SwingPilot — P1 Shadow Observer API & Resource Impact Assessment

- **Assessment Date:** `2026-12-07`
- **Current P1 Runtime Mode:** **OFFLINE ONLY (`allow_live_api=False`)** — **0 live API requests / 0 WebSocket subscriptions**.

---

## 1. Existing SwingPilot API & Feed Audit

All three trading engines share a single local OpenAlgo gateway (`http://127.0.0.1:5000`, `openalgo==2.2.1`) backed by a single Fyers broker account and rate-limit quota:

| Component | Market-Hours Data Usage (`09:15–15:15 IST`) | REST Endpoints / Risk |
|---|---|---|
| `morning_launch.py` (`~09:05–09:14 IST`) | `select_trending_sensex_stocks` (`multiquotes` up to 30 SENSEX stocks) + `screen_strikes` (`symtoken` SQLite RO + `quotes`/`multiquotes`) | Bursts REST calls pre-open; paces 1.5s–5.0s before launching `tmux` |
| `engines/options_momentum/engine.py` | 4-day `3m` `fetch_multi_day_history` hydration + WS `subscribe_quote` + `1.5s` loop `get_quote` + strike-rotation `spot_hist` | Falls back to `multiquotes` if WS stale/desync; triggers 60s global cooldown on 429 |
| `engines/equity_intraday/engine.py` | `fetch_intraday_history` per watchlist stock (`_history_pace_sec`) + `1.5s` loop passive WS (`allow_rest=False` monitoring, REST only on order/reconcile) | History backfill after outages can hit 429 if unpaced |
| `engines/liquidity_vwap/live_runner.py` | `fetch_intraday_history` + WS `subscribe_quote` + `get_quote` (`allow_rest=True` for order entry) | Shares OpenAlgo REST & WS connection |
| `scripts/eod_collect.py` (`~15:20 IST`) | Sequential one-shot `analyzerstatus`, `positionbook`, `orderbook`, checking `logs/rest_rate_limit_lock.json` before every call | Post-market only; skips REST if 429 lock active |

### Observed Dec 7 Production Constraint
- On `2026-12-07`, `logs/rest_rate_limit_lock.json` recorded a cross-process 60s REST 429 cooldown at `13:45:55.050496+05:30` (`source: "BrokerAdapter"`, `reason: "broker_429_cooldown"`), and `logs/eod_archive/2026-12-07/safety_events.txt` logged multiple `[429 COOLDOWN]` events across the partial session.
- **Implication:** A separate OS process does **NOT** receive separate Fyers/OpenAlgo API quota. Uncoordinated polling between `09:15–09:30 IST` (when all three engines hydrate history, Opening Range, and candidate option strikes) risks triggering HTTP 429 cooldowns across all live trading engines.

---

## 2. Available Symbol & Endpoint Audit (`openalgo.db` & SDK `2.2.1`)

Read-only inspection of `~/trading-projects/openalgo/db/openalgo.db` (`symtoken`) and `openalgo.api` confirms:
- **Index Spots:** `('NIFTY', 'NSE_INDEX')`, `('SENSEX', 'BSE_INDEX')` — note that spot quotes in SwingPilot frequently report `volume=0.0`.
- **India VIX:** `('INDIAVIX', 'NSE_INDEX', 'India VIX', 'EQ')` exists in `symtoken`, though **not currently fetched** by any existing engine.
- **Index Futures:** `NIFTY29DEC26FUT` (`NFO`), `SENSEX31DEC26FUT` (`BFO`), etc. exist in `symtoken`.
- **SDK Methods Present in `openalgo==2.2.1`:** `history(...)`, `multiquotes(...)`, `optionchain(underlying, exchange, expiry_date, strike_count)`, `optiongreeks(symbol, exchange, ...)`, `holidays(year)`. Neither `optionchain`, `optiongreeks`, nor `INDIAVIX` is currently called by any existing engine.

---

## 3. P1 API Impact Summary (Current vs. Future Approval Gate)

| Phase | Network / API Calls | Risk to Forward Validation |
|---|---|---|
| **Current P1 Offline Implementation** | **0 REST calls, 0 WS connections, 0 SQLite writes** | **Zero** (`allow_live_api=False` hard-enforced) |
| **Future Live EOD Collection (Requires Separate Approval)** | At `>= 15:35 IST` (after `collect_eod.sh` and engine shutdown): max ~6–8 paced sequential REST calls (`history` for NIFTY, SENSEX, INDIAVIX + optional `optionchain`/`multiquotes`), honoring `logs/rest_rate_limit_lock.json` with `>= 1.5s` pacing | **Low** if strictly post-15:35 IST after engines exit; **High** if run concurrently during market hours |
| **Future Live Morning Collection (`09:20–09:30 IST`, Requires Separate Approval)** | Concurrent polling during `09:15–09:30` overlaps peak engine hydration & opening-range traffic | **UNAPPROVED / BLOCKED** until a read-only shared telemetry/cache export or explicit rate-budgeted gateway check is approved after the 5–6 session baseline validation |

---

## 4. Measured Offline Resource Usage (Python 3.12.3, WSL `venv`)

Measured via `tracemalloc` and `time.perf_counter()` over **10 full dual-instrument (`NIFTY` + `SENSEX`) sessions** (`20` EOD + `20` Morning snapshots, `20` classifications, `10` JSON+MD session reports, `1` experiment summary):
- **Total Elapsed Time:** `467.37 ms` (`~46.7 ms` per session)
- **Current Traced Memory:** `199.1 KB`
- **Peak Traced Memory:** `908.5 KB` (`< 1 MB`)
- **Shared Engine Contention:** None (`0` shared files, `0` shared locks, `0` background daemons).
