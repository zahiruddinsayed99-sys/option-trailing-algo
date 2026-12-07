# SwingPilot — P1 Shadow Observer Specification
## EOD-to-Morning Volatility Context (Research Only)

- **Version:** `P1-Offline-v1.0`
- **Date:** `2026-12-07`
- **Branch:** `feature/shadow-observer-p1` (starting commit `badca1cd20084f8b7ed68b7061d1169017dd7892`)
- **Status:** Offline development complete; live data collection NOT authorized.

---

## 1. Objective & Scope

P1 Shadow Observer is a standalone, read-only research component designed to study whether previous trading-day End-Of-Day (EOD) volatility conditions provide useful context for the next trading day's morning (`09:20–09:30 AM IST`) options-buying environment.

- **Initial Instruments:** `NIFTY` Options (`NFO` / spot `NSE_INDEX:NIFTY`) and `SENSEX` Options (`BFO` / spot `BSE_INDEX:SENSEX`).
- **Initial Screening Experiment:** `10` eligible market sessions (shadow observation only). Ten sessions constitute an initial screening experiment, **not** proof of predictive performance.
- **Explicit Out-of-Scope:** P2 (Price & Volume Intelligence), P3 (OI & PCR Intelligence), P4 (Afternoon Market Intelligence), P5 (Options Greeks & Liquidity), signal generation, CE/PE directional recommendations, order placement, or paper-order simulation.

---

## 2. Observation Windows

### 2.1 Previous Trading-Day EOD Window
Captures:
- Index open, high, low, close (`index_open`, `index_high`, `index_low`, `index_close`).
- Daily high-low range in points and `% of close` (`daily_range_points`, `daily_range_pct`).
- Annualized realized volatility (`realized_vol_pct`) computed from intraday OHLCV bars (`intraday_log_return_*`) or fallback daily closes (`daily_close_log_return`).
- India VIX (`india_vix`), previous close, point change, and `%` change when available.
- ATM implied volatility (`atm_iv_pct`), ATM strike, expiry date, and DTE when available.
- Optional index futures context (`FuturesContext`: symbol, exchange, close, basis points/%, volume) when reliably available.

### 2.2 Next Trading-Day Morning Window (`09:20–09:30 AM IST`)
Captures:
- Morning open, high, low, and current index price (`open_price`, `morning_high`, `morning_low`, `morning_price`).
- Opening gap vs previous EOD close (`opening_gap_points`, `opening_gap_pct`).
- Initial volume (`initial_volume`, preferring `futures_or_option_volume` if index spot returns `0` or `None`, recorded explicitly with `volume_source`).
- Morning annualized realized volatility (`morning_realized_vol_pct`) from `09:15–09:30` intraday bars.
- ATM option CE/PE symbols, premiums, ATM straddle sum (`atm_straddle_premium`), and straddle `% of spot`.
- Morning India VIX and `%` change vs previous EOD.
- Morning ATM IV, vol-point delta vs EOD (`iv_change_from_eod_pts`), and direction (`EXPANDING`, `CONTRACTING`, `UNCHANGED`, or `UNAVAILABLE`).

---

## 3. Classification Outputs & Non-Trading Guardrail

Allowed regime labels (`shadow_observer/models.py`):
1. `HIGH VOLATILITY`
2. `NORMAL VOLATILITY`
3. `LOW VOLATILITY`
4. `INSUFFICIENT DATA`

Every `ClassificationResult` embeds:
- `calibration_status`: `"PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION"`
- `research_disclaimer`: `"RESEARCH_OBSERVATION_ONLY_NOT_A_TRADING_SIGNAL_OR_CE_PE_RECOMMENDATION"`

This output must **never** be wired into SwingPilot entry/exit, sizing, or CE/PE selection logic during P1.

---

## 4. Transparent Classification Rules & Provisional Thresholds

Classification runs in two deterministic stages (`shadow_observer/classifier.py`):

### Stage 1 — Validation & Minimum Evidence Gate
1. `validate_session_pair()` checks:
   - Both dates are eligible trading days (not Saturday/Sunday, not in `market_holidays`).
   - EOD snapshot timestamp (`source_timestamp_ist`) falls within `15:15:00–16:00:00 IST` (when `enforce_eod_window=True`) and passes `max_eod_staleness_sec` (`4 days = 345,600s`) relative to `reference_now_ist` (which defaults to current IST time when omitted, never bypassing freshness checks).
   - `morning.trading_date > eod.trading_date` and calendar gap `<= max_eod_age_calendar_days` (`5`).
   - Valid IST timestamps on both EOD and Morning inputs; Morning snapshot timestamp within `09:20:00–09:30:00 IST` (`enforce_morning_window=True`) and age `<= max_morning_staleness_sec` (`300.0s`).
   - Distinct RV bar windows vs snapshot windows: Morning RV bars must fall inside `09:15:00–09:30:00 IST` (`<=` morning snapshot timestamp); EOD RV bars must fall inside `09:15:00–15:30:00 IST` (`<=` EOD snapshot timestamp). Every bar is checked for timestamp, matching trading date, strictly increasing order, no duplicates, and OHLCV sanity.
   - **Fail-Closed Invalid Bar Policy:** When bars are present and any bar fails validation, the snapshot/session is rejected (`INVALID_BAR_OHLCV`, `DUPLICATE_BAR_TIMESTAMP`, `OUT_OF_ORDER_BARS`, `OUTSIDE_BAR_WINDOW`, `BAR_DATE_MISMATCH`, or `MISSING_TIMESTAMP`) and classified as `INSUFFICIENT DATA` rather than silently omitting RV.
   - Valid finite positive OHLC (`high >= max(open, close)`, `low <= min(open, close)`, `volume >= 0` when present).
2. At least `min_distinct_families = 2` (and `min_required_metrics = 2`) are required.
   If Stage 1 fails, regime is `INSUFFICIENT DATA` (`confidence="NONE"`).

### Stage 2 — Distinct Evidence Family Consolidation, Provisional Bands & Aggregation
To prevent mathematically or directly redundant metrics from double-counting votes, `R1`–`R7` are grouped into **5 distinct evidence families**:
- **`EOD_PRICE_VOLATILITY` (`R1` + `R2`):** Prior-day daily range % and EOD RV % consolidated via symmetric vote-score mean (`HIGH=+1`, `NORMAL=0`, `LOW=-1`; `>=+0.5` $\rightarrow$ `HIGH`, `<=-0.5` $\rightarrow$ `LOW`, else `NORMAL`).
- **`OPENING_GAP` (`R3`):** Overnight gap magnitude (`|gap %|`).
- **`MORNING_INTRADAY_VOL` (`R4` + `R5`):** Because `R5 = R4 / R2` depends mathematically on `R4`, `R4` sets the morning RV regime and `R5` acts as a relative-expansion modifier (`NORMAL` + `R5=HIGH` $\rightarrow$ `HIGH`; `LOW` + `R5=HIGH` $\rightarrow$ `NORMAL`).
- **`INDIA_VIX` (`R6`):** Market-wide implied volatility level / surge %.
- **`ATM_IV` (`R7`):** Option-chain ATM implied volatility % / EOD-to-morning shift.

> [!NOTE]
> **Cross-Correlation & Confidence Limitations:** Grouping `R1+R2` and `R4+R5` removes direct algebraic/same-price redundancy, but **distinct evidence families are NOT statistically independent** (opening gap, India VIX, ATM IV, and realized price volatility routinely co-move during macro/market events). Therefore, family-based `confidence` (`HIGH`/`MEDIUM`/`LOW`) measures **heuristic evidence coverage and directional agreement across the 5 observation dimensions**, not statistical certainty, calibrated probability, or predictive accuracy. All thresholds remain strictly provisional; the 10-session screening experiment does not auto-recalibrate thresholds or establish predictive validity.

All thresholds below are **provisional** (`ThresholdCalibrationConfig` in `shadow_observer/config.py`) and **require calibration** after the 10-session screening experiment:

| Rule ID | Family | Metric | Provisional LOW | Provisional NORMAL | Provisional HIGH | Calibration Status |
|---|---|---|---|---|---|---|
| `R1_EOD_RANGE_PCT` | `EOD_PRICE_VOLATILITY` | `eod_daily_range_pct` | `< 0.60%` | `0.60% – <1.40%` | `>= 1.40%` | Requires calibration |
| `R2_EOD_RV_PCT` | `EOD_PRICE_VOLATILITY` | `eod_realized_vol_pct` | `< 10.0%` | `10.0% – <20.0%` | `>= 20.0%` | Requires calibration |
| `R3_OPENING_GAP_ABS_PCT` | `OPENING_GAP` | `abs(opening_gap_pct)` | `< 0.20%` | `0.20% – <0.65%` | `>= 0.65%` | Requires calibration |
| `R4_MORNING_RV_PCT` | `MORNING_INTRADAY_VOL` | `morning_realized_vol_pct` | `< 10.0%` | `10.0% – <20.0%` | `>= 20.0%` | Requires calibration |
| `R5_RV_MORNING_TO_EOD_RATIO` | `MORNING_INTRADAY_VOL` | `morning_rv / eod_rv` | `< 0.70x` | `0.70x – <1.50x` | `>= 1.50x` | Requires calibration |
| `R6_INDIA_VIX_LEVEL` | `INDIA_VIX` | `india_vix` (optional) | `< 12.0` | `12.0 – <18.0` | `>= 18.0` or surge `>= +6.0%` | Requires calibration |
| `R7_ATM_IV_PCT` | `ATM_IV` | `atm_iv_pct` (optional) | `< 11.0%` or drop `<= -1.50 pts` | `11.0% – <20.0%` | `>= 20.0%` or expansion `>= +1.50 pts` | Requires calibration |

**Deterministic Aggregation (across the 5 distinct evidence families):**
- `HIGH VOLATILITY`: `high_fams >= 2`, OR (`high_fams >= 1` and `high_fams * 2 >= total_fams` and `low_fams == 0`).
- `LOW VOLATILITY`: `high_fams == 0` and `low_fams * 2 >= total_fams` and `low_fams > normal_fams`.
- `NORMAL VOLATILITY`: all other valid cases.
- **Confidence Transparency:** `HIGH` requires `>= 4/5` families, `>= 60%` agreement, and zero opposing `HIGH`/`LOW` family conflict; `MEDIUM` requires `>= 3/5` with `>= 50%` agreement (or `2/2` unanimous without conflict); opposing `HIGH`/`LOW` conflicts with `< 60%` agreement downgrade to `LOW`. Every `ClassificationResult` emits `confidence_explanation`.

---

## 5. Zero-Impact Compliance

- Separate top-level package `shadow_observer/` with zero imports from `broker_adapter`, `config`, `openalgo`, `engines`, or `morning_launch`.
- Separate storage/logs under `shadow_data/p1/` with explicit path guards forbidding writes to `logs/`, `engines/`, or `backups/`.
- `allow_live_api=False` enforced by `ShadowObserverController`.
