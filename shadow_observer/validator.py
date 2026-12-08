"""Data validation, trading calendar, OHLCV sanity, bar-window, and freshness checks."""

from __future__ import annotations

import datetime
from typing import List, Optional, Sequence, Tuple

from shadow_observer.config import IST, ShadowObserverConfig
from shadow_observer.metrics import is_finite_number, is_finite_positive
from shadow_observer.models import EODSnapshot, MorningSnapshot, OHLCVBar, ValidationResult


def parse_ist_timestamp(raw: Optional[str]) -> Optional[datetime.datetime]:
    """Parses an ISO-8601 timestamp string into an IST-aware datetime, or None if invalid/missing."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IST)
        return dt.astimezone(IST)
    except ValueError:
        return None


def parse_trade_date(raw: Optional[str]) -> Optional[datetime.date]:
    """Parses YYYY-MM-DD into a datetime.date, or None."""
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(str(raw).strip())
    except ValueError:
        return None


def is_trading_day(trade_date: datetime.date, cfg: ShadowObserverConfig) -> Tuple[bool, str]:
    """Checks whether trade_date is a regular weekday and not a configured market holiday."""
    if trade_date.weekday() >= 5:
        day_name = trade_date.strftime("%A")
        return False, f"WEEKEND_{day_name.upper()}"
    if trade_date.isoformat() in cfg.market_holidays:
        return False, "MARKET_HOLIDAY"
    return True, "ELIGIBLE_TRADING_DAY"


def validate_ohlcv_values(
    open_p: object,
    high_p: object,
    low_p: object,
    close_p: object,
    volume: Optional[object] = None,
    label: str = "snapshot",
) -> List[str]:
    """Validates OHLC invariants and non-negative finite volume."""
    errors: List[str] = []
    for name, val in (("open", open_p), ("high", high_p), ("low", low_p), ("close", close_p)):
        if not is_finite_positive(val):
            errors.append(f"{label}: invalid {name}={val!r} (must be finite > 0)")

    if not errors:
        o, h, l, c = float(open_p), float(high_p), float(low_p), float(close_p)
        if h < l:
            errors.append(f"{label}: high ({h}) < low ({l})")
        if h < max(o, c):
            errors.append(f"{label}: high ({h}) < max(open={o}, close={c})")
        if l > min(o, c):
            errors.append(f"{label}: low ({l}) > min(open={o}, close={c})")

    if volume is not None:
        if not is_finite_number(volume) or float(volume) < 0.0:
            errors.append(f"{label}: invalid volume={volume!r} (must be finite >= 0)")
    return errors


def validate_intraday_bars(
    bars: Sequence[OHLCVBar],
    expected_date: Optional[datetime.date] = None,
    window_start: Optional[datetime.time] = None,
    window_end: Optional[datetime.time] = None,
    snapshot_ts: Optional[datetime.datetime] = None,
    label: str = "bars",
) -> Tuple[List[str], Optional[str]]:
    """Validates intraday OHLCV bars for timestamp, date, ordering, duplicates, window, and OHLCV sanity."""
    errors: List[str] = []
    codes: List[str] = []
    prev_ts: Optional[datetime.datetime] = None
    ordered_ts: List[Tuple[int, datetime.datetime]] = []

    for idx, bar in enumerate(bars):
        ts = parse_ist_timestamp(bar.timestamp_ist)
        if ts is None:
            errors.append(f"{label}[{idx}]: missing or invalid timestamp_ist={bar.timestamp_ist!r}")
            codes.append("MISSING_TIMESTAMP")
        else:
            if expected_date is not None and ts.date() != expected_date:
                errors.append(
                    f"{label}[{idx}]: bar date {ts.date().isoformat()} != trading_date {expected_date.isoformat()}"
                )
                codes.append("BAR_DATE_MISMATCH")
            if window_start is not None and window_end is not None:
                t_ist = ts.time()
                if not (window_start <= t_ist <= window_end):
                    errors.append(
                        f"{label}[{idx}]: bar time {t_ist.strftime('%H:%M:%S')} IST outside "
                        f"[{window_start.strftime('%H:%M:%S')}, {window_end.strftime('%H:%M:%S')}] IST"
                    )
                    codes.append("OUTSIDE_BAR_WINDOW")
            if snapshot_ts is not None and ts > snapshot_ts:
                errors.append(
                    f"{label}[{idx}]: bar timestamp {ts.isoformat()} exceeds snapshot timestamp {snapshot_ts.isoformat()}"
                )
                codes.append("OUTSIDE_BAR_WINDOW")
            if prev_ts is not None:
                if ts == prev_ts:
                    errors.append(f"{label}[{idx}]: duplicate bar timestamp {ts.isoformat()}")
                    codes.append("DUPLICATE_BAR_TIMESTAMP")
                elif ts < prev_ts:
                    errors.append(
                        f"{label}[{idx}]: out-of-order bar timestamp {ts.isoformat()} < {prev_ts.isoformat()}"
                    )
                    codes.append("OUT_OF_ORDER_BARS")
            prev_ts = ts
            ordered_ts.append((idx, ts))

        ohlcv_errs = validate_ohlcv_values(
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            volume=bar.volume,
            label=f"{label}[{idx}]",
        )
        if ohlcv_errs:
            errors.extend(ohlcv_errs)
            codes.append("INVALID_BAR_OHLCV")

    if (
        len(ordered_ts) >= 3
        and not any(c in ("DUPLICATE_BAR_TIMESTAMP", "OUT_OF_ORDER_BARS", "MISSING_TIMESTAMP") for c in codes)
    ):
        deltas = [
            ((cur_ts - p_ts).total_seconds() / 60.0, cur_idx, p_ts, cur_ts)
            for (_, p_ts), (cur_idx, cur_ts) in zip(ordered_ts, ordered_ts[1:])
        ]
        pos_steps = [d for d, _, _, _ in deltas if d >= 0.5]
        if pos_steps:
            base_step = min(pos_steps)
            for delta_min, cur_idx, p_ts, cur_ts in deltas:
                if delta_min > (base_step * 1.5) + 1e-6:
                    errors.append(
                        f"{label}[{cur_idx}]: missing candle interval between {p_ts.strftime('%H:%M')} and "
                        f"{cur_ts.strftime('%H:%M')} ({delta_min:g}m > expected {base_step:g}m)"
                    )
                    codes.append("MISSING_BAR_INTERVAL")

    return errors, (codes[0] if codes else None)


def _validate_expiry_and_dte(
    trading_date_str: Optional[str],
    expiry_date: Optional[str],
    dte: Optional[object],
    label: str,
) -> List[str]:
    """Validates optional expiry_date and dte fields and checks their mutual consistency."""
    errors: List[str] = []
    t_dt = parse_trade_date(trading_date_str)
    exp_dt: Optional[datetime.date] = None

    if expiry_date is not None:
        exp_dt = parse_trade_date(str(expiry_date))
        if exp_dt is None:
            errors.append(f"{label}: invalid expiry_date={expiry_date!r} (expected YYYY-MM-DD)")
        elif t_dt is not None and exp_dt < t_dt:
            errors.append(
                f"{label}: expiry_date ({exp_dt.isoformat()}) precedes trading_date ({t_dt.isoformat()})"
            )

    dte_val: Optional[int] = None
    if dte is not None:
        if isinstance(dte, bool) or not isinstance(dte, int) or dte < 0:
            errors.append(f"{label}: invalid dte={dte!r} (must be integer >= 0)")
        else:
            dte_val = int(dte)

    if exp_dt is not None and t_dt is not None and dte_val is not None:
        expected_dte = (exp_dt - t_dt).days
        if dte_val != expected_dte:
            errors.append(
                f"{label}: dte ({dte_val}) inconsistent with expiry_date {exp_dt.isoformat()} "
                f"(expected {expected_dte})"
            )
    return errors


def validate_bars(bars: Sequence[OHLCVBar], label: str = "bars") -> List[str]:
    """Backward-compatible wrapper returning bar validation error messages."""
    errs, _ = validate_intraday_bars(bars, label=label)
    return errs


def validate_eod_snapshot(
    snapshot: Optional[EODSnapshot],
    cfg: ShadowObserverConfig,
    reference_now_ist: Optional[datetime.datetime] = None,
) -> ValidationResult:
    """Validates an EOD snapshot including close window, age freshness, OHLCV, and intraday bars."""
    ref_now = (reference_now_ist or datetime.datetime.now(IST)).astimezone(IST)
    if snapshot is None:
        return ValidationResult(
            is_valid=False,
            eligible_session=False,
            status_code="MISSING_EOD_SNAPSHOT",
            errors=["EOD snapshot is missing"],
        )

    errors: List[str] = []
    warnings: List[str] = []
    stale_fields: List[str] = []
    bar_code: Optional[str] = None
    window_violation = False
    ts_missing = False

    if snapshot.instrument not in cfg.instruments:
        errors.append(f"Unsupported instrument: {snapshot.instrument!r}")

    eod_dt = parse_trade_date(snapshot.trading_date)
    if eod_dt is None:
        errors.append(f"Invalid EOD trading_date: {snapshot.trading_date!r}")
        return ValidationResult(
            is_valid=False,
            eligible_session=False,
            status_code="INVALID_DATE",
            errors=errors,
        )

    eligible, cal_reason = is_trading_day(eod_dt, cfg)
    if not eligible:
        return ValidationResult(
            is_valid=False,
            eligible_session=False,
            status_code=cal_reason,
            errors=[f"EOD date {snapshot.trading_date} is a non-trading day ({cal_reason})"],
        )

    src_ts = parse_ist_timestamp(snapshot.source_timestamp_ist)
    if src_ts is None:
        ts_missing = True
        errors.append("EOD snapshot missing valid source_timestamp_ist")
    else:
        if src_ts.date() != eod_dt:
            errors.append(
                f"EOD source_timestamp_ist date ({src_ts.date().isoformat()}) != trading_date ({snapshot.trading_date})"
            )
        if cfg.enforce_eod_window:
            t_ist = src_ts.time()
            if not (cfg.eod_window_start <= t_ist <= cfg.eod_window_end):
                window_violation = True
                errors.append(
                    f"EOD snapshot timestamp {t_ist.strftime('%H:%M:%S')} IST outside "
                    f"{cfg.eod_window_start.strftime('%H:%M')}-{cfg.eod_window_end.strftime('%H:%M')} IST window"
                )
        age_sec = (ref_now - src_ts).total_seconds()
        if age_sec < -60.0:
            errors.append(f"EOD source_timestamp_ist is in the future relative to reference clock ({age_sec:.1f}s)")
        elif age_sec > cfg.max_eod_staleness_sec:
            stale_fields.append("eod_source_timestamp")
            errors.append(
                f"EOD snapshot is stale ({age_sec:.1f}s > max {cfg.max_eod_staleness_sec:.1f}s)"
            )

    errors.extend(
        validate_ohlcv_values(
            snapshot.index_open,
            snapshot.index_high,
            snapshot.index_low,
            snapshot.index_close,
            label=f"EOD({snapshot.instrument})",
        )
    )

    if snapshot.bars:
        bar_errs, bar_code = validate_intraday_bars(
            snapshot.bars,
            expected_date=eod_dt,
            window_start=cfg.eod_rv_window_start,
            window_end=cfg.eod_rv_window_end,
            snapshot_ts=src_ts,
            label=f"EODBars({snapshot.instrument})",
        )
        errors.extend(bar_errs)

    if snapshot.realized_vol_pct is not None and (
        not is_finite_number(snapshot.realized_vol_pct) or snapshot.realized_vol_pct < 0.0
    ):
        errors.append(f"Invalid EOD realized_vol_pct={snapshot.realized_vol_pct!r}")

    if snapshot.india_vix is not None and not is_finite_positive(snapshot.india_vix):
        errors.append(f"Invalid EOD india_vix={snapshot.india_vix!r}")

    if snapshot.atm_iv_pct is not None and not is_finite_positive(snapshot.atm_iv_pct):
        errors.append(f"Invalid EOD atm_iv_pct={snapshot.atm_iv_pct!r}")

    errors.extend(
        _validate_expiry_and_dte(
            snapshot.trading_date,
            snapshot.expiry_date,
            snapshot.dte,
            label=f"EOD({snapshot.instrument})",
        )
    )

    if snapshot.india_vix is None:
        warnings.append("India VIX unavailable at EOD")
    if snapshot.atm_iv_pct is None:
        warnings.append("ATM IV unavailable at EOD")

    if not errors:
        status = "VALID"
    elif ts_missing:
        status = "MISSING_TIMESTAMP"
    elif stale_fields:
        status = "STALE_DATA"
    elif bar_code is not None:
        status = bar_code
    elif window_violation:
        status = "OUTSIDE_EOD_WINDOW"
    else:
        status = "INVALID_EOD_DATA"

    return ValidationResult(
        is_valid=not errors,
        eligible_session=True,
        status_code=status,
        errors=errors,
        warnings=warnings,
        stale_fields=stale_fields,
        missing_optional_fields=list(snapshot.missing_optional_fields),
    )


def validate_session_pair(
    eod: Optional[EODSnapshot],
    morning: Optional[MorningSnapshot],
    cfg: ShadowObserverConfig,
    reference_now_ist: Optional[datetime.datetime] = None,
) -> ValidationResult:
    """Validates paired EOD + Morning snapshots for calendar eligibility, EOD/morning freshness, bars, and OHLCV."""
    ref_now = (reference_now_ist or datetime.datetime.now(IST)).astimezone(IST)
    if morning is None:
        return ValidationResult(
            is_valid=False,
            eligible_session=False,
            status_code="MISSING_MORNING_SNAPSHOT",
            errors=["Morning snapshot is missing"],
        )

    m_date = parse_trade_date(morning.trading_date)
    if m_date is None:
        return ValidationResult(
            is_valid=False,
            eligible_session=False,
            status_code="INVALID_DATE",
            errors=[f"Invalid morning trading_date: {morning.trading_date!r}"],
        )

    eligible, cal_reason = is_trading_day(m_date, cfg)
    if not eligible:
        return ValidationResult(
            is_valid=False,
            eligible_session=False,
            status_code=cal_reason,
            errors=[f"Morning date {morning.trading_date} is a non-trading day ({cal_reason})"],
        )

    # Always enforce EOD timestamp freshness using ref_now (defaults to current IST when omitted).
    eod_val = validate_eod_snapshot(eod, cfg, reference_now_ist=ref_now)
    if not eod_val.is_valid:
        return ValidationResult(
            is_valid=False,
            eligible_session=eod_val.eligible_session,
            status_code=eod_val.status_code,
            errors=list(eod_val.errors),
            warnings=list(eod_val.warnings),
            stale_fields=list(eod_val.stale_fields),
            missing_optional_fields=list(eod_val.missing_optional_fields),
        )

    assert eod is not None
    errors: List[str] = []
    warnings: List[str] = list(eod_val.warnings)
    stale_fields: List[str] = []
    bar_code: Optional[str] = None

    if morning.instrument != eod.instrument:
        errors.append(f"Instrument mismatch: EOD={eod.instrument} vs Morning={morning.instrument}")

    e_date = parse_trade_date(eod.trading_date)
    if e_date is not None:
        day_gap = (m_date - e_date).days
        if day_gap <= 0:
            errors.append(
                f"Morning trading_date ({morning.trading_date}) must be strictly after EOD date ({eod.trading_date})"
            )
        elif day_gap > cfg.max_eod_age_calendar_days:
            stale_fields.append("eod_calendar_gap")
            errors.append(
                f"Previous EOD snapshot too old ({day_gap} calendar days > max {cfg.max_eod_age_calendar_days})"
            )

    m_ts = parse_ist_timestamp(morning.source_timestamp_ist)
    if m_ts is None:
        errors.append("Morning snapshot missing valid source_timestamp_ist")
    else:
        if m_ts.date() != m_date:
            errors.append(
                f"Morning source_timestamp_ist date ({m_ts.date().isoformat()}) != trading_date ({morning.trading_date})"
            )
        if cfg.enforce_morning_window:
            t_ist = m_ts.time()
            if not (cfg.morning_window_start <= t_ist <= cfg.morning_window_end):
                errors.append(
                    f"Morning snapshot timestamp {t_ist.strftime('%H:%M:%S')} IST outside "
                    f"{cfg.morning_window_start.strftime('%H:%M')}-{cfg.morning_window_end.strftime('%H:%M')} IST window"
                )
        age_sec = (ref_now - m_ts).total_seconds()
        if age_sec < -60.0:
            errors.append(f"Morning timestamp is in the future ({age_sec:.1f}s)")
        elif age_sec > cfg.max_morning_staleness_sec:
            stale_fields.append("morning_source_timestamp")
            errors.append(
                f"Morning snapshot is stale ({age_sec:.1f}s > max {cfg.max_morning_staleness_sec:.1f}s)"
            )

    errors.extend(
        validate_ohlcv_values(
            morning.open_price,
            morning.morning_high,
            morning.morning_low,
            morning.morning_price,
            volume=morning.initial_volume,
            label=f"Morning({morning.instrument})",
        )
    )

    if morning.bars:
        bar_errs, bar_code = validate_intraday_bars(
            morning.bars,
            expected_date=m_date,
            window_start=cfg.morning_rv_window_start,
            window_end=cfg.morning_rv_window_end,
            snapshot_ts=m_ts,
            label=f"MorningBars({morning.instrument})",
        )
        errors.extend(bar_errs)

    if morning.morning_realized_vol_pct is not None and (
        not is_finite_number(morning.morning_realized_vol_pct) or morning.morning_realized_vol_pct < 0.0
    ):
        errors.append(f"Invalid morning_realized_vol_pct={morning.morning_realized_vol_pct!r}")

    if morning.india_vix is not None and not is_finite_positive(morning.india_vix):
        errors.append(f"Invalid morning india_vix={morning.india_vix!r}")
    if morning.atm_iv_pct is not None and not is_finite_positive(morning.atm_iv_pct):
        errors.append(f"Invalid morning atm_iv_pct={morning.atm_iv_pct!r}")
    if morning.atm_ce_premium is not None and not is_finite_positive(morning.atm_ce_premium):
        errors.append(f"Invalid atm_ce_premium={morning.atm_ce_premium!r}")
    if morning.atm_pe_premium is not None and not is_finite_positive(morning.atm_pe_premium):
        errors.append(f"Invalid atm_pe_premium={morning.atm_pe_premium!r}")

    errors.extend(
        _validate_expiry_and_dte(
            morning.trading_date,
            morning.expiry_date,
            morning.dte,
            label=f"Morning({morning.instrument})",
        )
    )
    eod_exp = parse_trade_date(str(eod.expiry_date)) if eod.expiry_date else None
    morn_exp = parse_trade_date(str(morning.expiry_date)) if morning.expiry_date else None
    if eod_exp is not None and morn_exp is not None and morn_exp < eod_exp:
        errors.append(
            f"Morning expiry_date ({morn_exp.isoformat()}) regressed before EOD expiry_date ({eod_exp.isoformat()})"
        )

    if morning.india_vix is None:
        warnings.append("India VIX unavailable in morning window")
    if morning.atm_iv_pct is None:
        warnings.append("ATM IV unavailable in morning window")
    if morning.initial_volume is None:
        warnings.append("Morning volume unavailable (index spot feeds often omit volume)")

    if errors:
        if any("missing valid source_timestamp_ist" in e.lower() for e in errors) or bar_code == "MISSING_TIMESTAMP":
            code = "MISSING_TIMESTAMP"
        elif stale_fields:
            code = "STALE_DATA"
        elif bar_code is not None:
            code = bar_code
        elif any("outside" in e.lower() and "window" in e.lower() for e in errors):
            code = "OUTSIDE_OBSERVATION_WINDOW"
        elif any("invalid" in e.lower() or "high (" in e.lower() or "low (" in e.lower() for e in errors):
            code = "INVALID_OHLCV"
        else:
            code = "VALIDATION_FAILED"
    else:
        code = "VALID"

    combined_missing = sorted(set(eod_val.missing_optional_fields) | set(morning.missing_optional_fields))
    return ValidationResult(
        is_valid=not errors,
        eligible_session=True,
        status_code=code,
        errors=errors,
        warnings=warnings,
        stale_fields=stale_fields,
        missing_optional_fields=combined_missing,
    )
