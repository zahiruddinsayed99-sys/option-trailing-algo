# Daily Launch & Operations Cheatsheet (All 3 Engines)

Unified daily runbook for `option-trailing-algo` on branch `dev` (with `feat/phase2-engine-alignment` Phase 2, Round 6B, EOD collector, and Round 7 post-market BA fixes merged) covering **OpenAlgo**, **Options Momentum (`engines/options_momentum/engine.py`)**, **Cash Equity Liquidity Sweep (`engines/equity_intraday/engine.py`)**, and **1-Lot Liquidity Sweep + VWAP (`engines/liquidity_vwap/live_runner.py`)**.

---

## 1. Engine Matrix (Verified Against Current Code)

| Engine | Script & `tmux` Window | Capital / Sizing | Key Session Windows (IST) | Daily Caps & Kill-Switches | Trade / Telemetry Log |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. Options Momentum (V4.0)** | `engines/options_momentum/engine.py`<br>`algo_sess0:options` | `1` lot (`₹4,000–₹5,500/lot` re-checked at order trigger; `₹1,500–₹2,500` if `IS_EXPIRY_DAY=TRUE`)<br>`SENSEX=20` (Dec 2026) / `25` (`>= 2027-01-01`), `NIFTY=65` (`MIN_DTE=2`) | **09:15–09:30** Observe & hydrate `3m` *(PDH/PDL spot-structure bias)*<br>**09:30–11:00** Entry (`Option VWAP` + `9/21 EMA` + `Close > Open` + `1.3x` Vol)<br>**11:00–13:30** Midday (`0.95x` Vol; `OPTIONS_ENABLE_MIDDAY_REASSESSMENT=TRUE`)<br>**15:15** MIS square-off | Max `3` trades/day<br>Max `25%` SL cap<br>`-₹1,200` daily max loss + pre-trade 1R headroom guard | `v3_paper_trades_log.csv`<br>`logs/v3_telemetry.jsonl` (`CANDIDATE_EVALUATED` / `CANDIDATE_REJECTED`) |
| **2. Cash Equity Liquidity Sweep (V2.1)** | `engines/equity_intraday/engine.py`<br>`algo_sess0:equity` *(auto-launched whenever watchlist is non-empty)* | `<= ₹25,000` MIS notional<br>`₹400` fixed risk/trade (`<= 0.8%` SL)<br>Regime-agnostic Top 4 Sensex-30 stocks (`NSE`), `EQUITY_DIRECTION="BOTH"` | **09:15–10:15** OR observe & VWAP hydrate<br>**10:15–13:15** OR lock & bi-dir sweep/reclaim (`EQUITY_WINDOW_END=13:15`)<br>**13:30** Hard flatten / MIS square-off | Max `2` trades/day<br>`1` open position max<br>`-₹800` daily kill-switch<br>4-state dead-feed machine + verified exit | `equity_paper_trades_log.csv`<br>`logs/equity_sweep_telemetry.jsonl` |
| **3. Liquidity Sweep + VWAP** | `engines/liquidity_vwap/live_runner.py`<br>`algo_sess0:liq_vwap` *(controlled by `ENABLE_LIQUIDITY_VWAP_ENGINE`)* | Strictly `1` lot, closest-to-ATM in `₹4,000–₹5,500/lot`<br>`SENSEX=20` (Dec 2026) / `25` (`>= 2027-01-01`), `NIFTY=65` (`MIN_DTE=2`)<br>`LIQUIDITY_VWAP_PAPER_MODE=True` default | **09:15–09:30** `OPENING_COOLDOWN`<br>**09:30–11:30** Pure spot `PDH`/`PDL` sweep + reclaim<br>**09:30–13:30** 5-bar fractal marking<br>**13:30–14:45** `FSH`/`FSL` sweeps (`5` bars; `6–7` bars if pen `>= 0.05%`) + strike `Close > Option VWAP`<br>**15:15** Hard square-off | Max `3` trades/day<br>`2` full SLs or `-₹1,200` daily loss cap -> `DAILY_HALT`<br>Pre-trade 1R headroom guard (`ABORT_INSUFFICIENT_HEADROOM`)<br>`+1.5R` BE / `3.0R` target | `logs/liquidity_vwap_telemetry.jsonl` |

---

## 2. Daily Pre-Market & Launch Sequence (IST)

### Step 1: Boot OpenAlgo Gateway (`09:05 AM IST`)

Keep OpenAlgo in its own isolated `openalgo` `tmux` session so restarting `algo_sess0` never interrupts the broker feed:

```bash
date  # Verify IST system clock
tmux kill-session -t openalgo 2>/dev/null || true
tmux new-session -d -s openalgo -c ~/trading-projects/openalgo "source venv/bin/activate && python3 app.py; exec bash"
tmux attach -t openalgo
```

1. Confirm `Running on http://127.0.0.1:5000` in the pane.
2. Open `http://127.0.0.1:5000` in your browser, log in to **Fyers**, and verify **Analyze Mode** (paper) or **Live Mode** as intended.
3. Detach cleanly without stopping OpenAlgo: **`Ctrl+B`**, then **`D`**.

### Step 2: Pre-Flight Verification (Optional / After Code Edits)

```bash
cd ~/trading-projects/option-trailing-algo && source venv/bin/activate
python3 engines/liquidity_vwap/forward_test_runner.py
python3 morning_launch.py --dry-run
```

### Step 3: One-Command Morning Launch (`09:10–09:15 AM IST`)

`morning_launch.py` runs `engines/equity_intraday/screener.py` (1 batched 30-stock `multiquotes` call), pauses `1.5s`, runs `engines/options_momentum/screener.py` (strict `BSE_INDEX`/`NSE_INDEX` spot + 1 batched 12-strike `multiquotes` call), writes `daily_targets.json`, pauses `5.0s`, and launches each enabled engine in `algo_sess0` with a `2.0s` stagger (and `; exec bash` so panes never vanish on exit):

```bash
cd ~/trading-projects/option-trailing-algo && source venv/bin/activate
python3 morning_launch.py --attach
```

- **Important:** Do **not** run `morning_launch.py` again mid-day if engines are already running—it kills and recreates `algo_sess0` unless `--no-restart` or `--liq-vwap-only` is passed.

---

## 3. Standalone & Mid-Day Recovery Commands

### Standalone & Mid-Day Recovery Commands

- **Dedicated 2–15 min Internet Disconnect & Recovery Runbook:** [`docs/INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md`](./INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md)

### Add or Restart Only the 3rd Engine Without Touching Running Engines

```bash
cd ~/trading-projects/option-trailing-algo && source venv/bin/activate
python3 morning_launch.py --liq-vwap-only
```

Or add any missing windows in `algo_sess0` without killing existing ones:

```bash
python3 morning_launch.py --no-restart
```

### Run `Liquidity Sweep + VWAP` Manually with Custom Flags

```bash
# Use cached PDH/PDL (logs/pdh_pdl_cache.json) or pass explicit levels and skip 1m REST hydration:
python3 engines/liquidity_vwap/live_runner.py --auto --pdh 84286.18 --pdl 83208.33 --skip-history

# Force paper mode or select index explicitly:
python3 engines/liquidity_vwap/live_runner.py --index NIFTY --paper
```

*(Note: Before `09:20 IST` when `PDH`/`PDL` loads from `logs/pdh_pdl_cache.json` or `--pdh`/`--pdl`, or whenever a `429` cooldown is active, `live_runner.py` automatically skips `1m` REST `history()` hydration and builds bars purely from live WebSocket ticks.)*

---

## 4. Built-In Rate-Limit, Feed-Health & Risk Guardrails

- **Fyers REST Protection & Bounded Connectivity (`broker_adapter.py`):**
  - All broker REST calls share an `openalgo.api(..., timeout=8.0)` client (configurable via `OPENALGO_HTTP_TIMEOUT`), preventing the SDK's `120s` default from stalling engine loops or order reconciliation.
  - WebSocket health (`is_ws_healthy()`) checks the SDK's live `connected` and `authenticated` flags, clears stale cached state on desync, and executes single-flight reconnects + generation-tracked subscription replay.
  - Primary live quotes read zero-REST from OpenAlgo WebSocket cache.
  - On a WebSocket miss or `> 30s` stale cache (when `allow_rest=True`), `get_quote()` makes at most **1 REST `multiquotes` probe**; if that fails or returns `ltp <= 0`, it triggers a **global `60s` cooldown** (`_rate_limit_until`) during which all REST polling (`multiquotes`, `history`) pauses and engines fall back to passive WebSocket cache (plus `< 10s` stale cache for monitoring only—never for order entry).
- **WebSocket Feed Watchdog (`engines/liquidity_vwap/live_runner.py` & `engines/equity_intraday/engine.py`):**
  - **Liquidity VWAP (`FeedHealthWatchdog`):** Tracks per-symbol last valid WS tick timestamp (`30s` stale threshold during `09:15–15:30` IST), logs `[FEED STALE]` with symbol & tick age, blocks stale cache values from updating bars/levels/entries, attempts controlled resubscription + REST fallback strictly honoring the `60s` global REST cooldown, and requires fresh WS tick confirmation before resuming.
  - **Equity Intraday (`EquityFeedHealthMachine`):** Tracks per-symbol `FEED_LIVE` / `FEED_STALE` / `FEED_RECOVERING` / `FEED_DEAD` (exchange + local timestamps), rejects invalid/zero/stale ticks, blocks entries and SL/trailing calculations when non-live, and verifies both broker order status and flat net position before marking a `FAILSAFE_DEAD_FEED` exit closed.
- **Pre-Order Risk & Calendar Guards (`options_momentum` + `config.py`):**
  - **Capital Band Re-Check (`[₹4,000, ₹5,500]`):** Final entry path re-validates `latest_valid_ltp * qty` right before order submission and skips without strike substitution if out of band.
  - **Daily Loss Headroom Guard:** Requires `Remaining Headroom >= Planned Full 1R Risk` (`(Entry - Initial SL) * Qty + charges/slippage`) before submitting an option entry in both `options_momentum` (`OptionsRiskHeadroomGuard`) and `liquidity_vwap` (`ABORT_INSUFFICIENT_HEADROOM`), capping headroom at `|daily_max_loss|` even when intraday P&L is positive.
  - **Options Depth & Spread Safety:** Parses L2 `bids`/`asks` and nested `depth.buy`/`sell` with bounded on-demand depth fetch (`fetch_on_demand_depth`); `OPTIONS_ALLOW_NO_DEPTH_FALLBACK=TRUE` permits `NO_DEPTH_LTP_ONLY` progression when L2 depth is absent while preserving strict `SPREAD_TOO_WIDE` rejections when valid L2 quotes show wide spreads.
  - **Lot-Size Calendar Rollover:** `SENSEX = 20` through `2026-12-31`, auto-switching to `SENSEX = 25` for expiries `>= 2027-01-01` (`NIFTY = 65` unchanged).
- **Analyze-Mode Order Routing (`broker_adapter.py`):**
  - When OpenAlgo is in Analyze Mode (`client.analyzerstatus()`) or paper flags are active, `place_market_order()` submits `price_type="LIMIT"` with a marketable buffer (`+0.2%` `BUY`, `-0.2%` `SELL`, rounded to `0.05` ticks) from validated live `ltp`, avoiding OpenAlgo's `MARKET` quote-fetch rejections. Live Mode preserves `price_type="MARKET"`.

---

## 5. Monitoring, `tmux` Controls & EOD Audit (`03:20 PM IST`)

### Live Health Check

```bash
cd ~/trading-projects/option-trailing-algo
./status.sh
```

### `tmux` Navigation & Log Inspection

| Action | Command / Shortcut |
| :--- | :--- |
| Attach to engines session | `tmux attach -t algo_sess0` |
| Switch windows inside `tmux` | `Ctrl+B`, then `0` (`options`), `1` (`equity`), `2` (`liq_vwap`), or `n` |
| Detach safely (leave running) | `Ctrl+B`, then `D` |
| Inspect pane logs without attaching | `tmux capture-pane -pt algo_sess0:options -S -60` |
| Stop a single window cleanly | Attach, switch to window, press `Ctrl+C` |

### End-of-Day Collection & Audit (`03:20 PM IST`)

Run the read-only EOD evidence collector **after** all three engines have completed their EOD handovers and **before** killing `algo_sess0` (so `tmux` scrollback can be captured cleanly):

```bash
cd ~/trading-projects/option-trailing-algo
./collect_eod.sh
```

What `./collect_eod.sh` generates:
- **Immutable archive:** `logs/eod_archive/<YYYY-MM-DD>/` (complete evidence files + `manifest.json` + `broker_snapshot.json` + `SHA256SUMS`)
- **Convenience AI input bundle:** `logs/today_eod_raw.txt`
- **429-safe broker probe:** Sequential one-shot read-only OpenAlgo check respecting `logs/rest_rate_limit_lock.json` (marks `NOT_VERIFIED` if cooldown is active rather than guessing flat).

Verify archive hashes and quick CSV/telemetry inspection:

```bash
(cd logs/eod_archive/$(date +%Y-%m-%d) && sha256sum -c SHA256SUMS)
cat v3_paper_trades_log.csv
cat equity_paper_trades_log.csv
tail -n 30 logs/liquidity_vwap_telemetry.jsonl logs/equity_sweep_telemetry.jsonl logs/v3_telemetry.jsonl
```

1. Confirm `broker_snapshot.json` / OpenAlgo (`http://127.0.0.1:5000`) shows `VERIFIED_FLAT` (`0` open positions, `0` open orders).
2. Generate the four daily EOD validation reports using [`docs/EOD_AI_REPORT_GENERATION_PROMPT.md`](./EOD_AI_REPORT_GENERATION_PROMPT.md) alongside `logs/today_eod_raw.txt` and `logs/eod_archive/<YYYY-MM-DD>/`.
3. Reconcile fills, stop-losses, breakeven triggers, feed-health availability, and daily kill-switch adherence across all three engines.
4. Stop `algo_sess0` only after audit and broker flatness confirmation (`tmux kill-session -t algo_sess0`), leaving or stopping `openalgo` as needed.
