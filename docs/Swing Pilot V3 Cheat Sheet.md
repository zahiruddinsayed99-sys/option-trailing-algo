### 1. SwingPilot V3.0 — Trader's Cheat Sheet (Live Decision Rules)

| Check | Green (Proceed) | Amber / Red (Wait or Skip) |
| --- | --- | --- |
| **Header Buyer Regime** | `FAVORABLE` (Score `>= 70–100`), VIX `13–18` (routing `<= 16`), DTE `>= 2` (Index) | `SELECTIVE` / `AVOID`, ya `OpenAlgo 429 cooldown active` banner |
| **Freshness Gate** | Green dot + **`FRESH`** badge (`age <= 10s`) | Amber **`STALE`** / Red **`MISSING`** ya **`STALE_BLOCKED`** banner (koi entry nahi) |
| **Greeks & IV** | Delta `~0.40–0.65` (ATM / near-ATM), IV reasonable (`~10–25%`), Theta/hr manageable | Deep OTM (`Δ < 0.25`) ya high Theta decay with flat spot |
| **Direction Lock & HTF** | `CE` ya `PE` **`LOCKED`** (emerald glow) + **`15m HTF Aligned`** | `NO LOCK` ya `15m HTF Unaligned` (false bounce ka risk) |
| **Auto S/R & Levels** | Spot `PDH/PDL` aur `15m ORH/ORL` se clear room rakhe | Spot immediate resistance (`PDH/ORH`) ya support (`PDL/ORL`) ke bilkul paas |
| **Dual Targets** | **Intraday:** `+1R` (BE lock), `+2R`, `+3R` | **Short-Term (1–3d):** Sirf jab **`DTE >= 5`** aur **`IVP < 45%`** ho (warna `OFF`) |

**Execution Sequence (15-Second Routine):**

1. Header mein `OpenAlgo: UP (RO)` + `Buyer: FAVORABLE` dekhein.
2. `Find Strikes (Batch 0)` (Indices) ya `Next 2 Stocks` dabayein (429 bachane ke liye clicks ke beech `15–20s` gap rakhein).
3. `<= ₹6,000` tier ke andar green **`FRESH`** dot aur `Δ ~0.35–0.55` wala strike click karein.
4. Column 2 mein `LOCKED` side, `IV %`, `15m HTF`, aur `Swing Invalidation` check karein.
5. Column 3 mein `STALE_BLOCKED` na ho toh **`Copy Trade Plan`** se plan copy karein.

---

### 2. SwingPilot V3.0 — Developer's Cheat Sheet

| Component | Path / Command | Key Responsibility |
| --- | --- | --- |
| **Freshness Gate** | `web_app/backend/services/freshness.py` | `FRESH` / `STALE` / `MISSING`, `MAX_QUOTE_AGE_SEC = 10.0`, `MAX_BAR_AGE_SEC = 300.0` |
| **Greeks & IVP** | `web_app/backend/services/greeks.py` | Stdlib `math.erf` Black-Scholes (`delta`, `gamma`, `theta_per_day`, `theta_per_hour`, `vega`, `iv`, `compute_ivp`) |
| **HTF & S/R Levels** | `web_app/backend/services/levels_htf.py` | `PDH/PDL`, `15m ORH/ORL`, `15m` alignment (`ema9`, `ema21`, `vwap`, `rsi14`, `atr14`), swing invalidation |
| **Two-Tier Regime** | `web_app/backend/services/regime.py` | `score_index_buyer_regime()` (0–100) + independent `score_stock_buyer_setup()` |
| **Targets & Friction** | `web_app/backend/services/risk_math.py` | `build_dual_horizon_targets()`, `EST_ROUNDTRIP_CHARGES_RS = 60.0` |
| **Screener / Setup Routers** | `web_app/backend/routers/screener.py`, `setup.py` | Cached `3m`/`15m`/`Daily` bars, `enrich_inspect_with_v3()`, `STALE_BLOCKED` override |
| **Frontend V3.0** | `web_app/frontend/src/app/` | `cockpit.models.ts`, `cockpit.store.ts`, `app.component.{ts,html}`, `styles.css` |

**Quick Commands:**

```bash
# Start / Restart Cockpit UI
./start_copilot_ui.sh stop && ./start_copilot_ui.sh start

# Offline Tests (Backend V2 + V3)
./venv/bin/pytest tests/test_copilot_v3_offline.py tests/test_copilot_v2_offline.py -v

# Frontend Build Check
cd web_app/frontend && npm run build && cd ../..

# Live Engine Status (do not disturb algo_sess0)
./status.sh

```

---

### 3. Round 1 Live Testing Checklist (Right Now)

Ek-ek karke yeh **5 checks** `[http://127.0.0.1:4200](http://127.0.0.1:4200)` (`Ctrl+Shift+R` hard refresh ke baad) verify kar lein:

1. **Header & Fixes Verification:**
* `IV` ab `13.16%` format mein aa raha hai ya nahi (pehle `0.131563%` tha).
* Column 1 mein `FRESH` quotes par **green dot** aa raha hai ya nahi.
* Column 3 mein `+1R / +2R / +3R` **3-column grid** mein clean align hain ya nahi.


2. **Batch 0 (`SENSEX` check):**
* `Find Strikes (Batch 0)` click karke `15–20s` wait karein — check karein ki **`SENSEX` (`24-DEC-26 | DTE 6`)** ke strikes populate hote hain ya blank (`—`) rehte hain.
* `SENSEX` par `DTE = 6 (>= 5)` hai, isliye kisi bhi `SENSEX` strike par click karke dekhein ki **`Short-Term (1–3d)`** target card **`ENABLED`** hota hai ya nahi.


3. **Stock Option Check (`Next 2 Stocks`):**
* `Next 2 Stocks (Batch 1)` dabayein aur koi ek liquid stock option inspect karein — `Spread`, `OI / Δ`, `Freshness`, aur `15m HTF` check karein.


4. **Copy Trade Plan:**
* **`Copy Trade Plan`** button click karke kisi notepad mein paste karein aur confirm karein ki Entry / SL / Targets cleanly format ho rahe hain.


5. **No Regression on Live Engines:**
* `./status.sh` ya `tmux ls` check karein ki `algo_sess0` aur `openalgo` smoothly chal rahe hain.



Round 1 test karke jo bhi screenshot ya observations aayein (khaaskar **`SENSEX` DTE=6 `Short-Term` card**, **`OI`**, aur **`PDH/PDL`**), share kar dijiyega!
