"""Transparent, rule-based EOD-to-Morning volatility context classifier.

Accounts for statistical/mathematical dependence between correlated rules:
  - Family 1 (EOD_PRICE_VOLATILITY): R1 (Daily Range %) + R2 (EOD Realized Vol %)
  - Family 2 (OPENING_GAP): R3 (|Opening Gap %|)
  - Family 3 (MORNING_INTRADAY_VOL): R4 (Morning RV %) + R5 (Morning/EOD RV Ratio)
  - Family 4 (INDIA_VIX): R6 (India VIX level / surge %)
  - Family 5 (ATM_IV): R7 (ATM IV % / EOD-to-Morning shift)
"""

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
    FamilyEvaluation,
    MorningSnapshot,
    RuleEvaluation,
    ValidationResult,
)

_VOTE_SCORE = {"LOW": -1.0, "NORMAL": 0.0, "HIGH": 1.0}


def _evaluate_band(
    rule_id: str,
    metric_name: str,
    family_id: str,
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
            family_id=family_id,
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
        family_id=family_id,
        requires_calibration=True,
        rationale=rationale,
    )


def _consolidate_eod_family(r1: RuleEvaluation, r2: RuleEvaluation) -> FamilyEvaluation:
    """Consolidates correlated EOD price-volatility rules (R1 range % + R2 RV %) into 1 vote."""
    avail = [r for r in (r1, r2) if r.vote != "UNAVAILABLE"]
    if not avail:
        return FamilyEvaluation(
            family_id="EOD_PRICE_VOLATILITY",
            vote="UNAVAILABLE",
            contributing_rules=[],
            dependence_note="R1 and R2 both measure prior-day price volatility; neither available.",
            rationale="Unavailable.",
        )
    if len(avail) == 1:
        only = avail[0]
        return FamilyEvaluation(
            family_id="EOD_PRICE_VOLATILITY",
            vote=only.vote,
            contributing_rules=[only.rule_id],
            dependence_note="Single available rule in EOD_PRICE_VOLATILITY family (weight=1 family).",
            rationale=f"Consolidated from {only.rule_id}={only.vote}.",
        )
    mean_score = sum(_VOTE_SCORE[r.vote] for r in avail) / len(avail)
    if mean_score >= 0.5:
        vote = "HIGH"
    elif mean_score <= -0.5:
        vote = "LOW"
    else:
        vote = "NORMAL"
    note = (
        "R1 (range %) and R2 (EOD RV %) measure closely related prior-day price volatility; "
        f"consolidated into 1 distinct evidence family vote (R1={r1.vote}, R2={r2.vote}, mean_score={mean_score:+.2f})."
    )
    return FamilyEvaluation(
        family_id="EOD_PRICE_VOLATILITY",
        vote=vote,
        contributing_rules=[r1.rule_id, r2.rule_id],
        dependence_note=note,
        rationale=f"EOD price volatility consolidated to {vote}.",
    )


def _consolidate_morning_rv_family(r4: RuleEvaluation, r5: RuleEvaluation) -> FamilyEvaluation:
    """Consolidates mathematically dependent R4 (Morning RV) and R5 (Morning/EOD RV Ratio) into 1 vote."""
    if r4.vote == "UNAVAILABLE":
        return FamilyEvaluation(
            family_id="MORNING_INTRADAY_VOL",
            vote="UNAVAILABLE",
            contributing_rules=[],
            dependence_note="R5 (Morning/EOD RV ratio) depends mathematically on R4 (Morning RV); unavailable without R4.",
            rationale="Unavailable without Morning RV (R4).",
        )
    if r5.vote == "UNAVAILABLE":
        return FamilyEvaluation(
            family_id="MORNING_INTRADAY_VOL",
            vote=r4.vote,
            contributing_rules=[r4.rule_id],
            dependence_note="Morning RV (R4) without EOD RV ratio (R5); weight=1 family.",
            rationale=f"Consolidated from R4={r4.vote}.",
        )

    # R4 sets absolute morning RV regime; R5 acts as a non-double-counted relative-expansion modifier.
    if r4.vote == "HIGH":
        vote = "HIGH"
    elif r4.vote == "NORMAL" and r5.vote == "HIGH":
        vote = "HIGH"
    elif r4.vote == "LOW" and r5.vote == "HIGH":
        vote = "NORMAL"
    else:
        vote = r4.vote

    note = (
        f"R5=R4/R2 is mathematically dependent on R4; consolidated into 1 family vote "
        f"(R4={r4.vote}, R5_modifier={r5.vote} -> {vote})."
    )
    return FamilyEvaluation(
        family_id="MORNING_INTRADAY_VOL",
        vote=vote,
        contributing_rules=[r4.rule_id, r5.rule_id],
        dependence_note=note,
        rationale=f"Morning intraday volatility consolidated to {vote}.",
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
                confidence_explanation=f"Validation gate failed ({validation.status_code}); no regime classified.",
                summary_reasons=[f"Validation gate failed ({validation.status_code})"] + list(validation.errors),
                available_metrics=[],
                missing_optional_metrics=list(validation.missing_optional_fields),
                rule_trace=[],
                family_votes=[],
                distinct_families_count=0,
                evidence_status="INSUFFICIENT_EVIDENCE",
                comparison_metrics={},
                calibration_status=self.t.calibration_status,
                research_disclaimer=RESEARCH_DISCLAIMER,
            )

        # 1. Evaluate R1-R7 transparently
        r1 = _evaluate_band(
            rule_id="R1_EOD_RANGE_PCT",
            metric_name="eod_daily_range_pct",
            family_id="EOD_PRICE_VOLATILITY",
            value=eod.daily_range_pct,
            low_max=self.t.eod_range_pct_low_max,
            high_min=self.t.eod_range_pct_high_min,
            unit="%",
            rationale="Provisional index daily high-low range band; requires 10-session empirical calibration.",
        )
        r2 = _evaluate_band(
            rule_id="R2_EOD_RV_PCT",
            metric_name="eod_realized_vol_pct",
            family_id="EOD_PRICE_VOLATILITY",
            value=eod.realized_vol_pct,
            low_max=self.t.rv_pct_low_max,
            high_min=self.t.rv_pct_high_min,
            unit="%",
            rationale="Provisional annualized EOD realized vol band; requires 10-session calibration.",
        )
        r3 = _evaluate_band(
            rule_id="R3_OPENING_GAP_ABS_PCT",
            metric_name="abs_opening_gap_pct",
            family_id="OPENING_GAP",
            value=abs(float(morning.opening_gap_pct)),
            low_max=self.t.gap_pct_low_max,
            high_min=self.t.gap_pct_high_min,
            unit="%",
            rationale="Provisional overnight gap magnitude vs previous EOD close; requires calibration.",
        )
        r4 = _evaluate_band(
            rule_id="R4_MORNING_RV_PCT",
            metric_name="morning_realized_vol_pct",
            family_id="MORNING_INTRADAY_VOL",
            value=morning.morning_realized_vol_pct,
            low_max=self.t.rv_pct_low_max,
            high_min=self.t.rv_pct_high_min,
            unit="%",
            rationale="Provisional 09:15-09:30 IST annualized realized vol band; sensitive to short window noise.",
        )
        rv_ratio: Optional[float] = None
        if (
            eod.realized_vol_pct is not None
            and eod.realized_vol_pct > 0
            and morning.morning_realized_vol_pct is not None
        ):
            rv_ratio = round(morning.morning_realized_vol_pct / eod.realized_vol_pct, 4)
        r5 = _evaluate_band(
            rule_id="R5_RV_MORNING_TO_EOD_RATIO",
            metric_name="rv_morning_to_eod_ratio",
            family_id="MORNING_INTRADAY_VOL",
            value=rv_ratio,
            low_max=self.t.rv_contraction_ratio_low_max,
            high_min=self.t.rv_expansion_ratio_high_min,
            unit="x",
            rationale="Morning-to-EOD RV ratio (mathematically dependent on R4/R2); modifier in MORNING_INTRADAY_VOL family.",
        )

        vix_val = morning.india_vix if morning.india_vix is not None else eod.india_vix
        r6 = _evaluate_band(
            rule_id="R6_INDIA_VIX_LEVEL",
            metric_name="india_vix",
            family_id="INDIA_VIX",
            value=vix_val,
            low_max=self.t.vix_low_max,
            high_min=self.t.vix_high_min,
            unit="",
            rationale="Provisional India VIX regime band; optional when feed omits VIX.",
        )
        if (
            r6.vote != "HIGH"
            and morning.india_vix_change_from_eod_pct is not None
            and morning.india_vix_change_from_eod_pct >= self.t.vix_surge_pct_high_min
        ):
            r6 = RuleEvaluation(
                rule_id="R6_INDIA_VIX_LEVEL",
                metric_name="india_vix",
                observed_value=r6.observed_value,
                threshold_summary=f"{r6.threshold_summary}; or VIX surge >= +{self.t.vix_surge_pct_high_min}%",
                vote="HIGH",
                family_id="INDIA_VIX",
                requires_calibration=True,
                rationale=f"India VIX surged +{morning.india_vix_change_from_eod_pct:.2f}% from EOD.",
            )

        iv_val = morning.atm_iv_pct if morning.atm_iv_pct is not None else eod.atm_iv_pct
        r7 = _evaluate_band(
            rule_id="R7_ATM_IV_PCT",
            metric_name="atm_iv_pct",
            family_id="ATM_IV",
            value=iv_val,
            low_max=self.t.atm_iv_low_max,
            high_min=self.t.atm_iv_high_min,
            unit="%",
            rationale="Provisional ATM IV band; optional when option-chain IV is unavailable.",
        )
        if r7.vote != "HIGH" and morning.iv_change_from_eod_pts is not None:
            if morning.iv_change_from_eod_pts >= self.t.iv_expansion_pts_high_min:
                r7 = RuleEvaluation(
                    rule_id="R7_ATM_IV_PCT",
                    metric_name="atm_iv_pct",
                    observed_value=r7.observed_value,
                    threshold_summary=f"{r7.threshold_summary}; or IV expansion >= +{self.t.iv_expansion_pts_high_min} pts",
                    vote="HIGH",
                    family_id="ATM_IV",
                    requires_calibration=True,
                    rationale=f"ATM IV expanded +{morning.iv_change_from_eod_pts:.2f} vol pts vs EOD.",
                )
            elif (
                r7.vote == "NORMAL"
                and morning.iv_change_from_eod_pts <= self.t.iv_contraction_pts_low_max
            ):
                r7 = RuleEvaluation(
                    rule_id="R7_ATM_IV_PCT",
                    metric_name="atm_iv_pct",
                    observed_value=r7.observed_value,
                    threshold_summary=f"{r7.threshold_summary}; or IV contraction <= {self.t.iv_contraction_pts_low_max} pts",
                    vote="LOW",
                    family_id="ATM_IV",
                    requires_calibration=True,
                    rationale=f"ATM IV contracted {morning.iv_change_from_eod_pts:.2f} vol pts vs EOD.",
                )

        rules: List[RuleEvaluation] = [r1, r2, r3, r4, r5, r6, r7]
        evaluated_rules = [r for r in rules if r.vote != "UNAVAILABLE"]
        available_metrics = [r.metric_name for r in evaluated_rules]
        missing_optional = [r.metric_name for r in rules if r.vote == "UNAVAILABLE"]

        # 2. Consolidate mechanically/directly related rules into 5 distinct evidence families
        #    (Note: distinct evidence families are NOT assumed statistically independent.)
        family_votes: List[FamilyEvaluation] = [
            _consolidate_eod_family(r1, r2),
            FamilyEvaluation(
                family_id="OPENING_GAP",
                vote=r3.vote,
                contributing_rules=[r3.rule_id] if r3.vote != "UNAVAILABLE" else [],
                dependence_note="Overnight gap evidence family (still cross-correlated with broader market volatility).",
                rationale=f"Opening gap magnitude vote={r3.vote}.",
            ),
            _consolidate_morning_rv_family(r4, r5),
            FamilyEvaluation(
                family_id="INDIA_VIX",
                vote=r6.vote,
                contributing_rules=[r6.rule_id] if r6.vote != "UNAVAILABLE" else [],
                dependence_note="Market-wide implied volatility evidence family (cross-correlated with realized vol and ATM IV).",
                rationale=f"India VIX vote={r6.vote}." if r6.vote != "UNAVAILABLE" else "Unavailable.",
            ),
            FamilyEvaluation(
                family_id="ATM_IV",
                vote=r7.vote,
                contributing_rules=[r7.rule_id] if r7.vote != "UNAVAILABLE" else [],
                dependence_note="Option-chain ATM implied volatility evidence family (cross-correlated with VIX and gap).",
                rationale=f"ATM IV vote={r7.vote}." if r7.vote != "UNAVAILABLE" else "Unavailable.",
            ),
        ]
        active_families = [f for f in family_votes if f.vote != "UNAVAILABLE"]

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

        min_fams = max(1, int(self.t.min_distinct_families))
        min_metrics = max(1, int(self.t.min_required_metrics))
        if len(active_families) < min_fams or len(evaluated_rules) < min_metrics:
            return ClassificationResult(
                instrument=instrument,
                trading_date=m_date,
                prev_eod_date=e_date,
                regime=REGIME_INSUFFICIENT,
                confidence="NONE",
                confidence_explanation=(
                    f"Insufficient distinct evidence: {len(active_families)}/{len(family_votes)} distinct families "
                    f"(min {min_fams}) and {len(evaluated_rules)}/{len(rules)} metrics (min {min_metrics})."
                ),
                summary_reasons=[
                    f"Only {len(active_families)} distinct evidence family/families ({len(evaluated_rules)} metrics) available; "
                    f"minimum {min_fams} families and {min_metrics} metrics required."
                ],
                available_metrics=available_metrics,
                missing_optional_metrics=missing_optional,
                rule_trace=rules,
                family_votes=family_votes,
                distinct_families_count=len(active_families),
                evidence_status="INSUFFICIENT_EVIDENCE",
                comparison_metrics=comparison_metrics,
                calibration_status=self.t.calibration_status,
                research_disclaimer=RESEARCH_DISCLAIMER,
            )

        high_fams = sum(1 for f in active_families if f.vote == "HIGH")
        low_fams = sum(1 for f in active_families if f.vote == "LOW")
        normal_fams = sum(1 for f in active_families if f.vote == "NORMAL")
        total_fams = len(active_families)

        if high_fams >= 2 or (high_fams >= 1 and high_fams * 2 >= total_fams and low_fams == 0):
            regime = REGIME_HIGH_VOL
            top_fams = high_fams
        elif high_fams == 0 and low_fams * 2 >= total_fams and low_fams > normal_fams:
            regime = REGIME_LOW_VOL
            top_fams = low_fams
        else:
            regime = REGIME_NORMAL_VOL
            top_fams = max(normal_fams, total_fams - high_fams - low_fams)

        agreement_ratio = top_fams / total_fams
        has_extreme_conflict = high_fams > 0 and low_fams > 0
        if total_fams <= 2:
            evidence_status = "LIMITED_EVIDENCE"
            confidence = "LOW"
            conflict_note = (
                f"LIMITED_EVIDENCE: Only {total_fams}/{len(family_votes)} distinct evidence families active "
                f"({len(evaluated_rules)}/{len(rules)} rules); minimum-evidence classification is NOT equivalent "
                "to a full 5-family observation."
            )
        elif total_fams == 3:
            evidence_status = "PARTIAL_EVIDENCE"
            if has_extreme_conflict and agreement_ratio < 0.60:
                confidence = "LOW"
                conflict_note = "PARTIAL_EVIDENCE with opposing HIGH and LOW family signals reduced confidence to LOW."
            elif agreement_ratio >= 0.50:
                confidence = "MEDIUM"
                conflict_note = "PARTIAL_EVIDENCE: 3/5 distinct families active (2 families unavailable)."
            else:
                confidence = "LOW"
                conflict_note = "PARTIAL_EVIDENCE with partial disagreement across 3 active families."
        else:
            evidence_status = "FULL_EVIDENCE"
            if has_extreme_conflict and agreement_ratio < 0.60:
                confidence = "LOW"
                conflict_note = "Opposing HIGH and LOW family signals reduced confidence to LOW."
            elif agreement_ratio >= 0.60 and not has_extreme_conflict:
                confidence = "HIGH"
                conflict_note = "Strong evidence coverage (>=4/5 distinct families) and >=60% agreement without HIGH/LOW conflict."
            elif agreement_ratio >= 0.50:
                confidence = "MEDIUM"
                conflict_note = "Partial disagreement across available distinct families."
            else:
                confidence = "LOW"
                conflict_note = (
                    "Opposing HIGH/LOW signals or sparse disagreement across families."
                    if has_extreme_conflict
                    else "Limited agreement across families."
                )

        confidence_explanation = (
            f"{confidence} ({evidence_status}): {total_fams}/{len(family_votes)} distinct evidence families active "
            f"(HIGH={high_fams}, NORMAL={normal_fams}, LOW={low_fams}; "
            f"agreement={top_fams}/{total_fams}={agreement_ratio:.0%}). {conflict_note} "
            "Distinct evidence families are not assumed statistically independent; "
            "thresholds remain provisional pending 10-session calibration."
        )

        summary_reasons = [
            f"Distinct evidence family votes ({total_fams}/{len(family_votes)}, {evidence_status}): HIGH={high_fams}, NORMAL={normal_fams}, LOW={low_fams}.",
            f"Raw rules ({len(evaluated_rules)}/{len(rules)}): EOD range={eod.daily_range_pct:.2f}%, gap={morning.opening_gap_pct:+.2f}%, IV={morning.iv_direction}.",
        ]
        if evidence_status == "LIMITED_EVIDENCE":
            summary_reasons.append(
                f"LIMITED_EVIDENCE warning: only {total_fams}/5 families available; do not treat as equivalent to 5-family coverage."
            )
        if missing_optional:
            summary_reasons.append(f"Unavailable optional metrics: {', '.join(missing_optional)}.")

        return ClassificationResult(
            instrument=instrument,
            trading_date=m_date,
            prev_eod_date=e_date,
            regime=regime,
            confidence=confidence,
            confidence_explanation=confidence_explanation,
            summary_reasons=summary_reasons,
            available_metrics=available_metrics,
            missing_optional_metrics=missing_optional,
            rule_trace=rules,
            family_votes=family_votes,
            distinct_families_count=total_fams,
            evidence_status=evidence_status,
            comparison_metrics=comparison_metrics,
            calibration_status=self.t.calibration_status,
            research_disclaimer=RESEARCH_DISCLAIMER,
        )
