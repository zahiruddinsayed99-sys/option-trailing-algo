"""Transparent, rule-based EOD-to-Morning volatility context classifier."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from shadow_observer.config import ShadowObserverConfig, ThresholdCalibrationConfig
from shadow_observer.metrics import is_finite_number
from shadow_observer.models import (
    REGIME_HIGH_VOL,
    REGIME_INSUFFICIENT,
    REGIME_LOW_VOL,
    REGIME_NORMAL_VOL,
    RESEARCH_DISCLAIMER,
    ClassificationResult,
    EODSnapshot,
    MorningSnapshot,
    RuleEvaluation,
    ValidationResult,
)


def _evaluate_band(
    rule_id: str,
    metric_name: str,
    value: Optional[float],
    low_max: float,
    high_min: float,
    unit: str,
    rationale: str,
) -> RuleEvaluation:
    """Evaluates a value against [low_max, high_min] bands uniformly."""
    thresh = f"LOW < {low_max}{unit}; NORMAL [{low_max}{unit}, {high_min}{unit}); HIGH >= {high_min}{unit}"
    if value is None or not is_finite_number(value):
        return RuleEvaluation(
            rule_id=rule_id,
            metric_name=metric_name,
            observed_value=None,
            threshold_summary=thresh,
            vote="UNAVAILABLE",
            requires_calibration=True,
            rationale=rationale,
        )
    v = float(value)
    if v >= high_min:
        vote = "HIGH"
    elif v < low_max:
        vote = "LOW"
    else:
        vote = "NORMAL"
    return RuleEvaluation(
        rule_id=rule_id,
        metric_name=metric_name,
        observed_value=round(v, 4),
        threshold_summary=thresh,
        vote=vote,
        requires_calibration=True,
        rationale=rationale,
    )


class VolatilityClassifier:
    """Classifies morning volatility context relative to previous EOD conditions."""

    def __init__(self, cfg: ShadowObserverConfig) -> None:
        self.cfg = cfg
        self.t: ThresholdCalibrationConfig = cfg.thresholds

    def classify(
        self,
        eod: Optional[EODSnapshot],
        morning: Optional[MorningSnapshot],
        validation: ValidationResult,
    ) -> ClassificationResult:
        instrument = (
            morning.instrument
            if morning is not None
            else (eod.instrument if eod is not None else "UNKNOWN")
        )
        m_date = morning.trading_date if morning is not None else "UNKNOWN"
        e_date = eod.trading_date if eod is not None else "UNKNOWN"

        if not validation.is_valid or not validation.eligible_session or eod is None or morning is None:
            return ClassificationResult(
                instrument=instrument,
                trading_date=m_date,
                prev_eod_date=e_date,
                regime=REGIME_INSUFFICIENT,
                confidence="NONE",
                summary_reasons=[f"Validation gate failed ({validation.status_code})"] + list(validation.errors),
                available_metrics=[],
                missing_optional_metrics=list(validation.missing_optional_fields),
                rule_trace=[],
                comparison_metrics={},
                calibration_status=self.t.calibration_status,
                research_disclaimer=RESEARCH_DISCLAIMER,
            )

        rules: List[RuleEvaluation] = []

        # 1. Previous EOD Daily Range %
        rules.append(
            _evaluate_band(
                rule_id="R1_EOD_RANGE_PCT",
                metric_name="eod_daily_range_pct",
                value=eod.daily_range_pct,
                low_max=self.t.eod_range_pct_low_max,
                high_min=self.t.eod_range_pct_high_min,
                unit="%",
                rationale="Provisional index daily high-low range band; requires 10-session empirical calibration.",
            )
        )

        # 2. Previous EOD Realized Volatility %
        rules.append(
            _evaluate_band(
                rule_id="R2_EOD_RV_PCT",
                metric_name="eod_realized_vol_pct",
                value=eod.realized_vol_pct,
                low_max=self.t.rv_pct_low_max,
                high_min=self.t.rv_pct_high_min,
                unit="%",
                rationale="Provisional annualized EOD realized vol band; requires 10-session calibration.",
            )
        )

        # 3. Morning Opening Gap Magnitude %
        abs_gap_pct = abs(float(morning.opening_gap_pct))
        rules.append(
            _evaluate_band(
                rule_id="R3_OPENING_GAP_ABS_PCT",
                metric_name="abs_opening_gap_pct",
                value=abs_gap_pct,
                low_max=self.t.gap_pct_low_max,
                high_min=self.t.gap_pct_high_min,
                unit="%",
                rationale="Provisional overnight gap magnitude vs previous EOD close; requires calibration.",
            )
        )

        # 4. Morning Realized Volatility %
        rules.append(
            _evaluate_band(
                rule_id="R4_MORNING_RV_PCT",
                metric_name="morning_realized_vol_pct",
                value=morning.morning_realized_vol_pct,
                low_max=self.t.rv_pct_low_max,
                high_min=self.t.rv_pct_high_min,
                unit="%",
                rationale="Provisional 09:15-09:30 IST annualized realized vol band; sensitive to short window noise.",
            )
        )

        # 5. Morning-to-EOD RV Ratio (optional; only when both RV metrics exist)
        rv_ratio: Optional[float] = None
        if (
            eod.realized_vol_pct is not None
            and eod.realized_vol_pct > 0
            and morning.morning_realized_vol_pct is not None
        ):
            rv_ratio = round(morning.morning_realized_vol_pct / eod.realized_vol_pct, 4)
        rules.append(
            _evaluate_band(
                rule_id="R5_RV_MORNING_TO_EOD_RATIO",
                metric_name="rv_morning_to_eod_ratio",
                value=rv_ratio,
                low_max=self.t.rv_contraction_ratio_low_max,
                high_min=self.t.rv_expansion_ratio_high_min,
                unit="x",
                rationale="Compares morning RV intensity against previous EOD baseline; requires calibration.",
            )
        )

        # 6. India VIX Level & Surge (optional)
        vix_val = morning.india_vix if morning.india_vix is not None else eod.india_vix
        vix_rule = _evaluate_band(
            rule_id="R6_INDIA_VIX_LEVEL",
            metric_name="india_vix",
            value=vix_val,
            low_max=self.t.vix_low_max,
            high_min=self.t.vix_high_min,
            unit="",
            rationale="Provisional India VIX regime band; optional when feed omits VIX.",
        )
        if (
            vix_rule.vote != "HIGH"
            and morning.india_vix_change_from_eod_pct is not None
            and morning.india_vix_change_from_eod_pct >= self.t.vix_surge_pct_high_min
        ):
            vix_rule = RuleEvaluation(
                rule_id="R6_INDIA_VIX_LEVEL",
                metric_name="india_vix",
                observed_value=vix_rule.observed_value,
                threshold_summary=f"{vix_rule.threshold_summary}; or VIX surge >= +{self.t.vix_surge_pct_high_min}%",
                vote="HIGH",
                requires_calibration=True,
                rationale=f"India VIX surged +{morning.india_vix_change_from_eod_pct:.2f}% from EOD.",
            )
        rules.append(vix_rule)

        # 7. ATM Implied Volatility Level & EOD-to-Morning Expansion (optional)
        iv_val = morning.atm_iv_pct if morning.atm_iv_pct is not None else eod.atm_iv_pct
        iv_rule = _evaluate_band(
            rule_id="R7_ATM_IV_PCT",
            metric_name="atm_iv_pct",
            value=iv_val,
            low_max=self.t.atm_iv_low_max,
            high_min=self.t.atm_iv_high_min,
            unit="%",
            rationale="Provisional ATM IV band; optional when option-chain IV is unavailable.",
        )
        if iv_rule.vote != "HIGH" and morning.iv_change_from_eod_pts is not None:
            if morning.iv_change_from_eod_pts >= self.t.iv_expansion_pts_high_min:
                iv_rule = RuleEvaluation(
                    rule_id="R7_ATM_IV_PCT",
                    metric_name="atm_iv_pct",
                    observed_value=iv_rule.observed_value,
                    threshold_summary=f"{iv_rule.threshold_summary}; or IV expansion >= +{self.t.iv_expansion_pts_high_min} pts",
                    vote="HIGH",
                    requires_calibration=True,
                    rationale=f"ATM IV expanded +{morning.iv_change_from_eod_pts:.2f} vol pts vs EOD.",
                )
            elif (
                iv_rule.vote == "NORMAL"
                and morning.iv_change_from_eod_pts <= self.t.iv_contraction_pts_low_max
            ):
                iv_rule = RuleEvaluation(
                    rule_id="R7_ATM_IV_PCT",
                    metric_name="atm_iv_pct",
                    observed_value=iv_rule.observed_value,
                    threshold_summary=f"{iv_rule.threshold_summary}; or IV contraction <= {self.t.iv_contraction_pts_low_max} pts",
                    vote="LOW",
                    requires_calibration=True,
                    rationale=f"ATM IV contracted {morning.iv_change_from_eod_pts:.2f} vol pts vs EOD.",
                )
        rules.append(iv_rule)

        evaluated = [r for r in rules if r.vote != "UNAVAILABLE"]
        available_metrics = [r.metric_name for r in evaluated]
        missing_optional = [r.metric_name for r in rules if r.vote == "UNAVAILABLE"]

        comparison_metrics: Dict[str, Any] = {
            "eod_close": eod.index_close,
            "eod_range_points": eod.daily_range_points,
            "eod_range_pct": eod.daily_range_pct,
            "eod_realized_vol_pct": eod.realized_vol_pct,
            "morning_open": morning.open_price,
            "morning_price": morning.morning_price,
            "opening_gap_points": morning.opening_gap_points,
            "opening_gap_pct": morning.opening_gap_pct,
            "morning_realized_vol_pct": morning.morning_realized_vol_pct,
            "rv_morning_to_eod_ratio": rv_ratio,
            "eod_india_vix": eod.india_vix,
            "morning_india_vix": morning.india_vix,
            "india_vix_change_from_eod_pct": morning.india_vix_change_from_eod_pct,
            "eod_atm_iv_pct": eod.atm_iv_pct,
            "morning_atm_iv_pct": morning.atm_iv_pct,
            "iv_change_from_eod_pts": morning.iv_change_from_eod_pts,
            "iv_direction": morning.iv_direction,
            "atm_straddle_premium": morning.atm_straddle_premium,
            "atm_straddle_pct_of_spot": morning.atm_straddle_pct_of_spot,
            "expiry_date": morning.expiry_date,
            "dte": morning.dte,
        }

        if len(evaluated) < self.t.min_required_metrics:
            return ClassificationResult(
                instrument=instrument,
                trading_date=m_date,
                prev_eod_date=e_date,
                regime=REGIME_INSUFFICIENT,
                confidence="NONE",
                summary_reasons=[
                    f"Only {len(evaluated)} volatility metric(s) available; minimum {self.t.min_required_metrics} required"
                ],
                available_metrics=available_metrics,
                missing_optional_metrics=missing_optional,
                rule_trace=rules,
                comparison_metrics=comparison_metrics,
                calibration_status=self.t.calibration_status,
                research_disclaimer=RESEARCH_DISCLAIMER,
            )

        high_votes = sum(1 for r in evaluated if r.vote == "HIGH")
        low_votes = sum(1 for r in evaluated if r.vote == "LOW")
        normal_votes = sum(1 for r in evaluated if r.vote == "NORMAL")
        total_votes = len(evaluated)

        # Transparent deterministic aggregation rule:
        # 1. >=2 HIGH metrics (or >=50% HIGH when fewer than 4 metrics) -> HIGH VOLATILITY
        # 2. 0 HIGH metrics and strictly more LOW than NORMAL (at least >=50% LOW) -> LOW VOLATILITY
        # 3. Otherwise -> NORMAL VOLATILITY
        if high_votes >= 2 or (high_votes >= 1 and high_votes * 2 >= total_votes and low_votes == 0):
            regime = REGIME_HIGH_VOL
            top_votes = high_votes
        elif high_votes == 0 and low_votes * 2 >= total_votes and low_votes > normal_votes:
            regime = REGIME_LOW_VOL
            top_votes = low_votes
        else:
            regime = REGIME_NORMAL_VOL
            top_votes = max(normal_votes, total_votes - high_votes - low_votes)

        completeness_ratio = total_votes / len(rules)
        agreement_ratio = top_votes / total_votes
        if completeness_ratio >= 0.70 and agreement_ratio >= 0.60:
            confidence = "HIGH"
        elif completeness_ratio >= 0.40 and agreement_ratio >= 0.45:
            confidence = "MEDIUM"
        else:
            confidence = "LOW"

        summary_reasons = [
            f"Votes across {total_votes}/{len(rules)} metrics: HIGH={high_votes}, NORMAL={normal_votes}, LOW={low_votes}.",
            f"EOD range={eod.daily_range_pct:.2f}%, gap={morning.opening_gap_pct:+.2f}%, IV={morning.iv_direction}.",
        ]
        if missing_optional:
            summary_reasons.append(f"Unavailable optional metrics: {', '.join(missing_optional)}.")

        return ClassificationResult(
            instrument=instrument,
            trading_date=m_date,
            prev_eod_date=e_date,
            regime=regime,
            confidence=confidence,
            summary_reasons=summary_reasons,
            available_metrics=available_metrics,
            missing_optional_metrics=missing_optional,
            rule_trace=rules,
            comparison_metrics=comparison_metrics,
            calibration_status=self.t.calibration_status,
            research_disclaimer=RESEARCH_DISCLAIMER,
        )
