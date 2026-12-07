"""Separate configuration and provisional calibration thresholds for P1 Shadow Observer.

This module does NOT import or modify the root SwingPilot `config.py`.
"""

from __future__ import annotations

import datetime
import os
from dataclasses import dataclass, field
from typing import FrozenSet, Tuple

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30), name="IST")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SHADOW_DATA_ROOT = os.path.join(REPO_ROOT, "shadow_data", "p1")

SUPPORTED_INSTRUMENTS: Tuple[str, ...] = ("NIFTY", "SENSEX")

# NSE/BSE reference holidays (sample 2026 calendar; extend via config for live runs).
DEFAULT_MARKET_HOLIDAYS: FrozenSet[str] = frozenset(
    {
        "2026-01-26",  # Republic Day
        "2026-03-03",  # Holi
        "2026-03-26",  # Ram Navami
        "2026-03-31",  # Mahavir Jayanti
        "2026-04-03",  # Good Friday
        "2026-04-14",  # Dr. Ambedkar Jayanti
        "2026-05-01",  # Maharashtra Day
        "2026-05-28",  # Bakri Id
        "2026-06-26",  # Muharram
        "2026-09-14",  # Ganesh Chaturthi
        "2026-10-02",  # Mahatma Gandhi Jayanti
        "2026-10-20",  # Dussehra
        "2026-11-10",  # Diwali Balipratipada
        "2026-11-24",  # Guru Nanak Jayanti
        "2026-12-25",  # Christmas
    }
)


@dataclass(frozen=True)
class ThresholdCalibrationConfig:
    """Provisional, transparent thresholds for P1 regime classification.

    All bounds below are initial research proposals and MUST be calibrated
    after completing the 10-session screening experiment.
    """

    calibration_status: str = "PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION"

    # Previous EOD Daily High-Low Range % of close (provisional; requires calibration)
    eod_range_pct_low_max: float = 0.60
    eod_range_pct_high_min: float = 1.40

    # Annualized Realized Volatility % (provisional; requires calibration)
    rv_pct_low_max: float = 10.0
    rv_pct_high_min: float = 20.0

    # Morning RV / EOD RV expansion ratio (provisional; requires calibration)
    rv_expansion_ratio_high_min: float = 1.50
    rv_contraction_ratio_low_max: float = 0.70

    # Opening gap magnitude % vs previous EOD close (provisional; requires calibration)
    gap_pct_low_max: float = 0.20
    gap_pct_high_min: float = 0.65

    # India VIX level & daily % change (optional; provisional; requires calibration)
    vix_low_max: float = 12.0
    vix_high_min: float = 18.0
    vix_surge_pct_high_min: float = 6.0

    # ATM IV % level & EOD-to-morning vol-point delta (optional; requires calibration)
    atm_iv_low_max: float = 11.0
    atm_iv_high_min: float = 20.0
    iv_expansion_pts_high_min: float = 1.50
    iv_contraction_pts_low_max: float = -1.50

    # Minimum distinct evidence families (and raw metrics) required to avoid INSUFFICIENT DATA
    min_required_metrics: int = 2
    min_distinct_families: int = 2

    # Annualization factor: 252 trading days * 375 market minutes (75 5-min or 125 3-min bars/day)
    trading_days_per_year: int = 252
    market_minutes_per_day: int = 375


@dataclass(frozen=True)
class ShadowObserverConfig:
    """Isolated runtime configuration for the P1 Shadow Observer."""

    instruments: Tuple[str, ...] = SUPPORTED_INSTRUMENTS
    data_root: str = DEFAULT_SHADOW_DATA_ROOT
    experiment_target_sessions: int = 10

    # Observation & RV calculation window boundaries (IST)
    # Morning snapshot window (09:20-09:30) is distinct from RV bar window (09:15-09:30).
    morning_window_start: datetime.time = datetime.time(9, 20, 0)
    morning_window_end: datetime.time = datetime.time(9, 30, 0)
    morning_rv_window_start: datetime.time = datetime.time(9, 15, 0)
    morning_rv_window_end: datetime.time = datetime.time(9, 30, 0)
    eod_window_start: datetime.time = datetime.time(15, 15, 0)
    eod_window_end: datetime.time = datetime.time(16, 0, 0)
    eod_rv_window_start: datetime.time = datetime.time(9, 15, 0)
    eod_rv_window_end: datetime.time = datetime.time(15, 30, 0)
    enforce_morning_window: bool = True
    enforce_eod_window: bool = True

    # Freshness and staleness limits
    max_eod_age_calendar_days: int = 5
    max_morning_staleness_sec: float = 300.0
    max_eod_staleness_sec: float = 86400.0 * 4

    # Trading calendar
    market_holidays: FrozenSet[str] = field(default_factory=lambda: DEFAULT_MARKET_HOLIDAYS)

    # Storage safety: forbid writing inside protected SwingPilot paths
    forbidden_write_prefixes: Tuple[str, ...] = (
        os.path.join(REPO_ROOT, "logs"),
        os.path.join(REPO_ROOT, "engines"),
        os.path.join(REPO_ROOT, "backups"),
    )

    # Storage lock & live collection safety guard (allow_live_api remains False during Phase 1)
    force_excl_lock: bool = False
    lock_acquire_timeout_sec: float = 30.0
    lock_release_timeout_sec: float = 1.5
    allow_live_api: bool = False
    thresholds: ThresholdCalibrationConfig = field(default_factory=ThresholdCalibrationConfig)
