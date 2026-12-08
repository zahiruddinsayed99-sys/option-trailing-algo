# SwingPilot – Lightweight Functional Specification (FS)

**Scope:** Trading rules, windows, instruments, and risk limits across all active engines (and approved roadmap).  
**Last Verified Against Code:** 2026-12-08 (`dev` @ `8c375b5` — Round 7 Post-Market BA Fixes merged)  
**Update Rule:** Edit this file **only** when strategy rules, session windows, instrument selection, or risk limits change.

---

## 1. Engine Portfolio Map

| Engine | Package | Market & Instrument | Direction | Status |
|---|---|---|---|---|
| **Options Momentum V4.0** | `engines/options_momentum/` | `SENSEX` (`BFO`) / `NIFTY` (`NFO`) index options (1 lot) | Spot-structure / screener-selected `CE` or `PE` (`OPTIONS_ENABLE_MIDDAY_REASSESSMENT=True`) | Active (Paper/Analyze) |
| **Liquidity Sweep + VWAP** | `engines/liquidity_vwap/` | `SENSEX` (`BFO`) / `NIFTY` (`NFO`) index options (1 lot) | Both `CE` (`PDL`/`FSL`) & `PE` (`PDH`/`FSH`) | Active (Paper; Phase 2 & Round 7 fixes merged) |
| **Cash Equity Sweep V2.1** | `engines/equity_intraday/` | Top-4 `SENSEX-30` NSE cash equities (MIS) | Both `LONG` & `SHORT` | Live Paper Forward Test (Days 1–5) |
| **Stock Options Sweep** *(Planned)* | `engines/stock_liq_vwap/` | Individual NSE `OPTSTK` F&O stocks (`INFY`, etc.) | Both `CE` & `PE` | Proposed Master Phase 3 (Pending Phase 2) |

---

## 2. Instrument & Expiry Selection Rules

1. **Index Rotation (`MIN_DTE >= 2`):** `SENSEX` (`BFO`) is primary if nearest expiry DTE `>= 2`; otherwise rotates to `NIFTY` (`NFO`) (`config.py`, `options_momentum/screener.py`, `liquidity_vwap/engine.py`).
2. **Calendar Lot-Size Rollover (`config.py:get_lot_size`):** `NIFTY = 65`; `SENSEX = 20` for Dec 2026 expiries and automatically `25` for expiries `>= 2027-01-01`.
3. **Options Capital Band (`config.py`):** Non-expiry `₹4,000–₹5,500/lot`; expiry day (`IS_EXPIRY_DAY=TRUE`) `₹1,500–₹2,500/lot`.
4. **Cash Equity Screener (`equity_intraday/screener.py`):** Regime-agnostic Top-4 from `SENSEX-30` filtered by `LTP <= ₹5,000`, `|gap| <= 1.50%`, valid depth, and liquidity score; caches ATR & `PDH`/`PDL` on disk.

---

## 3. Strategy Rules & Windows (Side-by-Side)

| Rule | `options_momentum` | `liquidity_vwap` (`liq_vwap`) | `equity_intraday` (V2.1) |
|---|---|---|---|
| **Candle Timeframe** | `3m` | `1m` | `3m` |
| **Observe / Cooldown** | `09:15–09:30` IST | `09:15–09:30` IST cooldown; `11:30–13:30` mark `FSH`/`FSL` only | `09:15–10:15` IST (`ORH`/`ORL` locked at `10:15`) |
| **Active Entry Window** | `09:30–13:30` IST | `09:30–11:30` (`PDH`/`PDL`); `13:30–14:45` (`FSH`/`FSL`) | `10:15–13:15` IST (pending `LIMIT` cancelled at `13:15`) |
| **Hard Square-Off** | `15:15` IST | `15:15` IST | `13:30` IST |
| **Entry Setup** | Spot-structure bias (`PDH`/`PDL` break > sideways breadth tie-break) + midday reassessment (`10:00`/`10:30`/`11:30`/`12:30` IST); option close > Session VWAP & `9 EMA > 21 EMA`, bullish candle, `Vol >= 1.3x` SMA20 (`0.95x` `11:00–13:30`), `<= +8%` above `9 EMA`, valid L2 spread `<= 0.5%` (or `NO_DEPTH_LTP_ONLY` fallback), fresh LTP in capital band | Spot sweeps level by `[min_pts, max_pts]` (`NIFTY 5–45`, `SENSEX 15–130`), reclaims in `5` bars (`7` if `>= 0.05%` deep) via 2-bar engulf, strike in capital band, `opt_close > opt_vwap`, `opt_risk/ltp <= 25%` | Sweeps Tier 1/2/3 (`0.10%–0.60%`) & reclaims on Bar `0..4` (`Vol >= 1.0x` SMA20, `Index RS >= 0`, spread `<= 0.10%`, target room `>= 1.5R`, not MSS-invalidated). Extended bars use midpoint `LIMIT` (`2`-bar TTL) |
| **Initial Stop-Loss** | Structural 3-bar low (`-0.50`) capped at `25%` of entry | `max(idx_risk, 5.0) * 0.5` (`idx_risk` from `sweep_extreme ± buffer`) | `sweep_extreme ∓ ₹0.05` (tick-rounded) |
| **Trailing & Target** | `+1.5R`: BE (`entry + 0.30`); `+2.0R`/`+50%`: `+25%` floor + 2-bar/9-EMA trail + climax wick; `2x` target | `+1.5R`: BE (`option_entry`); `3.0R` target | `+1.0R`: cost-adjusted BE (`entry ± 0.12%`); `>= +1.5R`: climactic exhaustion (`>= 2.5x` vol at Tier-1) or tighter of `9 EMA` vs prior swing |
| **Daily Risk Caps** | `3` trades/day, `-₹1,200` daily loss cap (`₹55` est. charges/trade), `OptionsRiskHeadroomGuard` | `3` trades/day, `2` full SLs, `-₹1,200` daily loss cap (`ABORT_INSUFFICIENT_HEADROOM` pre-trade 1R guard) | `2` trades/day, `₹400` risk/trade (`0.12%` cost buffer), `₹25,000` notional, `-₹800` daily cap |

---

## 4. Non-Negotiable Safety & Governance Invariants

1. **Paper / Analyze Only for Phase 1 Equity & Unapproved Engines:** `equity_intraday` aborts if `MODE == "LIVE"` or OpenAlgo `analyze_mode=False`.
2. **Daily Loss Headroom Never Expands on Profit:** Intraday gains do **not** increase `remaining_headroom` beyond `|daily_max_loss|`.
3. **Zero Synthetic Spot VWAP:** Index `liquidity_vwap` keeps `spot_vwap = None` when spot `volume <= 0`.
4. **Distinct Risk Model for Future `stock_liq_vwap` (Phase 3):** Enforces absolute `₹500/trade` max planned risk (including actual contract brokerage, statutory taxes, and slippage)—if 1 lot exceeds `₹500`, reject the trade.

---

## 5. Detailed Change & BA Reference Docs

- [`docs/SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md`](./SWINGPILOT_LIQUIDITY_SWEEP_BA_SPEC_V1.md) — BA V1.0 specification baseline
- [`docs/LIQ_VWAP_GAP_ANALYSIS_REPORT.md`](./LIQ_VWAP_GAP_ANALYSIS_REPORT.md) — `liq_vwap` alignment audit
- [`docs/LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md`](./LIQ_VWAP_PROPOSED_IMPLEMENTATION_PLAN.md) — Phase 2/3 roadmap & BA sign-off log
