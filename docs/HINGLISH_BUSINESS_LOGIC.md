### Core Philosophy: Teeno Engines Ka Risk-First Architecture

Retail traders ka sabse bada nuksan **morning noise (09:15–09:30 / 10:15 AM)** mein jaldi entry lene, **over-sized/stale-data entries**, aur **bade losses ko hold karne** se hota hai. `option-trailing-algo` (`feat/eod-hardening-and-strategy-v2`) ke teeno engines is problem ko discipline rules se solve karte hain:

1. **Confirmed Structure + Volume + Option VWAP:** Bina confirmation candle close aur liquidity/volume alignment ke koi entry nahi milti.
2. **Strict Capital Band & Pre-Trade Risk Headroom (`₹4,000–₹5,500/lot` & `-₹1,200` / `-₹800` Cap):** Order submit karne se pehle hi live capital band aur remaining daily loss headroom verify hota hai.
3. **Feed-Health & Broker Verification:** Stale ya dead WebSocket ticks par entries, SL, aur trailing calculations block ho jaate hain; failsafe exits broker order/position verification ke baad hi closed maane jaate hain.

---

### Engine 1: Options Momentum Engine V4.0 (`engines/options_momentum/engine.py`)

**Business Goal:** Fixed single-lot capital (`₹4,000 – ₹5,500` per lot) mein index ke sharp momentum move se `1.5x` se `2x` return nikalna, bina over-risk ya theta decay ke.

- **Dynamic Index Rotation & Calendar Rollover Guard (`MIN_DTE = 2`):**
  - Primary index **SENSEX** (`BFO`) hai agar nearest expiry `DTE >= 2` ho; warna engine automatically **NIFTY** (`NFO`) par rotate ho jaata hai (`DTE >= 2`).
  - **Lot-Size Calendar Rollover (`config.py` & `screener.py`):** Dec 2026 ki sabhi expiries par `SENSEX = 20` rahega, aur `>= 2027-01-01` expiries par automatically `SENSEX = 25` switch ho jaayega (`NIFTY = 65` unchanged).

- **Capital Band + Final Order-Trigger Re-Check (`₹4,000–₹5,500/lot`):**
  - Pre-market `screener.py` 12 OTM strikes scan karke `₹4,000–₹5,500/lot` (`IS_EXPIRY_DAY=TRUE` par `₹1,500–₹2,500`) aur tight spread (`<= 0.5%`) wale up to 4 strikes pick karta hai.
  - **Final Trigger Capital Cap:** Entry order submit karne se just pehle `latest_valid_ltp * qty` dubara `[₹4,000, ₹5,500]` ke andar check hota hai — agar premium spike hokar band se bahar chala gaya ho, toh trade **SKIP** hota hai (koi forced OTM strike substitution nahi hoti).

- **Entry Confluence (`09:30–13:30` IST, 3m Candle Close Par):**
  - **Strike-Chart VWAP:** `Close > Option VWAP`
  - **EMA Alignment & Anti-Chase:** `9 EMA > 21 EMA`, `Close > 9 EMA`, aur `Close <= 9 EMA * 1.08` (`+8%` max extension)
  - **Bullish Candle Body:** `Close > Open`
  - **Time-Calibrated Volume Surge:**
    - **Morning (`09:30–11:00` IST):** `Volume >= 1.3x` 20-bar Vol SMA
    - **Midday (`11:00–13:30` IST):** `Volume >= 0.95x` 20-bar Vol SMA

- **Pre-Trade Daily Loss Headroom Guard (`-₹1,200` Daily Cap):**
  - Order bhejne se just pehle calculate hota hai:
    $$\text{Remaining Headroom} = |{-1200}| - \max(0, -\text{Daily P\&L}) - \text{Open Risk} - \text{Pending Risk}$$
  - Entry tabhi allow hoti hai jab `Remaining Headroom >= Planned Full 1R Risk` (`(Entry - Initial SL) * Qty + charges/slippage`). Order reject/cancel hone par reserved risk turant release ho jaata hai; independent `-₹1,200` daily kill-switch aur max `3` trades/day guard bhi active rehte hain.

- **Risk & Profit Locking:**
  - **Initial SL:** `max(min(last_3_candles_low, 21 EMA) - 0.50, entry * 0.75)` (`25%` max SL cap).
  - **Stage 1 (`+1.5R`):** SL cost-adjusted breakeven (`entry + 0.30`) par shift hota hai.
  - **Stage 2 (`+50%` gain ya `+2.0R`):** Minimum `+25%` floor lock hota hai aur `min(prev_2_candle_low, 9 EMA - 1.50)` se trail hota hai; `+25%` ke upar `Climax Wick` protection aur `2x` (`+100%`) hard target exit bhi active rehta hai.

---

### Engine 2: NSE Cash Equity Intraday Engine V1.0 (`engines/equity_intraday/engine.py`)

**Business Goal:** Zero theta decay ke saath Top 3 heavyweight Sensex-30 stocks (`NSE` MIS) mein high-probability intraday trend pakadna.

- **Sensex-30 Scanner + Pre-10:15 ATR Exhaustion Filter (`screener.py`):**
  - Market breadth check karta hai (`|avg_move| >= 0.30%`, `spread <= 0.10%`, `LTP <= ₹5,000`, move `>= ±0.80%`).
  - **14-Day ATR Filter:** Jo stocks `10:15` IST se pehle hi **`> 1.5x` 14-day ATR** move exhaust kar chuke hain, unhe screener filter out kar deta hai (taaki over-extended stocks mein late entry na ho).

- **Strict IST Freeze Box (`10:15:00 – 11:00:00` IST):**
  - `Base High` aur `Base Low` strictly finalized 3m candles (`10:15:00 <= candle_ts < 11:00:00` `Asia/Kolkata`) se bante hain — wall-clock processing time se nahi.
  - `11:00:00` IST par Freeze Box turant **lock** ho jaata hai; late ya duplicate candles bounds mutate nahi kar saktin.
  - Post-`11:00` restart par historical bars se Freeze Box reconstruct hota hai; agar history insufficient ho (`< 10` bars), toh failure log hokar dependent entries block ho jaati hain.

- **Bi-Directional Breakout Entry (`11:00 – 13:30` IST):**
  - `11:00` IST ke baad **dono directions (`LONG` aur `SHORT`)** evaluate hoti hain:
    - **`LONG`:** `Close > Base High` **AND** `Close > Session VWAP` (`<= Base High * 1.015` chase guard)
    - **`SHORT`:** `Close < Base Low` **AND** `Close < Session VWAP` (`>= Base Low * 0.985` chase guard)
  - **Volume Confirmation:** Breakout 3m candle par **`Volume >= 1.2x` 20-bar Vol SMA** zaroori hai.

- **4-State Feed-Health & Verified Failsafe Exit:**
  - Har symbol par `FEED_LIVE`, `FEED_STALE`, `FEED_RECOVERING`, `FEED_DEAD` state machine exchange + local receive timestamp track karti hai.
  - Zero/negative/NaN/stale ticks reject hote hain; non-live feed par entries aur SL/trailing calculations block rehte hain.
  - Persistent `FEED_DEAD` par open position ko protective market exit milta hai aur **order status + broker net position (`0`)** verify hone ke baad hi trade closed mark hota hai.

- **Quantity Sizing & Trailing (`₹400` Risk / `₹25,000` Cap):**
  - Structural SL (`Base Low`/`Base High`) `0.8%` par capped; `Qty = min(₹400 // risk_per_share, ₹25,000 // Close)`.
  - `+1.5R` par Cost Breakeven, `+2.5R` par `+1R` Lock + 2-Candle Swing & `9 EMA` Trail, `+4.0R` Hard Target, `15:10` IST MIS square-off, max `2` trades/day, aur `-₹800` daily kill-switch.

---

### Engine 3: 1-Lot Liquidity Sweep + VWAP (`engines/liquidity_vwap/live_runner.py`)

**Business Goal:** Index liquidity sweeps (`PDH`/`PDL` subah aur `FSH`/`FSL` dopahar) par tight stop-loss ke saath `1:3 R:R` option buyer capture karna.

- **Pure Spot Levels + Strike-Chart Option VWAP:**
  - Index spot (`volume = 0`) par synthetic equal-weight VWAP hata diya gaya hai. Index chart par sirf pure liquidity sweep aur reclaim check hota hai:
    - `09:30–11:30` IST: `PDH` / `PDL` sweeps + reclaim across swept level.
    - `13:30–14:45` IST: `FSH` / `FSL` (09:30–13:30 ke 5-bar fractals) sweeps + reclaim across swept level.
  - Entry se pehle chosen option strike par **real volume-weighted Option VWAP (`Close > Option VWAP`)** validate hota hai.

- **Adaptive Sweep Reclaim Window:**
  - Standard sweeps par reclaim window **`5` 1m bars** hai; jab sweep penetration level se **`>= 0.05%`** zyada ho, toh reclaim window **`6–7` 1m bars** (`7` bars) tak extend ho jaati hai.

- **Strike Selection, Risk Caps & 30s Feed Watchdog:**
  - Spot ke **closest-to-ATM** option strike ko select karta hai jo **`₹4,000–₹5,500/lot`** capital band mein aaye (`1` lot strictly).
  - **`-₹1,200` Daily Loss Cap** (telemetry recovery ke saath), max `2` full SLs, max `3` trades/day, `+1.5R` breakeven, `3.0R` target, aur `15:15` IST hard square-off.
  - **WebSocket Feed Watchdog:** Active market hours (`09:15–15:30` IST) mein per-symbol tick age `>= 30s` par `[FEED STALE]` log hota hai, stale cache updates block hote hain, controlled WS resubscription + `60s`-cooldown-guarded REST fallback chalta hai, aur fresh WS tick confirm hone par hi normal processing resume hoti hai.

---

### Ek Nazar Mein Teeno Engines Ka Comparison

| Parameter | Options Momentum (V4.0) | Cash Equity (V1.0) | Liquidity Sweep + VWAP |
| :--- | :--- | :--- | :--- |
| **Instrument** | SENSEX / NIFTY (`CE` / `PE`, `MIN_DTE=2`) | Top 3 Sensex-30 Stocks (`NSE` MIS) | SENSEX / NIFTY (`CE` / `PE`, `MIN_DTE=2`) |
| **Lot / Sizing** | `1` lot (`₹4,000–₹5,500/lot`; SENSEX `20`/`25`, NIFTY `65`) | `₹400` risk/trade, `<= ₹25,000` notional | `1` lot closest-to-ATM in `₹4,000–₹5,500/lot` |
| **Direction** | `LONG` Option Premium | Bi-directional `LONG` & `SHORT` after `11:00` | `CE` (low sweep) / `PE` (high sweep) |
| **Key Filters** | Strike VWAP + `9/21 EMA` + `Close>Open` + `1.3x`/`0.95x` Vol | `10:15–11:00` IST Box + `1.2x` SMA20 + `<=1.5x` ATR14 | Pure `PDH`/`PDL`/`FSH`/`FSL` + Strike `Close > Option VWAP` |
| **Daily Kill-Switch** | `-₹1,200` cap + pre-trade 1R headroom + `3` trades | `-₹800` cap + `2` trades/day | `-₹1,200` cap + `2` full SLs + `3` trades/day |
