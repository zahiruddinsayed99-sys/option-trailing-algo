# Shadow Observer P1 — Manual Data Field Matrix & Starter Templates

This reference documents every input field accepted by `shadow_observer.manual_input` and `StaticFixtureProvider`, audited strictly against `shadow_observer/models.py`, `shadow_observer/providers.py`, `shadow_observer/collectors.py`, `shadow_observer/validator.py`, and `shadow_observer/classifier.py`.

---

## 1. Strict Dependency Audit (`R1`–`R7` vs Context-Only Fields)

### A. Inputs Feeding Classifier Rules (`R1`–`R7`, Grouped Into 5 Families)

| Input Field(s) | Collection Window | Derived Classifier Metric | Direct Rule(s) & Family | Missing Behavior |
|---|---|---|---|---|
| `index_high`, `index_low`, `index_close` *(Required)* | EOD | `daily_range_pct = (H - L) / Close * 100` | `R1_EOD_RANGE_PCT` $\rightarrow$ `EOD_PRICE_VOLATILITY` | Fails validation (`INVALID_EOD_DATA`) |
| EOD `bars` ($\ge 3$ uniform bars `09:15–15:30 IST`) OR `prior_daily_closes` ($\ge 3$) *(Optional)* | EOD | `realized_vol_pct` (`eod`) | `R2_EOD_RV_PCT` $\rightarrow$ `EOD_PRICE_VOLATILITY`; denominator of `R5` | `R2` & `R5` = `UNAVAILABLE` |
| `open_price` *(Morning)* + `index_close` *(EOD)* *(Required)* | Morning + EOD | `opening_gap_pct = (open_price - index_close) / index_close * 100` | `R3_OPENING_GAP_ABS_PCT` $\rightarrow$ `OPENING_GAP` | Fails validation (`INVALID_OHLCV`) |
| Morning `bars` ($\ge 3$ uniform bars `09:15–09:30 IST`, `<= source_timestamp_ist`) *(Optional)* | Morning | `morning_realized_vol_pct` (`R4`) & `R4 / R2` (`R5`) | `R4_MORNING_RV_PCT`, `R5_RV_MORNING_TO_EOD_RATIO` $\rightarrow$ `MORNING_INTRADAY_VOL` | `MORNING_INTRADAY_VOL` family = `UNAVAILABLE` |
| `india_vix` *(Morning, fallback EOD)* *(Optional)* | EOD + Morning | `india_vix` level + `india_vix_change_from_eod_pct` *(Morning vs prior EOD `india_vix`)* | `R6_INDIA_VIX_LEVEL` $\rightarrow$ `INDIA_VIX` | If both EOD & Morning absent, `INDIA_VIX` = `UNAVAILABLE` |
| `atm_iv_pct` *(Morning, fallback EOD)* *(Optional)* | EOD + Morning | `atm_iv_pct` level + `iv_change_from_eod_pts` *(Morning minus prior EOD `atm_iv_pct`)* | `R7_ATM_IV_PCT` $\rightarrow$ `ATM_IV` | `iv_direction` = `UNAVAILABLE`; if both absent, `ATM_IV` = `UNAVAILABLE` |

### B. Validation & Context-Only Fields (Do NOT Affect `R1`–`R7` or Regime)

| Input Field(s) | Purpose in Actual Code | Affects `R1`–`R7` / Regime? |
|---|---|---|
| `index_open`, `morning_high`, `morning_low`, `morning_price` | OHLC consistency validation (`H >= max(O,C)`, `L <= min(O,C)`); `morning_price` also helps derive `atm_strike` and `atm_straddle_pct_of_spot`. | **No** |
| `india_vix_prev_close` | Computes EOD context `india_vix_change` & `india_vix_change_pct` only. (`R6` surge compares Morning VIX against EOD `india_vix`, NOT `india_vix_prev_close`.) | **No** |
| `atm_ce_premium`, `atm_pe_premium` | Positive check + computes `atm_straddle_premium` & `atm_straddle_pct_of_spot` context only. | **No** |
| `index_volume`, `futures_or_option_volume` | Non-negative check + sets `initial_volume` / `volume_source`. | **No** |
| `expiry_date`, `dte`, `atm_strike` | Validated for date/DTE consistency; `atm_strike` and `dte` auto-derived if omitted; context metadata only. | **No** |
| `atm_ce_symbol`, `atm_pe_symbol`, `futures_context` | Context/audit metadata only (futures basis points/`%`). | **No** |

### C. Minimum 2-Family Caveat (`LIMITED_EVIDENCE`)
- Default config permits classification with `min_distinct_families = 2` (`EOD_PRICE_VOLATILITY` via `R1` + `OPENING_GAP` via `R3` from mandatory OHLC alone).
- Any 2-family result is tagged **`evidence_status = "LIMITED_EVIDENCE"`**, **`confidence` is capped at `"LOW"`**, and reports state explicitly that it is **NOT equivalent** to a full 5-family observation.

---

## 2. Generate Starter Templates Automatically

```bash
cd /home/zahsay/trading-projects/option-trailing-algo-p1
../option-trailing-algo/venv/bin/python -m shadow_observer.manual_input \
  --init-templates \
  --out-dir /tmp/shadow_templates \
  --instrument NIFTY \
  --eod-date 2026-12-07 \
  --morning-date 2026-12-08
```
