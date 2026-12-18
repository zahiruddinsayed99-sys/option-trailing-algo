# SwingPilot – Liquidity Sweep Reversal Engine
## Business Analyst Logical Specification & Implementation Alignment Baseline

**Version:** BA Specification V1.0  
**Strategy:** PDH/PDL Liquidity Sweep Reversal  
**Directions:** Bullish CE and Bearish PE  
**Target Implementation Under Review:** `liq_vwap` (`engines/liquidity_vwap/`)  
**Review Status:** Baseline Specification for Tech Specialist & BA Alignment Review (No Code Changes Authorized Yet)  
**Documented Date:** 2026-12-04

---

## 1. Business Objective

The engine should identify short-term directional reversal opportunities created when price takes liquidity above or below an important reference level and subsequently reverses.

Two trading scenarios must be supported:

### A. Bearish Reversal – PE Opportunity
- Previous Day High (PDH) / Opening Range High (ORH) / confirmed swing high gets swept.
- Price fails to sustain above the level, reclaims below it, confirms bearish market structure shift, and provides VWAP and volume confirmation.
- **Expected execution:** Buy PE.

### B. Bullish Reversal – CE Opportunity
- Previous Day Low (PDL) / Opening Range Low (ORL) / confirmed swing low gets swept.
- Price fails to sustain below the level, reclaims above it, confirms bullish market structure shift, and provides VWAP and volume confirmation.
- **Expected execution:** Buy CE.

**Core principle:** A liquidity sweep alone must never generate an entry order.

---

## 2. Market and Instrument Selection

The engine should support configurable instrument universes:
- Individual stock derivatives.
- Index derivatives, where enabled.

For individual stocks:
- Verify F&O eligibility.
- Verify instrument and expiry.
- Verify option liquidity and bid/ask spread.
- Verify available lot size and quantity.
- Avoid illiquid or unsuitable contracts.

The stock universe should be configurable rather than hardcoded.

---

## 3. Liquidity Reference Level Identification

Before detecting a sweep, the engine must calculate and maintain:

| Level | Definition |
|---|---|
| `PDH` | Previous trading session high |
| `PDL` | Previous trading session low |
| `ORH` | Opening range high |
| `ORL` | Opening range low |
| `FSH` | Confirmed fractal swing high |
| `FSL` | Confirmed fractal swing low |
| `EQL` | Equal lows |
| `EQH` | Equal highs |

### Requirements
1. Use completed candles for reference-level calculations.
2. Do not use incomplete candles to confirm a swing.
3. Define equal-high / equal-low tolerance using configurable parameters.
4. Store level creation time and source.
5. Track whether a level is fresh, swept, consumed, or invalidated.
6. Prevent repeated entries from the same consumed liquidity event.

---

## 4. Bearish Workflow – PDH Sweep to PE Entry

- **Stage B1 – Identify Active Liquidity:** Identify PDH, ORH, FSH, or EQH.
- **Stage B2 – Detect Sweep:**
  - Price trades above an active liquidity level.
  - Sweep exceeds configurable minimum distance/tolerance.
  - Capture sweep price, candle timestamp, and reference level.
- **Stage B3 – Detect Rejection:**
  - Price closes back below the swept level.
  - Reclaim must occur within a configurable number of subsequent completed candles (existing design proposal: maximum **4** subsequent signal candles).
  - If price sustains above the level, invalidate the reversal hypothesis.
- **Stage B4 – Bearish Structure Confirmation:**
  - Confirmed bearish displacement.
  - Break below the last valid protected swing low.
  - Avoid using unconfirmed future fractals.
  - Require completed-candle confirmation.
- **Stage B5 – VWAP Confirmation:**
  - Underlying price below session VWAP.
  - Preferably VWAP rejection on a retest.
  - Do not enter merely because price is temporarily below VWAP.
- **Stage B6 – Volume Confirmation:**
  - Selling participation should be measurable.
  - Compare signal-candle volume against configurable rolling volume average.
  - Define minimum volume ratio.
  - Do not use a volume spike alone as an entry signal.
- **Stage B7 – Option Validation (Before Buying PE):**
  - Verify appropriate ATM/ITM strike.
  - Verify expiry.
  - Verify premium spread.
  - Verify option volume and liquidity.
  - Verify option premium strength relative to its VWAP and EMA 9/26.
  - Require premium momentum confirmation.
  - Check whether implied volatility and premium behaviour make the trade unsuitable.
- **Stage B8 – Entry Authorization:**
  - All mandatory conditions must pass.
  - Signal output: `BEARISH_PE_ENTRY_READY`.

---

## 5. Bullish Workflow – PDL Sweep to CE Entry

- **Stage A1 – Identify Active Liquidity:** Identify PDL, ORL, FSL, or EQL.
- **Stage A2 – Detect Sweep:**
  - Price trades below an active liquidity level.
  - Sweep exceeds configurable minimum distance/tolerance.
  - Record sweep price and timestamp.
- **Stage A3 – Detect Reclaim:**
  - Price closes back above the swept level.
  - Reclaim within the configured subsequent-candle window (existing design proposal: maximum **4** subsequent signal candles).
  - If price sustains below the level, invalidate the reversal hypothesis.
- **Stage A4 – Bullish Structure Confirmation:**
  - Bullish displacement.
  - Break above the last valid protected swing high.
  - Completed-candle confirmation.
  - No look-ahead bias.
- **Stage A5 – VWAP Confirmation:**
  - Underlying price above session VWAP.
  - Preferably VWAP reclaim and successful retest.
  - Avoid chasing an already extended move.
- **Stage A6 – Volume Confirmation:**
  - Buying participation must be measurable.
  - Compare signal volume with rolling average.
  - Require configurable minimum participation.
- **Stage A7 – Option Validation (Before Buying CE):**
  - Verify ATM/ITM strike.
  - Verify expiry.
  - Check bid/ask spread and available liquidity.
  - Check premium VWAP.
  - Check EMA 9/26 alignment.
  - Check option volume and premium momentum.
  - Reject unsuitable contracts.
- **Stage A8 – Entry Authorization:**
  - All mandatory conditions must pass.
  - Signal output: `BULLISH_CE_ENTRY_READY`.

---

## 6. Common Execution and Risk Management

Both directional workflows must use the same risk-control infrastructure.

### Position Sizing
- Maximum planned risk per trade: **₹500**.
- Formula: `Risk per lot = (Entry premium - Stop-loss premium) * Lot quantity`.
- For actual risk calculations, include estimated transaction costs, slippage, and execution buffer.
- Quantity must be calculated only after verifying the stop distance and available capital.
- If the minimum tradable lot exceeds the risk limit, reject the trade.

### Initial Stop-Loss
- Derive underlying invalidation from the confirmed sweep/reversal structure.
- Translate to an appropriate option premium stop.
- Include a configurable execution buffer.
- Verify protective exit order placement.

### Target Management (Existing Paper Policy to Verify)
- Target: **3R**.
- At **+1.5R**: Move stop to breakeven, subject to execution-cost protection.
- Maximum **3 trades per day**.
- Halt new entries after **2 full stop-losses**.
- Hard square-off: **15:15 IST**.
- *Note:* Existing settings should not be silently changed during review.

### Additional Controls
- Prevent duplicate orders.
- Handle partial fills.
- Reconcile broker position against internal position.
- Verify protective exits after order execution.
- Recover safely after application restart.
- Handle feed interruptions and stale prices.
- Never assume an exit order has executed merely because it was submitted.

---

## 7. State Machine Requirements

Verify coverage of the following logical lifecycle states:
1. `LEVEL_ACTIVE`
2. `SWEEP_DETECTED`
3. `RECLAIM_ARMED`
4. `RECLAIM_CONFIRMED`
5. `ENTRY_READY`
6. `ORDER_PENDING`
7. `POSITION_OPEN`
8. `POSITION_MANAGING`
9. `POSITION_CLOSED`
10. `LEVEL_CONSUMED`

Additional terminal states:
- `LEVEL_EXPIRED`
- `SETUP_INVALIDATED`
- `FEED_UNHEALTHY`
- `TIME_EXIT`
- `DAILY_HALT`
- `ORDER_REJECTED`

Bullish and bearish paths must share the lifecycle while retaining separate directional validation.

---

## 8. Session and Timing Requirements

The engine should support configurable:
- Opening cooldown.
- Early-session liquidity monitoring.
- Afternoon liquidity monitoring.
- Entry cutoff.
- Hard square-off.

**Scope distinction:**
- Currently documented `liq_vwap` focuses on afternoon index sweeps (`13:30–14:45`) and morning index `PDH`/`PDL` (`09:30–11:30`).
- An `INFY`-type early-session individual-stock sweep requires determining whether individual-stock F&O options belong as a configuration extension or a separate module after reviewing existing test evidence.

---

## 9. Telemetry and Audit Requirements

Minimum auditable telemetry fields for every detected opportunity (accepted or rejected):
- Timestamp and timezone
- Instrument and contract
- Direction
- Liquidity level type and price
- Sweep price
- Reclaim timestamp and price
- Structure-break confirmation
- VWAP value and price relationship
- Volume ratio
- Option strike and expiry
- Option premium and spread
- Entry decision
- Rejection reason (exact gate failed)
- Order ID and execution status
- Initial SL and target
- Trailing changes
- Exit reason
- Realised P&L
- Feed-health status

---

## 10. Mandatory Acceptance Tests

| Test | Scenario | Expected Outcome |
|---|---|---|
| `T01` | PDH sweep + bearish reclaim + structure break | PE candidate |
| `T02` | PDL sweep + bullish reclaim + structure break | CE candidate |
| `T03` | PDH sweep without reclaim | No trade |
| `T04` | PDL sweep without reclaim | No trade |
| `T05` | Reclaim without structure break | No trade |
| `T06` | Structure break without VWAP confirmation | No trade |
| `T07` | Underlying bearish but PE premium weak | No trade |
| `T08` | Underlying bullish but CE premium weak | No trade |
| `T09` | Stale market feed | No new entry |
| `T10` | Duplicate sweep event | No duplicate entry |
| `T11` | Partial entry fill | Correct quantity reconciliation |
| `T12` | Protective SL placement failure | Emergency protection workflow |
| `T13` | Restart with open position | Correct recovery and reconciliation |
| `T14` | Daily loss/trade limit reached | Halt new entries |
| `T15` | `15:15` square-off | All positions handled according to policy |
| `T16` | PDH/PDL level already consumed | No repeated signal |
| `T17` | Sweep and reclaim after allowed window | Invalidate setup |
| `T18` | Bullish and bearish signals conflict | No ambiguous entry |

---

## 11. Performance Evaluation Metrics

Measure separately (not only total P&L):
- Bullish CE setup win rate vs. Bearish PE setup win rate
- `PDH` vs. `PDL` performance
- `ORH` vs. `ORL` performance
- Early vs. afternoon session performance
- Average R per trade and maximum drawdown
- Slippage and transaction costs
- False sweep frequency, missed valid setups, rejected setup accuracy
- Feed-related failures

---

## 12. BA Review Clarifications (2026-12-04)

Following the initial BA alignment review of `liq_vwap`:
1. **Engine Separation:** Existing `liq_vwap` (`engines/liquidity_vwap/`) remains dedicated to `SENSEX`/`NIFTY` index liquidity reversals. Individual-stock options (`INFY`-type early-session workflows) will be built as a separate `stock_liq_vwap` engine sharing common execution, risk, and telemetry layers.
2. **Risk-Model Boundary:** The `₹500` maximum planned risk per trade applies strictly to the new individual-stock options engine (`stock_liq_vwap`); if 1 lot's calculated stop-loss risk exceeds `₹500`, the trade must be rejected without silently raising the limit. Existing `liq_vwap` retains its `₹1,200` daily loss cap / fixed 1-lot index policy unless explicitly revised after paper-test review.

---

## 13. Related Documents

- Gap Analysis: [`docs/LIQ_VWAP_GAP_ANALYSIS_REPORT.md`](./LIQ_VWAP_GAP_ANALYSIS_REPORT.md)
- Proposed Implementation & Forward-Test Plan: [`docs/LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md`](./LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md)
