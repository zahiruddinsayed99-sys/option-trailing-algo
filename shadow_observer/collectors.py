"""EOD and Morning snapshot collectors for P1 Shadow Observer."""

from __future__ import annotations

import datetime
from typing import List, Optional

from shadow_observer.config import IST, ShadowObserverConfig
from shadow_observer.metrics import (
    compute_annualized_realized_vol_pct,
    compute_bars_realized_vol_pct,
    compute_pct_change,
    is_finite_number,
    is_finite_positive,
)
from shadow_observer.models import EODSnapshot, FuturesContext, MorningSnapshot
from shadow_observer.providers import RawEODInput, RawMorningInput
from shadow_observer.validator import parse_ist_timestamp, parse_trade_date, validate_intraday_bars

STRIKE_STEP_BY_INSTRUMENT = {"NIFTY": 50.0, "SENSEX": 100.0}


def derive_atm_strike(spot: object, instrument: str) -> Optional[float]:
    """Derives nearest standard ATM strike from index price using step size (NIFTY=50, SENSEX=100)."""
    if not is_finite_positive(spot):
        return None
    step = STRIKE_STEP_BY_INSTRUMENT.get(str(instrument).strip().upper(), 50.0)
    return float(round(float(spot) / step) * step)


def derive_dte(trading_date_str: str, expiry_date_str: Optional[str]) -> Optional[int]:
    """Derives non-negative DTE calendar days when expiry_date and trading_date are valid."""
    t_dt = parse_trade_date(trading_date_str)
    e_dt = parse_trade_date(expiry_date_str)
    if t_dt is None or e_dt is None:
        return None
    delta = (e_dt - t_dt).days
    return delta if delta >= 0 else None


class EODSnapshotCollector:
    """Builds a normalized EODSnapshot from offline RawEODInput."""

    def __init__(self, cfg: ShadowObserverConfig) -> None:
        self.cfg = cfg

    def collect(
        self,
        raw: RawEODInput,
        collected_at_ist: Optional[datetime.datetime] = None,
    ) -> EODSnapshot:
        now_ist = (collected_at_ist or datetime.datetime.now(IST)).astimezone(IST)
        missing_opt: List[str] = []

        if is_finite_number(raw.index_high) and is_finite_number(raw.index_low) and is_finite_positive(raw.index_close):
            range_pts = round(float(raw.index_high) - float(raw.index_low), 4)
            range_pct = round((range_pts / float(raw.index_close)) * 100.0, 4)
        else:
            range_pts = 0.0
            range_pct = 0.0

        rv_pct: Optional[float] = None
        rv_method: Optional[str] = None
        rv_bar_count = 0

        if raw.bars:
            bar_errors, bar_code = validate_intraday_bars(
                raw.bars,
                expected_date=parse_trade_date(raw.trading_date),
                window_start=self.cfg.eod_rv_window_start,
                window_end=self.cfg.eod_rv_window_end,
                snapshot_ts=parse_ist_timestamp(raw.source_timestamp_ist),
                label=f"EODBars({raw.instrument})",
            )
            rv_bar_count = len(raw.bars)
            if not bar_errors:
                rv_pct, rv_method = compute_bars_realized_vol_pct(
                    raw.bars,
                    market_minutes_per_day=self.cfg.thresholds.market_minutes_per_day,
                    trading_days_per_year=self.cfg.thresholds.trading_days_per_year,
                )
            else:
                rv_method = f"rejected_bars:{bar_code}"
        elif len(raw.prior_daily_closes) >= 3:
            rv_pct = compute_annualized_realized_vol_pct(
                raw.prior_daily_closes,
                bars_per_day=1.0,
                trading_days_per_year=self.cfg.thresholds.trading_days_per_year,
            )
            if rv_pct is not None:
                rv_method = "daily_close_log_return"
                rv_bar_count = len(raw.prior_daily_closes)

        if rv_pct is None:
            missing_opt.append("eod_realized_vol")

        vix_change: Optional[float] = None
        vix_change_pct: Optional[float] = None
        if raw.india_vix is None:
            missing_opt.append("india_vix")
        elif is_finite_positive(raw.india_vix) and is_finite_positive(raw.india_vix_prev_close):
            vix_change = round(float(raw.india_vix) - float(raw.india_vix_prev_close), 4)
            vix_change_pct = compute_pct_change(raw.india_vix, raw.india_vix_prev_close)

        if raw.atm_iv_pct is None:
            missing_opt.append("atm_iv")

        futures_ctx = raw.futures_context
        if futures_ctx is not None and is_finite_positive(raw.index_close) and is_finite_positive(futures_ctx.close):
            basis_pts = round(float(futures_ctx.close) - float(raw.index_close), 4)
            basis_pct = round((basis_pts / float(raw.index_close)) * 100.0, 4)
            futures_ctx = FuturesContext(
                symbol=futures_ctx.symbol,
                exchange=futures_ctx.exchange,
                close=float(futures_ctx.close),
                basis_points=basis_pts,
                basis_pct=basis_pct,
                volume=futures_ctx.volume,
            )
        elif futures_ctx is None:
            missing_opt.append("futures_context")

        meta = dict(raw.raw_metadata)
        derived_fields = list(meta.get("derived_fields") or [])

        atm_strike_val = raw.atm_strike
        if atm_strike_val is None:
            atm_strike_val = derive_atm_strike(raw.index_close, raw.instrument)
            if atm_strike_val is not None and "atm_strike" not in derived_fields:
                derived_fields.append("atm_strike")

        dte_val = raw.dte
        if dte_val is None and raw.expiry_date is not None:
            dte_val = derive_dte(raw.trading_date, raw.expiry_date)
            if dte_val is not None and "dte" not in derived_fields:
                derived_fields.append("dte")

        if derived_fields:
            meta["derived_fields"] = derived_fields

        return EODSnapshot(
            instrument=raw.instrument.upper(),
            trading_date=raw.trading_date,
            collected_at_ist=now_ist.isoformat(),
            source_timestamp_ist=raw.source_timestamp_ist,
            index_open=raw.index_open,
            index_high=raw.index_high,
            index_low=raw.index_low,
            index_close=raw.index_close,
            daily_range_points=range_pts,
            daily_range_pct=range_pct,
            realized_vol_pct=rv_pct,
            rv_method=rv_method,
            rv_bar_count=rv_bar_count,
            india_vix=raw.india_vix,
            india_vix_prev_close=raw.india_vix_prev_close,
            india_vix_change=vix_change,
            india_vix_change_pct=vix_change_pct,
            atm_strike=atm_strike_val,
            atm_iv_pct=raw.atm_iv_pct,
            expiry_date=raw.expiry_date,
            dte=dte_val,
            futures_context=futures_ctx,
            rv_window_start_ist=self.cfg.eod_rv_window_start.strftime("%H:%M:%S"),
            rv_window_end_ist=self.cfg.eod_rv_window_end.strftime("%H:%M:%S"),
            bars=list(raw.bars),
            provider_name=raw.provider_name,
            missing_optional_fields=missing_opt,
            raw_metadata=meta,
        )


class MorningSnapshotCollector:
    """Builds a normalized MorningSnapshot (09:20-09:30 IST) paired with previous EOD."""

    def __init__(self, cfg: ShadowObserverConfig) -> None:
        self.cfg = cfg

    def collect(
        self,
        raw: RawMorningInput,
        prev_eod: EODSnapshot,
        collected_at_ist: Optional[datetime.datetime] = None,
    ) -> MorningSnapshot:
        now_ist = (collected_at_ist or datetime.datetime.now(IST)).astimezone(IST)
        missing_opt: List[str] = []

        if is_finite_positive(raw.open_price) and is_finite_positive(prev_eod.index_close):
            gap_pts = round(float(raw.open_price) - float(prev_eod.index_close), 4)
            gap_pct = round((gap_pts / float(prev_eod.index_close)) * 100.0, 4)
        else:
            gap_pts = 0.0
            gap_pct = 0.0

        init_vol: Optional[float] = None
        vol_src = "unavailable"
        if is_finite_positive(raw.index_volume):
            init_vol = float(raw.index_volume)
            vol_src = "index_spot"
        elif is_finite_positive(raw.futures_or_option_volume):
            init_vol = float(raw.futures_or_option_volume)
            vol_src = "futures_or_atm_option"
        elif is_finite_number(raw.index_volume) and float(raw.index_volume) < 0:
            init_vol = float(raw.index_volume)
            vol_src = "invalid_index_volume"
        else:
            missing_opt.append("initial_volume")

        morning_rv: Optional[float] = None
        rv_bar_count = 0
        if raw.bars:
            bar_errors, _ = validate_intraday_bars(
                raw.bars,
                expected_date=parse_trade_date(raw.trading_date),
                window_start=self.cfg.morning_rv_window_start,
                window_end=self.cfg.morning_rv_window_end,
                snapshot_ts=parse_ist_timestamp(raw.source_timestamp_ist),
                label=f"MorningBars({raw.instrument})",
            )
            rv_bar_count = len(raw.bars)
            if not bar_errors:
                morning_rv, _ = compute_bars_realized_vol_pct(
                    raw.bars,
                    market_minutes_per_day=self.cfg.thresholds.market_minutes_per_day,
                    trading_days_per_year=self.cfg.thresholds.trading_days_per_year,
                )
        if morning_rv is None:
            missing_opt.append("morning_realized_vol")

        vix_chg_from_eod_pct: Optional[float] = None
        if raw.india_vix is None:
            missing_opt.append("india_vix")
        elif is_finite_positive(raw.india_vix) and is_finite_positive(prev_eod.india_vix):
            vix_chg_from_eod_pct = compute_pct_change(raw.india_vix, prev_eod.india_vix)

        straddle_prem: Optional[float] = None
        straddle_pct: Optional[float] = None
        if is_finite_positive(raw.atm_ce_premium) and is_finite_positive(raw.atm_pe_premium):
            straddle_prem = round(float(raw.atm_ce_premium) + float(raw.atm_pe_premium), 4)
            if is_finite_positive(raw.morning_price):
                straddle_pct = round((straddle_prem / float(raw.morning_price)) * 100.0, 4)
        else:
            missing_opt.append("atm_straddle_premium")

        iv_chg_pts: Optional[float] = None
        iv_chg_pct: Optional[float] = None
        iv_dir = "UNAVAILABLE"
        if raw.atm_iv_pct is None:
            missing_opt.append("atm_iv")
        elif is_finite_positive(raw.atm_iv_pct) and is_finite_positive(prev_eod.atm_iv_pct):
            iv_chg_pts = round(float(raw.atm_iv_pct) - float(prev_eod.atm_iv_pct), 4)
            iv_chg_pct = compute_pct_change(raw.atm_iv_pct, prev_eod.atm_iv_pct)
            if iv_chg_pts >= 0.25:
                iv_dir = "EXPANDING"
            elif iv_chg_pts <= -0.25:
                iv_dir = "CONTRACTING"
            else:
                iv_dir = "UNCHANGED"

        meta = dict(raw.raw_metadata)
        derived_fields = list(meta.get("derived_fields") or [])

        atm_strike_val = raw.atm_strike
        if atm_strike_val is None:
            atm_strike_val = derive_atm_strike(raw.morning_price, raw.instrument)
            if atm_strike_val is not None and "atm_strike" not in derived_fields:
                derived_fields.append("atm_strike")

        dte_val = raw.dte
        if dte_val is None and raw.expiry_date is not None:
            dte_val = derive_dte(raw.trading_date, raw.expiry_date)
            if dte_val is not None and "dte" not in derived_fields:
                derived_fields.append("dte")

        if derived_fields:
            meta["derived_fields"] = derived_fields

        return MorningSnapshot(
            instrument=raw.instrument.upper(),
            trading_date=raw.trading_date,
            prev_eod_date=prev_eod.trading_date,
            window_start_ist=self.cfg.morning_window_start.strftime("%H:%M:%S"),
            window_end_ist=self.cfg.morning_window_end.strftime("%H:%M:%S"),
            collected_at_ist=now_ist.isoformat(),
            source_timestamp_ist=raw.source_timestamp_ist,
            open_price=raw.open_price,
            morning_high=raw.morning_high,
            morning_low=raw.morning_low,
            morning_price=raw.morning_price,
            opening_gap_points=gap_pts,
            opening_gap_pct=gap_pct,
            initial_volume=init_vol,
            volume_source=vol_src,
            morning_realized_vol_pct=morning_rv,
            rv_bar_count=rv_bar_count,
            india_vix=raw.india_vix,
            india_vix_change_from_eod_pct=vix_chg_from_eod_pct,
            atm_strike=atm_strike_val,
            atm_ce_symbol=raw.atm_ce_symbol,
            atm_pe_symbol=raw.atm_pe_symbol,
            atm_ce_premium=raw.atm_ce_premium,
            atm_pe_premium=raw.atm_pe_premium,
            atm_straddle_premium=straddle_prem,
            atm_straddle_pct_of_spot=straddle_pct,
            atm_iv_pct=raw.atm_iv_pct,
            iv_change_from_eod_pts=iv_chg_pts,
            iv_change_from_eod_pct=iv_chg_pct,
            iv_direction=iv_dir,
            expiry_date=raw.expiry_date,
            dte=dte_val,
            rv_window_start_ist=self.cfg.morning_rv_window_start.strftime("%H:%M:%S"),
            rv_window_end_ist=self.cfg.morning_rv_window_end.strftime("%H:%M:%S"),
            bars=list(raw.bars),
            provider_name=raw.provider_name,
            missing_optional_fields=missing_opt,
            raw_metadata=meta,
        )
