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
   - `morning.trading_date > eod.trading_date` and calendar gap `<= max_eod_age_calendar_days` (`5`).
   - Valid IST timestamps on both EOD and Morning inputs; Morning timestamp within `09:20:00–09:30:00 IST` (when `enforce_morning_window=True`) and age `<= max_morning_staleness_sec` (`300.0s`).
   - Valid finite positive OHLC (`high >= max(open, close)`, `low <= min(open, close)`, `volume >= 0` when present).
2. At least `min_required_metrics = 2` non-`UNAVAILABLE` rules are required.
   If Stage 1 fails, regime is `INSUFFICIENT DATA` (`confidence="NONE"`).

### Stage 2 — Per-Metric Band Evaluation & Vote Aggregation
All thresholds below are **provisional** (`ThresholdCalibrationConfig` in `shadow_observer/config.py`) and **require calibration** after the 10-session screening experiment:

| Rule ID | Metric | Provisional LOW | Provisional NORMAL | Provisional HIGH | Calibration Status |
|---|---|---|---|---|---|
| `R1_EOD_RANGE_PCT` | `eod_daily_range_pct` | `< 0.60%` | `0.60% – <1.40%` | `>= 1.40%` | Requires calibration |
| `R2_EOD_RV_PCT` | `eod_realized_vol_pct` | `< 10.0%` | `10.0% – <20.0%` | `>= 20.0%` | Requires calibration |
| `R3_OPENING_GAP_ABS_PCT` | `abs(opening_gap_pct)` | `< 0.20%` | `0.20% – <0.65%` | `>= 0.65%` | Requires calibration |
| `R4_MORNING_RV_PCT` | `morning_realized_vol_pct` | `< 10.0%` | `10.0% – <20.0%` | `>= 20.0%` | Requires calibration |
| `R5_RV_MORNING_TO_EOD_RATIO` | `morning_rv / eod_rv` | `< 0.70x` | `0.70x – <1.50x` | `>= 1.50x` | Requires calibration |
| `R6_INDIA_VIX_LEVEL` | `india_vix` (optional) | `< 12.0` | `12.0 – <18.0` | `>= 18.0` or surge `>= +6.0%` | Requires calibration |
| `R7_ATM_IV_PCT` | `atm_iv_pct` (optional) | `< 11.0%` or drop `<= -1.50 pts` | `11.0% – <20.0%` | `>= 20.0%` or expansion `>= +1.50 pts` | Requires calibration |

**Rationale for Provisional Bands:**
- Daily index range (`0.60%`–`1.40%`) and opening gap (`0.20%`–`0.65%`) reflect typical NIFTY/SENSEX quiet vs expansion sessions as initial research bounds, pending empirical percentiles from 10+ sessions.
- Annualized RV (`10%`–`20%`) and VIX (`12`–`18`) align with standard Indian index volatility regimes; `morning_rv` is especially noisy over 10–15 minutes (`R4`, `R5`) and requires calibration against 10-session distributions (plus potential index-specific separation between NIFTY and SENSEX).

**Deterministic Aggregation:**
- `HIGH VOLATILITY`: `high_votes >= 2`, OR (`high_votes >= 1` and `high_votes * 2 >= total_votes` and `low_votes == 0`).
- `LOW VOLATILITY`: `high_votes == 0` and `low_votes * 2 >= total_votes` and `low_votes > normal_votes`.
- `NORMAL VOLATILITY`: all other valid cases.

---

## 5. Zero-Impact Compliance

- Separate top-level package `shadow_observer/` with zero imports from `broker_adapter`, `config`, `openalgo`, `engines`, or `morning_launch`.
- Separate storage/logs under `shadow_data/p1/` with explicit path guards forbidding writes to `logs/`, `engines/`, or `backups/`.
- `allow_live_api=False` enforced by `ShadowObserverController`.
