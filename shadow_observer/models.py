"""Independent data models and schemas for P1 Shadow Observer."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


REGIME_HIGH_VOL = "HIGH VOLATILITY"
REGIME_NORMAL_VOL = "NORMAL VOLATILITY"
REGIME_LOW_VOL = "LOW VOLATILITY"
REGIME_INSUFFICIENT = "INSUFFICIENT DATA"

VALID_REGIMES = (
    REGIME_HIGH_VOL,
    REGIME_NORMAL_VOL,
    REGIME_LOW_VOL,
    REGIME_INSUFFICIENT,
)

RESEARCH_DISCLAIMER = "RESEARCH_OBSERVATION_ONLY_NOT_A_TRADING_SIGNAL_OR_CE_PE_RECOMMENDATION"


@dataclass
class OHLCVBar:
    """Single OHLCV bar used to compute range and realized volatility."""

    timestamp_ist: str
    open: float
    high: float
    low: float
    close: float
    volume: Optional[float] = None


@dataclass
class FuturesContext:
    """Optional index futures context if reliably available."""

    symbol: str
    exchange: str
    close: float
    basis_points: Optional[float] = None
    basis_pct: Optional[float] = None
    volume: Optional[float] = None


@dataclass
class EODSnapshot:
    """Previous trading-day End-Of-Day market volatility snapshot."""

    instrument: str
    trading_date: str
    collected_at_ist: str
    source_timestamp_ist: Optional[str]
    index_open: float
    index_high: float
    index_low: float
    index_close: float
    daily_range_points: float
    daily_range_pct: float
    realized_vol_pct: Optional[float] = None
    rv_method: Optional[str] = None
    rv_bar_count: int = 0
    india_vix: Optional[float] = None
    india_vix_prev_close: Optional[float] = None
    india_vix_change: Optional[float] = None
    india_vix_change_pct: Optional[float] = None
    atm_strike: Optional[float] = None
    atm_iv_pct: Optional[float] = None
    expiry_date: Optional[str] = None
    dte: Optional[int] = None
    futures_context: Optional[FuturesContext] = None
    rv_window_start_ist: str = "09:15:00"
    rv_window_end_ist: str = "15:30:00"
    bars: List[OHLCVBar] = field(default_factory=list)
    provider_name: str = "offline"
    missing_optional_fields: List[str] = field(default_factory=list)
    raw_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def content_hash(self) -> str:
        payload = self.to_dict()
        payload.pop("collected_at_ist", None)
        encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass
class MorningSnapshot:
    """Next trading-day 9:20-9:30 AM IST morning volatility snapshot."""

    instrument: str
    trading_date: str
    prev_eod_date: str
    window_start_ist: str
    window_end_ist: str
    collected_at_ist: str
    source_timestamp_ist: Optional[str]
    open_price: float
    morning_high: float
    morning_low: float
    morning_price: float
    opening_gap_points: float
    opening_gap_pct: float
    initial_volume: Optional[float] = None
    volume_source: str = "unavailable"
    morning_realized_vol_pct: Optional[float] = None
    rv_bar_count: int = 0
    india_vix: Optional[float] = None
    india_vix_change_from_eod_pct: Optional[float] = None
    atm_strike: Optional[float] = None
    atm_ce_symbol: Optional[str] = None
    atm_pe_symbol: Optional[str] = None
    atm_ce_premium: Optional[float] = None
    atm_pe_premium: Optional[float] = None
    atm_straddle_premium: Optional[float] = None
    atm_straddle_pct_of_spot: Optional[float] = None
    atm_iv_pct: Optional[float] = None
    iv_change_from_eod_pts: Optional[float] = None
    iv_change_from_eod_pct: Optional[float] = None
    iv_direction: str = "UNAVAILABLE"
    expiry_date: Optional[str] = None
    dte: Optional[int] = None
    rv_window_start_ist: str = "09:15:00"
    rv_window_end_ist: str = "09:30:00"
    bars: List[OHLCVBar] = field(default_factory=list)
    provider_name: str = "offline"
    missing_optional_fields: List[str] = field(default_factory=list)
    raw_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def content_hash(self) -> str:
        payload = self.to_dict()
        payload.pop("collected_at_ist", None)
        encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass
class ValidationResult:
    """Outcome of data quality, OHLCV, calendar, and freshness checks."""

    is_valid: bool
    eligible_session: bool
    status_code: str
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    stale_fields: List[str] = field(default_factory=list)
    missing_optional_fields: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RuleEvaluation:
    """Transparent record of a single classification rule evaluation."""

    rule_id: str
    metric_name: str
    observed_value: Optional[float]
    threshold_summary: str
    vote: str  # HIGH | NORMAL | LOW | UNAVAILABLE
    family_id: str = ""
    requires_calibration: bool = True
    rationale: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FamilyEvaluation:
    """Consolidated vote for a distinct volatility evidence family (not assumed statistically independent)."""

    family_id: str
    vote: str  # HIGH | NORMAL | LOW | UNAVAILABLE
    contributing_rules: List[str] = field(default_factory=list)
    dependence_note: str = ""
    rationale: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ClassificationResult:
    """Transparent EOD-to-Morning volatility regime research classification."""

    instrument: str
    trading_date: str
    prev_eod_date: str
    regime: str
    confidence: str
    confidence_explanation: str = ""
    summary_reasons: List[str] = field(default_factory=list)
    available_metrics: List[str] = field(default_factory=list)
    missing_optional_metrics: List[str] = field(default_factory=list)
    rule_trace: List[RuleEvaluation] = field(default_factory=list)
    family_votes: List[FamilyEvaluation] = field(default_factory=list)
    distinct_families_count: int = 0
    evidence_status: str = "FULL_EVIDENCE"
    comparison_metrics: Dict[str, Any] = field(default_factory=dict)
    calibration_status: str = "PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION"
    research_disclaimer: str = RESEARCH_DISCLAIMER

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
