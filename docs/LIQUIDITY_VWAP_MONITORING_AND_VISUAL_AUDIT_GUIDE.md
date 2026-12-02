# SwingPilot – Liquidity Sweep + VWAP Monitoring & Visual Trade Audit Guide

> **Purpose:** Beginner-friendly operating guide to monitor the Liquidity Sweep + VWAP engine using Zerodha Kite charts, tmux output, telemetry logs, and a repeatable visual trade-audit process.
>
> **Engine:** `engines/liquidity_vwap/live_runner.py`  
> **tmux session/window:** `algo_sess0:liq_vwap`  
> **Telemetry (documented path):** `logs/liquidity_vwap_telemetry.jsonl`  
> **Timezone:** IST  
> **Default documented mode:** `LIQUIDITY_VWAP_PAPER_MODE=True`
>
> This guide explains monitoring and validation. It does not change the strategy or establish that any chart pattern is an entry signal.

---

## 1. Monitoring setup – four things to keep open

Use these four views during paper forward testing:

| View | Tool | What it tells you |
|---|---|---|
| 1. Underlying chart | Zerodha Kite | Price action around PDH, PDL, swing levels and VWAP |
| 2. Engine console | tmux `liq_vwap` window | What the engine is currently doing |
| 3. Telemetry log | JSONL file | Timestamped events recorded by the engine |
| 4. Trade/order record | OpenAlgo + broker order/position book | Whether an order was actually placed, filled, exited, or remains open |

**Important distinction:** A chart setup, an engine-detected setup, an order request, and an actual broker fill are four different things. Do not treat them as interchangeable.

## 2. Zerodha Kite chart setup

### 2.1 Open the correct underlying

The engine can rotate instruments according to its configured DTE rules. The supplied live audit showed both `options` and `liq_vwap` rotating to NIFTY, expiry `08DEC26`, with NIFTY lot quantity 65 and 6 DTE at that snapshot.

Therefore:
1. Read the current instrument/index from the `liq_vwap` console first.
2. Open the matching underlying in Kite (NIFTY or SENSEX as reported by the engine).
3. Do not assume it will always be NIFTY. It can change after automatic rotation.
4. Keep the actual traded option contract chart separate if the engine places an options order.

### 2.2 Suggested chart layout

| Chart | Timeframe | Purpose |
|---|---|---|
| Main underlying chart | 1-minute | Inspect sweep, reclaim and short-term price sequence |
| Context chart | 5-minute | See broader intraday structure and avoid judging one candle in isolation |
| Executed option chart (if applicable) | 1-minute | Compare option premium movement with actual entry and exit |

The engine documentation mentions 1-minute history hydration and 5-bar fractal marking. The 5-minute chart above is an **operator visual aid**, not a claim that the engine uses a 5-minute entry rule.

### 2.3 Add chart references

On the underlying chart, mark:

- **PDH:** Previous Trading Day High.
- **PDL:** Previous Trading Day Low.
- **VWAP:** Only if the chart's VWAP is calculated from a suitable volume-bearing instrument/data feed.
- **Swing High / Swing Low:** Relevant levels identified by the engine or independently confirmed from chart structure.
- **Engine event time:** Mark the timestamp of any detected sweep, reclaim, signal, order, or exit.

Use separate colours or line styles consistently in your own chart layout, and label each level clearly.

**VWAP data-source check – important:** Confirm that Kite's VWAP is available and meaningful for the exact instrument/feed you are viewing. An index spot chart may not provide the same traded-volume basis as an exchange-traded future or option. The engine's reported VWAP and Kite's displayed VWAP can differ if they use different instruments, sessions, candle sources, or reset rules. Do not assume they match. For validation, compare the engine's VWAP with a chart using the same underlying/feed basis and session definition as the engine. If that basis is unknown, record the difference rather than forcing a match.

### 2.4 Keep underlying and option charts distinct

- The **underlying chart** helps inspect where the liquidity event occurred.
- The **option premium chart** helps inspect the traded contract's premium, spread, and fill.
- Do not use an option premium's VWAP as if it were the underlying index VWAP.
- Record the exact option symbol and expiry from the engine/order record; do not guess the contract from the underlying chart.

## 3. Understand the chart events

These are visual concepts to help you inspect what happened. They are not, by themselves, permission to enter a trade.

### 3.1 PDH / PDL sweep observation

- PDH = Previous Day High.
- PDL = Previous Day Low.

On the chart, observe whether price moves beyond one of these levels and what happens next.

A level being crossed is not enough to prove a valid sweep. Record:
- the level,
- the time it was crossed,
- the extreme price beyond it,
- whether price returned across the level,
- the candle close and subsequent price behaviour.

### 3.2 Reclaim observation

A reclaim is the price returning across the level after moving beyond it.

For your visual notes:
- A move below PDL followed by a move back above PDL may be a bullish reclaim candidate.
- A move above PDH followed by a move back below PDH may be a bearish reclaim candidate.

Confirm the engine's exact reclaim definition in source code (for example, whether it uses a tick, candle close, buffer, or another condition). Do not assume the visual description is identical to the programmed rule.

### 3.3 Fractal swing levels

The live audit reported four marked fractal swings, with identifiers such as `FSL_0930` and `FSH_0952`.

Use the engine's logged swing identifiers and prices to mark the corresponding levels on Kite. Do not invent missing swing prices or infer an identifier's exact meaning beyond the source convention.

### 3.4 VWAP context

At the supplied 10:14 snapshot:
- NIFTY price: `25,604.60`
- Engine VWAP: `25,682.50`

The reported price was below the reported VWAP at that moment. This is a market-context observation, not a short-entry instruction. Record whether price remains below, crosses, retests, or reclaims VWAP, and compare that sequence with the engine's own conditions.

## 4. Terminal and telemetry monitoring

### 4.1 Attach to the engine window

```bash
cd ~/trading-projects/option-trailing-algo
tmux attach -t algo_sess0
```

Inside tmux, press `Ctrl+B`, then `2` to switch to the Liquidity VWAP window (if window numbering is unchanged).

Detach safely with `Ctrl+B`, then `D`. Detaching does not stop the engine.

### 4.2 Watch new telemetry records

Open a separate terminal:

```bash
cd ~/trading-projects/option-trailing-algo
tail -f logs/liquidity_vwap_telemetry.jsonl
```

Stop only this `tail` display with `Ctrl+C`. This does not stop the engine when run in a separate terminal.

To inspect the most recent records without continuous follow:

```bash
tail -n 50 logs/liquidity_vwap_telemetry.jsonl
```

The exact event names and JSON keys depend on the current code version. Read the actual records; do not assume a particular schema or that every event type is emitted.

### 4.3 Check engine health

```bash
./status.sh
```

Also inspect the window output if a status is unclear:

```bash
tmux capture-pane -pt algo_sess0:liq_vwap -S -80
```

### 4.4 Verify actual orders separately

Check OpenAlgo and the broker's order book / positions:
- Was an order request submitted?
- Was it accepted or rejected?
- Was it fully filled, partially filled, or left pending?
- What is the actual average fill price and quantity?
- Is any open position or pending order still present?

A telemetry signal is not proof of an executed trade. The broker/order book is the execution source of truth.

## 5. Live monitoring workflow

### Before the session

1. Start and verify OpenAlgo.
2. Confirm the intended Analyze/Paper mode.
3. Start engines through the normal master launcher.
4. Confirm `liq_vwap` is present in `algo_sess0`.
5. Read the current index, expiry/DTE and quantity from the engine output.
6. Open the matching underlying chart in Kite.
7. Mark the engine-reported PDH and PDL.
8. Confirm the VWAP comparison uses a compatible instrument/feed/session basis.
9. Start the telemetry tail in a separate terminal if you want continuous event visibility.

### During the session

| What to monitor | Where | What to record |
|---|---|---|
| Current index and rotation | Engine console | Instrument, expiry, DTE, lot quantity |
| PDH / PDL | Console + Kite | Engine level and chart level |
| Fractal swings | Console/telemetry + Kite | Swing ID, price, timestamp |
| Current price and VWAP | Console + Kite | Both values and any difference |
| Sweep / reclaim events | Console + telemetry + chart | Event time, level, extreme, reclaim evidence |
| Signal / entry decision | Console + telemetry | Exact decision and reason, as logged |
| Order status | OpenAlgo + broker | Order ID, status, filled quantity, average price |
| Exit / P&L | OpenAlgo + broker + logs | Exit reason, fill, realized result |

Do not repeatedly restart an engine because it is scanning or waiting. A no-trade period can be normal when no valid setup occurs.

### End of day

1. Check the engine's configured square-off behaviour and its logs.
2. Verify zero open positions and no unintended pending orders in OpenAlgo and the broker.
3. Reconcile signals, order requests, fills, exits and P&L.
4. Save chart screenshots for any signal/trade you want to review.
5. Stop `algo_sess0` only after the position/order audit is complete.

**Stopping a tmux process does not close a broker position.** Always verify the broker-side position book first.

## 6. Visual trade audit – record every candidate and every actual trade

Use one audit row for each candidate signal. If a candidate becomes an actual trade, complete the execution and exit fields too. If the engine rejects or skips it, record the reason.

### 6.1 Visual audit template

| Field | What to enter |
|---|---|
| Date | Trading date |
| Engine run ID / version | Run identifier and code commit/version, if available |
| Instrument | NIFTY / SENSEX as shown by engine |
| Expiry / DTE | Exact expiry and DTE reported |
| Underlying chart symbol | Exact Kite symbol |
| Option contract | Exact contract only if an order was generated |
| Event timestamp | Time shown in engine/telemetry |
| Event type | Sweep candidate / reclaim / signal / skipped / order / exit, using actual log wording |
| Liquidity reference | PDH / PDL / swing ID |
| Reference level | Exact price |
| Sweep extreme | Exact high/low beyond the reference |
| Reclaim evidence | Time, candle close/price and whether the level was regained |
| Engine VWAP | Value reported by engine |
| Kite VWAP | Value shown on comparable chart, or `N/A` with reason |
| Engine decision | Exact logged decision |
| Skip/reject reason | Exact logged reason, if any |
| Planned entry / SL / target | Values from engine plan, if logged |
| Order ID / status | From OpenAlgo/broker |
| Actual entry | Average fill price and filled quantity |
| Actual exit | Average exit price and quantity |
| Exit reason | SL / target / square-off / manual / other actual reason |
| Gross / net P&L | From broker/trade record, accounting for charges separately |
| Chart evidence | Screenshot filename or folder reference |
| Reviewer notes | Whether chart and engine behaviour agreed |

### 6.2 Screenshot naming convention

Use a consistent filename, for example:

```text
YYYY-MM-DD_NIFTY_LIQVWAP_<event-time>_<event-type>.png
```

Examples:
```text
2026-12-02_NIFTY_LIQVWAP_1035_SWEEP.png
2026-12-02_NIFTY_LIQVWAP_1040_RECLAIM.png
2026-12-02_NIFTY_LIQVWAP_1042_ENTRY.png
2026-12-02_NIFTY_LIQVWAP_1115_EXIT.png
```

Use the actual event time and type. Do not create an ENTRY screenshot if no order was placed.

### 6.3 Suggested screenshot contents

For each important candidate/trade, include:
- instrument and timeframe visible,
- date/time axis visible,
- PDH/PDL and swing levels labelled,
- VWAP visible if valid for that chart,
- sweep extreme and reclaim candle marked,
- entry and exit markers if an actual fill occurred.

Avoid cropping out the price scale or time axis; those are needed for later verification.

## 7. How to compare engine logic with the chart

For every candidate, ask these questions in order:

1. **Was the correct instrument selected?** Does Kite show the same underlying as the engine?
2. **Were the reference levels correct?** Do PDH/PDL and swing prices agree with the engine's source data?
3. **Did the event happen at the logged time?** Compare chart timestamp and telemetry timestamp.
4. **Did price actually sweep the level?** Record the extreme beyond the reference.
5. **Did the required reclaim occur?** Apply the exact programmed reclaim rule, not a guessed visual rule.
6. **Did VWAP data match?** Compare like-for-like instrument, session and candle source.
7. **Did the engine make the expected decision?** Check the actual logged reason.
8. **Was an order submitted and filled?** Verify independently in OpenAlgo and broker records.
9. **Were exits and P&L correct?** Reconcile fills and quantities, not just chart markers.

Classify the review:
- `MATCH`: chart evidence and engine decision agree with the programmed rule.
- `MISMATCH`: chart evidence appears inconsistent with the programmed rule; investigate.
- `DATA ISSUE`: missing/stale feed, wrong symbol, invalid level, or VWAP basis mismatch.
- `NOT ENOUGH EVIDENCE`: screenshot/log data is incomplete.
- `NO SETUP`: no valid candidate occurred.

These are suggested audit labels for the human review sheet; they are not necessarily engine log states.

## 8. Common monitoring problems

### Kite VWAP does not match engine VWAP
Check the exact instrument, volume source, session reset, timeframe and candle data source. Record both values. Do not change engine parameters just to make the numbers match.

### Engine says scanning but no trade appears
Check the configured entry window, current instrument, valid data, daily caps, cooldown/halt state and actual setup conditions. Scanning without a valid setup can be normal.

### PDH / PDL on chart differs from engine
Check whether both use the same exchange, instrument, previous trading session and data source. Check holiday/short-session handling and cached PDH/PDL timestamp. Do not overwrite levels without understanding the source.

### Fractal swing is visible in console but hard to locate on chart
Use the logged swing ID, exact price and timestamp. Inspect the matching 1-minute candles. Do not infer a price from the ID alone.

### Telemetry file is not updating
Check that the correct engine process is running, the configured log path is correct, and whether the event being expected is actually emitted by the current code. An unchanged file does not by itself prove the engine is stopped.

### HTTP 429 / feed pause
The supplied runbook documents a global 60-second REST cooldown and passive WebSocket monitoring. Avoid repeated REST requests and blind restarts. Wait for fresh ticks; do not enter using stale or zero LTP.

### Duplicate engine process suspected
Inspect tmux windows and running processes before launching a manual runner. Do not start a second `live_runner.py` while the launcher-managed instance may still be active.

### Open position remains at square-off
Stop new entries, verify broker and OpenAlgo positions/orders, reconcile partial fills and pending orders, and follow the configured emergency procedure. Killing tmux is not a position-closing action.

---

## 9. Recommended daily operator checklist

### Before market
- [ ] OpenAlgo is running and broker login is valid.
- [ ] Analyze/Paper mode is verified in OpenAlgo.
- [ ] Liquidity engine is enabled and present in `algo_sess0`.
- [ ] Current underlying, expiry, DTE and quantity are recorded.
- [ ] Kite chart matches the engine's current underlying.
- [ ] PDH and PDL are marked and cross-checked.
- [ ] VWAP basis has been checked for comparability.
- [ ] Telemetry monitoring is ready.

### During market
- [ ] Engine console is healthy.
- [ ] Current price, VWAP and swing levels are monitored.
- [ ] Candidate events are timestamped.
- [ ] Chart screenshots are saved for material events.
- [ ] Signals are distinguished from actual orders and fills.
- [ ] No duplicate process has been started.
- [ ] Stale/zero quotes are not used for entry.

### After market
- [ ] All candidate signals reviewed.
- [ ] Actual orders and fills reconciled with broker records.
- [ ] Exit reasons and P&L reconciled.
- [ ] Zero open positions and no unintended pending orders confirmed.
- [ ] Screenshots and audit notes saved.
- [ ] Engine session stopped only after the audit.

## 10. Important implementation boundary – what must be checked in source code

The supplied launch cheatsheet confirms the runner path, telemetry path, 1-minute history hydration, 5-bar fractal marking, PDH/PDL handling, paper-mode default, DTE rotation and documented risk controls. It does **not** define every telemetry JSON field, exact sweep/reclaim formula, exact VWAP calculation basis, or every chart annotation.

Before building automatic chart overlays or a parser/dashboard, inspect the current code for:
- exact telemetry event names and JSON keys,
- PDH/PDL source and session calculation,
- fractal swing price/time fields,
- exact sweep and reclaim conditions,
- VWAP instrument/feed/session basis,
- order symbol/expiry selection,
- planned entry, stop, target and exit event fields.

Do not invent JSON keys or assume an event name. Build any automation against the actual current source and sample log records.

---

## 11. Beginner's quick routine

1. Open Kite and display the underlying selected by the engine.
2. Use the 1-minute chart for event inspection and 5-minute chart for context.
3. Mark engine PDH, PDL and swing levels.
4. Compare VWAP only when both sources use a comparable data basis.
5. Watch the `liq_vwap` tmux window and telemetry.
6. When an event appears, note its time and capture the chart.
7. Verify any order in OpenAlgo and the broker order book.
8. At end of day, reconcile fills, exits and positions before stopping the engine.

> **Final reminder:** This is a monitoring and paper-audit guide, not a new trading strategy or a guarantee of profitable execution. Keep paper mode enabled until the complete signal-to-order-to-exit workflow has been validated against source code and broker records.
