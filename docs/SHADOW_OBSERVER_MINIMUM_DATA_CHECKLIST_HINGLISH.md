# Shadow Observer P1 — Minimum Data Collection Checklist (Hinglish Trader Guide)

> [!IMPORTANT]
> **Zero Math Needed:** Trader ko koi `%`, gap points, realized volatility, ratio, IV change, `ATM Strike`, ya `DTE` calculate **nahi** karna hai. Sirf raw market numbers copy-paste karein; baaki sab Shadow Observer khud calculate karega.
>
> **Important Note on Broker/Chart UI:** Niche TradingView / Fyers / NSE Website par dikhne wale exact button/tab names aapke platform version ke hisaab se thode alag ho sakte hain — *(collecting se pehle apne broker/chart UI par exact column label verify/confirm kar lein)*.
>
> **Minimum vs Complete Evidence Warning:** Agar aap sirf **Required OHLC** dete hain (`bars`, `india_vix`, `atm_iv_pct` blank chhodkar), toh system `2/5` evidence families par chalega aur result **`LIMITED_EVIDENCE`** (`Confidence: LOW`) mark hoga — yeh **full `5/5` family analysis ke barabar nahi hota**. Full `5/5` analysis ke liye step-1 & step-2 ke **Recommended (`R2, R4, R5, R6, R7`)** fields bhi bharein.

---

## Step 1: Previous Day EOD Data (`15:30 IST` ke baad collect karein)

Is step ke liye target window **`15:15–16:00 IST`** hai (best time: market close `15:30:00 IST`).

| Order | Field Name (`CSV/JSON`) | Classifier Usage | Kahan se milega *(UI confirm karein)* | Kya copy-paste karna hai | Agar missing ho toh |
|---|---|---|---|---|---|
| 1 | `instrument` | **Required** (Scope) | Fixed | `NIFTY` (ya `SENSEX`) | Validation fail |
| 2 | `trading_date` | **Required** (Calendar) | Market date | `YYYY-MM-DD` (e.g. `2026-12-07`) | Validation fail (`INVALID_DATE`) |
| 3 | `source_timestamp_ist` | **Required** (Freshness) | Snapshot time | `15:30:00` (ya ISO `+05:30`) | Validation fail (`MISSING_TIMESTAMP`) |
| 4 | `index_open` | **Required** *(OHLC check only)* | **NIFTY 50 Spot** Daily candle Open | Day **Open** | Validation fail (`INVALID_EOD_DATA`) |
| 5 | `index_high` | **Required** (`R1`) | **NIFTY 50 Spot** Daily candle High | Day **High** | Validation fail (`INVALID_EOD_DATA`) |
| 6 | `index_low` | **Required** (`R1`) | **NIFTY 50 Spot** Daily candle Low | Day **Low** | Validation fail (`INVALID_EOD_DATA`) |
| 7 | `index_close` | **Required** (`R1`, `R3` gap base) | **NIFTY 50 Spot** Daily candle Close | Day **Close** | Validation fail (`INVALID_EOD_DATA`) |
| 8 | *(EOD Bars CSV)* `bars` | Optional *(Recommended: **Unlocks `R2` & `R5`**)* | TradingView / Fyers Chart $\rightarrow$ **3m ya 1m chart**, Export CSV *(export option UI par verify karein)* | `09:15` se `15:30` ke `Timestamp, Open, High, Low, Close` ($\ge 3$ bars, bina skipped bar ke) | Agar missing ho toh neeche `prior_daily_closes` dein; warna `R2` & `R5` `UNAVAILABLE` |
| 9 | `prior_daily_closes` | Optional *(Fallback: **Unlocks `R2` & `R5` if EOD bars absent**)* | Daily chart (last 3+ days) | Pichhle 3+ closes `\|` se jodein (e.g. `25850\|25920\|26000`) | Blank chhodein agar EOD bars CSV de rahe hain |
| 10 | `india_vix` | Optional *(Recommended: **Unlocks `R6` + Morning VIX surge base**)* | **INDIA VIX** Daily candle / NSE Header | Pichhle day ka India VIX close | Blank chhodein (`0` mat likhein!) — agar morning VIX bhi blank hai toh `INDIA_VIX` `UNAVAILABLE` |
| 11 | `atm_iv_pct` | Optional *(Recommended: **Unlocks `R7` + Morning IV delta base**)* | Option Chain *(Sensibull / NSE / Broker OC — UI confirm karein)* | Nearest ATM strike ka IV `%` (sirf number, jaise `14.8`) | Blank chhodein (`0` mat likhein!) — agar morning IV bhi blank hai toh `ATM_IV` `UNAVAILABLE` |
| 12 | `india_vix_prev_close` | Optional *(Context-only — `R6` isse use nahi karta)* | **INDIA VIX** 1 din pehle ka close | Usse ek din pehle ka VIX close | Blank chhodein — sirf EOD summary metadata ke liye hai |
| 13 | `expiry_date` | Optional *(Context + DTE guard only)* | Option Chain expiry dropdown | Nearest active expiry (`YYYY-MM-DD`, jaise `2026-12-10`) — **DTE auto-derive hoga** | Blank chhodein |

---

## Step 2: Next Day Morning Data (`09:20–09:30 IST` window ke andar)

> [!CAUTION]
> Morning snapshot **`09:20:00` se `09:30:00 IST`** ke beech ka hi hona chahiye (e.g. `09:28:00`), aur wall-clock freshness limit `300` seconds (`5` minutes) hai. `09:35 IST` ya `15:30 IST` ke baad normal CLI run intentionally **`STALE_DATA` $\rightarrow$ `INSUFFICIENT DATA`** fail-closed karega.

| Order | Field Name (`CSV/JSON`) | Classifier Usage | Kahan se milega *(UI confirm karein)* | Kya copy-paste karna hai | Agar missing ho toh |
|---|---|---|---|---|---|
| 1 | `instrument` | **Required** (Scope) | Fixed | `NIFTY` (EOD jaisa same) | Validation fail |
| 2 | `trading_date` | **Required** (Calendar) | Aaj ki date | `YYYY-MM-DD` (jaise `2026-12-08`) | Validation fail |
| 3 | `source_timestamp_ist` | **Required** (Freshness) | Exact minute jab data note kiya | `09:28:00` (`09:20:00`–`09:30:00` ke beech) | Validation fail (`OUTSIDE_OBSERVATION_WINDOW` / `MISSING_TIMESTAMP`) |
| 4 | `open_price` | **Required** (**Feeds `R3` gap**) | **NIFTY 50 Spot** `09:15` candle Open | Aaj ka Day **Open** | Validation fail (`INVALID_OHLCV`) |
| 5 | `morning_high` | **Required** *(OHLC check only)* | **NIFTY 50 Spot** High (`09:15` se snapshot tak) | Ab tak ka **High** | Validation fail (`INVALID_OHLCV`) |
| 6 | `morning_low` | **Required** *(OHLC check only)* | **NIFTY 50 Spot** Low (`09:15` se snapshot tak) | Ab tak ka **Low** | Validation fail (`INVALID_OHLCV`) |
| 7 | `morning_price` | **Required** *(OHLC check + `atm_strike` derivation)* | **NIFTY 50 Spot** LTP / bar close at snapshot | Exact `09:28`/`09:29` par Spot | Validation fail (`INVALID_OHLCV`) |
| 8 | *(Morning Bars CSV)* `bars` | Optional *(Recommended: **Unlocks `R4` & `R5`**)* | **NIFTY 50 Spot** 3m ya 1m chart (`09:15` se `<= source_timestamp_ist`, $\ge 3$ bars) | e.g. `3m`: `09:15`, `09:18`, `09:21`, `09:24`, `09:27` OHLC | Blank hone par `MORNING_INTRADAY_VOL` (`R4`, `R5`) `UNAVAILABLE` rahega |
| 9 | `india_vix` | Optional *(Recommended: **Unlocks `R6` & VIX surge vs EOD**)* | **INDIA VIX** current level at `09:28` | India VIX value | Blank chhodein (`0` mat likhein!) — EOD VIX fallback ya `R6` `UNAVAILABLE` |
| 10 | `atm_iv_pct` | Optional *(Recommended: **Unlocks `R7` & IV shift vs EOD**)* | Option Chain *(UI confirm karein)* at nearest ATM strike (`round(morning_price/50)*50`) | ATM IV `%` number | Blank chhodein (`0` mat likhein!) — `R7` `UNAVAILABLE` |
| 11 | `atm_ce_premium` | Optional *(Context-only — straddle display; classifier rules `R1`–`R7` use nahi karte)* | Option Chain ATM Call LTP | Nearest ATM CE premium | Blank chhodein |
| 12 | `atm_pe_premium` | Optional *(Context-only — straddle display; classifier rules `R1`–`R7` use nahi karte)* | Option Chain ATM Put LTP | Nearest ATM PE premium | Blank chhodein |
| 13 | `futures_or_option_volume` | Optional *(Context-only — no classifier rule uses volume)* | Futures / ATM option volume | Total traded volume (`>= 0`) | Blank chhodein |
| 14 | `expiry_date` | Optional *(Context + DTE guard only)* | Active expiry dropdown | Same `YYYY-MM-DD` — **DTE auto-derive hoga** | Blank chhodein |

---

## Golden Rules (Data Integrity)

1. **Koi field na mile toh cell BLANK (`""`) chhodein — kabhi bhi `0` ya anumanit number mat bharein.**
2. **Chart bars export karte waqt check karein ki koi bar missing na ho** — skipped bar par validator `MISSING_BAR_INTERVAL` par fail-closed ho jayega.
3. **2-family (`LIMITED_EVIDENCE`) result ko 5-family result ke barabar mat samjhein** — full analysis ke liye intraday bars + VIX + ATM IV zaroor collect karein.
4. **Direction (`CE`/`PE`) ya option trade ke liye is output ka use bilkul na karein** — P1 sirf provisional research volatility context record karta hai (`PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION`).
