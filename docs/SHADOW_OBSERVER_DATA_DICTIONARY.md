# SwingPilot — P1 Shadow Observer Data Dictionary

All schemas are defined in `shadow_observer/models.py` and `shadow_observer/providers.py`. Timestamps use ISO-8601 with IST offset (`+05:30`).

---

## 1. `EODSnapshot` (`shadow_data/p1/snapshots/eod_<INSTRUMENT>_<DATE>.json`)

| Field | Type | Required | Description / Formula |
|---|---|---|---|
| `instrument` | `str` | Yes | `"NIFTY"` or `"SENSEX"` |
| `trading_date` | `str` | Yes | Previous trading session date (`YYYY-MM-DD`) |
| `collected_at_ist` | `str` | Yes | Collector execution timestamp (IST) |
| `source_timestamp_ist` | `str \| None` | Yes (validated) | Timestamp of underlying EOD market data (IST) |
| `index_open`, `index_high`, `index_low`, `index_close` | `float` | Yes | Index spot OHLC (`> 0`, `high >= max(O,C)`, `low <= min(O,C)`) |
| `daily_range_points` | `float` | Yes | `index_high - index_low` |
| `daily_range_pct` | `float` | Yes | `((index_high - index_low) / index_close) * 100` |
| `realized_vol_pct` | `float \| None` | Optional | Annualized RV `%`: `std(log_returns) * sqrt(bars_per_day * 252) * 100` |
| `rv_method` | `str \| None` | Optional | `"intraday_log_return_<N>m"` or `"daily_close_log_return"` |
| `rv_bar_count` | `int` | Yes | Number of bars/closes used for RV (`0` if unavailable) |
| `india_vix` | `float \| None` | Optional | EOD India VIX level (`NSE_INDEX:INDIAVIX`) |
| `india_vix_prev_close` | `float \| None` | Optional | Prior session India VIX close |
| `india_vix_change` | `float \| None` | Optional | `india_vix - india_vix_prev_close` |
| `india_vix_change_pct` | `float \| None` | Optional | `((india_vix - india_vix_prev_close) / india_vix_prev_close) * 100` |
| `atm_strike` | `float \| None` | Optional | Nearest ATM strike at EOD |
| `atm_iv_pct` | `float \| None` | Optional | ATM implied volatility (`%`) |
| `expiry_date` | `str \| None` | Optional | Active option expiry (`YYYY-MM-DD`) |
| `dte` | `int \| None` | Optional | Calendar days to expiry |
| `futures_context` | `FuturesContext \| None` | Optional | `symbol`, `exchange`, `close`, `basis_points`, `basis_pct`, `volume` |
| `provider_name` | `str` | Yes | Source provider identifier (`"static_fixture"`, `"mock_offline"`, etc.) |
| `missing_optional_fields` | `list[str]` | Yes | List of unavailable optional inputs |

---

## 2. `MorningSnapshot` (`shadow_data/p1/snapshots/morning_<INSTRUMENT>_<DATE>.json`)

| Field | Type | Required | Description / Formula |
|---|---|---|---|
| `instrument` | `str` | Yes | `"NIFTY"` or `"SENSEX"` |
| `trading_date` | `str` | Yes | Current session date (`YYYY-MM-DD`, strictly `> prev_eod_date`) |
| `prev_eod_date` | `str` | Yes | Paired previous EOD `trading_date` |
| `window_start_ist`, `window_end_ist` | `str` | Yes | `"09:20:00"`, `"09:30:00"` |
| `source_timestamp_ist` | `str \| None` | Yes (validated) | Must fall inside `[09:20:00, 09:30:00] IST` and pass staleness check |
| `open_price`, `morning_high`, `morning_low`, `morning_price` | `float` | Yes | Session open, morning high/low, and price at snapshot time |
| `opening_gap_points` | `float` | Yes | `open_price - prev_eod.index_close` |
| `opening_gap_pct` | `float` | Yes | `(opening_gap_points / prev_eod.index_close) * 100` |
| `initial_volume` | `float \| None` | Optional | Morning volume (`futures_or_option_volume` fallback when spot volume is `0`) |
| `volume_source` | `str` | Yes | `"index_spot"`, `"futures_or_atm_option"`, or `"unavailable"` |
| `morning_realized_vol_pct` | `float \| None` | Optional | Annualized RV `%` over `09:15–09:30` intraday bars |
| `india_vix` | `float \| None` | Optional | Morning India VIX level |
| `india_vix_change_from_eod_pct` | `float \| None` | Optional | `%` change vs previous EOD India VIX |
| `atm_strike` | `float \| None` | Optional | ATM strike around morning spot |
| `atm_ce_symbol`, `atm_pe_symbol` | `str \| None` | Optional | ATM Call/Put option symbols |
| `atm_ce_premium`, `atm_pe_premium` | `float \| None` | Optional | ATM Call/Put LTP |
| `atm_straddle_premium` | `float \| None` | Optional | `atm_ce_premium + atm_pe_premium` |
| `atm_straddle_pct_of_spot` | `float \| None` | Optional | `(atm_straddle_premium / morning_price) * 100` |
| `atm_iv_pct` | `float \| None` | Optional | Morning ATM implied volatility (`%`) |
| `iv_change_from_eod_pts` | `float \| None` | Optional | `morning.atm_iv_pct - prev_eod.atm_iv_pct` |
| `iv_change_from_eod_pct` | `float \| None` | Optional | `((morning.atm_iv_pct - prev_eod.atm_iv_pct) / prev_eod.atm_iv_pct) * 100` |
| `iv_direction` | `str` | Yes | `"EXPANDING"` (`>= +0.25`), `"CONTRACTING"` (`<= -0.25`), `"UNCHANGED"`, or `"UNAVAILABLE"` |
| `expiry_date`, `dte` | `str \| None`, `int \| None` | Optional | Active expiry context |

---

## 3. `ValidationResult` & `ClassificationResult`

- **`ValidationResult.status_code`**: `VALID`, `MISSING_EOD_SNAPSHOT`, `MISSING_MORNING_SNAPSHOT`, `MISSING_TIMESTAMP`, `STALE_DATA`, `OUTSIDE_OBSERVATION_WINDOW`, `OUTSIDE_EOD_WINDOW`, `OUTSIDE_BAR_WINDOW`, `BAR_DATE_MISMATCH`, `DUPLICATE_BAR_TIMESTAMP`, `OUT_OF_ORDER_BARS`, `INVALID_BAR_OHLCV`, `INVALID_OHLCV`, `INVALID_EOD_DATA`, `INVALID_DATE`, `WEEKEND_<DAY>`, `MARKET_HOLIDAY`, `COLLECTION_ERROR`, `VALIDATION_FAILED`.
- **`ClassificationResult.regime`**: `HIGH VOLATILITY`, `NORMAL VOLATILITY`, `LOW VOLATILITY`, `INSUFFICIENT DATA`.
- **`ClassificationResult.confidence`**: `HIGH`, `MEDIUM`, `LOW`, `NONE` (accompanied by `confidence_explanation`; measures heuristic family coverage/agreement, not statistical independence or predictive probability).
- **`ClassificationResult.rule_trace`**: Ordered list of `RuleEvaluation` records (`rule_id`, `metric_name`, `observed_value`, `threshold_summary`, `vote`, `family_id`, `requires_calibration`, `rationale`).
- **`ClassificationResult.family_votes`**: Consolidated `FamilyEvaluation` list across the 5 distinct evidence families (`EOD_PRICE_VOLATILITY`, `OPENING_GAP`, `MORNING_INTRADAY_VOL`, `INDIA_VIX`, `ATM_IV`) preventing algebraic/same-source double-counting.
- **`ClassificationResult.distinct_families_count`**: Count (`0..5`) of active distinct evidence families contributing to the classification.
