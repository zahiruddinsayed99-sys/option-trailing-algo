"""Independent JSON, Markdown, and trader-facing report generator for P1 Shadow Observer."""

from __future__ import annotations

import datetime
from typing import Any, Dict, List

from shadow_observer.config import IST, ShadowObserverConfig
from shadow_observer.models import RESEARCH_DISCLAIMER
from shadow_observer.storage import ShadowStorage

_METRIC_REASON_LABELS = {
    "eod_realized_vol_pct": "EOD intraday bars (<3 valid) and prior daily closes (<3) unavailable",
    "morning_realized_vol_pct": "Morning intraday bars (<3 valid in 09:15-09:30 IST) unavailable",
    "rv_morning_to_eod_ratio": "Requires both EOD RV and Morning RV to be available",
    "india_vix": "India VIX not supplied in snapshot",
    "atm_iv_pct": "ATM IV % not supplied in snapshot",
}


def _resolve_provenance(outcome: Dict[str, Any]) -> str:
    m_snap = outcome.get("morning_snapshot") or {}
    e_snap = outcome.get("eod_snapshot") or {}
    m_meta = (m_snap.get("raw_metadata") or {}) if isinstance(m_snap, dict) else {}
    e_meta = (e_snap.get("raw_metadata") or {}) if isinstance(e_snap, dict) else {}
    for src in (
        outcome.get("data_provenance"),
        m_meta.get("data_source"),
        e_meta.get("data_source"),
        m_snap.get("provider_name"),
        e_snap.get("provider_name"),
    ):
        if src:
            return str(src)
    return "unknown"


def _build_instrument_trader_view(
    inst: str,
    trading_date: str,
    prev_eod_date: str,
    outcome: Dict[str, Any],
) -> Dict[str, Any]:
    cls_dict = outcome.get("classification") or {}
    val_dict = outcome.get("validation") or {}
    m_snap = outcome.get("morning_snapshot") or {}
    e_snap = outcome.get("eod_snapshot") or {}
    comp = cls_dict.get("comparison_metrics") or {}

    eod_meta = (e_snap.get("raw_metadata") or {}) if isinstance(e_snap, dict) else {}
    morn_meta = (m_snap.get("raw_metadata") or {}) if isinstance(m_snap, dict) else {}
    eod_derived = set(eod_meta.get("derived_fields") or [])
    morn_derived = set(morn_meta.get("derived_fields") or [])

    observed_values: Dict[str, Any] = {
        "eod_open": e_snap.get("index_open"),
        "eod_high": e_snap.get("index_high"),
        "eod_low": e_snap.get("index_low"),
        "eod_close": e_snap.get("index_close") if e_snap else comp.get("eod_close"),
        "eod_india_vix": e_snap.get("india_vix", comp.get("eod_india_vix")),
        "eod_atm_iv_pct": e_snap.get("atm_iv_pct", comp.get("eod_atm_iv_pct")),
        "morning_open": m_snap.get("open_price", comp.get("morning_open")),
        "morning_high": m_snap.get("morning_high"),
        "morning_low": m_snap.get("morning_low"),
        "morning_price": m_snap.get("morning_price", comp.get("morning_price")),
        "morning_india_vix": m_snap.get("india_vix", comp.get("morning_india_vix")),
        "morning_atm_iv_pct": m_snap.get("atm_iv_pct", comp.get("morning_atm_iv_pct")),
        "morning_atm_ce_premium": m_snap.get("atm_ce_premium"),
        "morning_atm_pe_premium": m_snap.get("atm_pe_premium"),
        "morning_volume_source": m_snap.get("volume_source"),
        "initial_volume": m_snap.get("initial_volume"),
    }

    calculated_values: Dict[str, Any] = {
        "eod_range_points": e_snap.get("daily_range_points", comp.get("eod_range_points")),
        "eod_range_pct": e_snap.get("daily_range_pct", comp.get("eod_range_pct")),
        "eod_realized_vol_pct": e_snap.get("realized_vol_pct", comp.get("eod_realized_vol_pct")),
        "opening_gap_points": m_snap.get("opening_gap_points", comp.get("opening_gap_points")),
        "opening_gap_pct": m_snap.get("opening_gap_pct", comp.get("opening_gap_pct")),
        "morning_realized_vol_pct": m_snap.get("morning_realized_vol_pct", comp.get("morning_realized_vol_pct")),
        "rv_morning_to_eod_ratio": comp.get("rv_morning_to_eod_ratio"),
        "india_vix_change_from_eod_pct": m_snap.get(
            "india_vix_change_from_eod_pct", comp.get("india_vix_change_from_eod_pct")
        ),
        "iv_change_from_eod_pts": m_snap.get("iv_change_from_eod_pts", comp.get("iv_change_from_eod_pts")),
        "iv_direction": m_snap.get("iv_direction", comp.get("iv_direction")),
        "atm_straddle_premium": m_snap.get("atm_straddle_premium", comp.get("atm_straddle_premium")),
        "atm_straddle_pct_of_spot": m_snap.get("atm_straddle_pct_of_spot", comp.get("atm_straddle_pct_of_spot")),
    }
    if "atm_strike" in morn_derived or "atm_strike" in eod_derived:
        calculated_values["derived_atm_strike"] = m_snap.get("atm_strike") or e_snap.get("atm_strike")
    else:
        observed_values["atm_strike"] = m_snap.get("atm_strike") or e_snap.get("atm_strike")
    if "dte" in morn_derived or "dte" in eod_derived:
        calculated_values["derived_dte"] = m_snap.get("dte") if m_snap else e_snap.get("dte")
    else:
        observed_values["dte"] = m_snap.get("dte") if m_snap else e_snap.get("dte")

    unavailable_metrics: List[Dict[str, str]] = []
    seen_unavail = set()
    for metric_name in cls_dict.get("missing_optional_metrics") or []:
        if metric_name not in seen_unavail:
            seen_unavail.add(metric_name)
            unavailable_metrics.append(
                {
                    "metric": metric_name,
                    "reason": _METRIC_REASON_LABELS.get(metric_name, "Not supplied or rejected by validation"),
                }
            )
    for opt_name in val_dict.get("missing_optional_fields") or []:
        if opt_name not in seen_unavail:
            seen_unavail.add(opt_name)
            unavailable_metrics.append(
                {
                    "metric": opt_name,
                    "reason": _METRIC_REASON_LABELS.get(opt_name, "Optional input omitted by provider"),
                }
            )

    clock_mode = str(outcome.get("execution_clock") or "WALL_CLOCK_IST")
    test_injected = (
        {"reference_now_ist": outcome.get("reference_now_ist")}
        if clock_mode == "TEST_INJECTED"
        else {}
    )

    return {
        "instrument": inst,
        "trading_date": trading_date,
        "prev_eod_date": prev_eod_date,
        "eod_timestamp_ist": outcome.get("eod_timestamp_ist") or e_snap.get("source_timestamp_ist"),
        "morning_timestamp_ist": outcome.get("morning_timestamp_ist") or m_snap.get("source_timestamp_ist"),
        "data_provenance": _resolve_provenance(outcome),
        "execution_clock": clock_mode,
        "test_injected_values": test_injected,
        "validation_status": val_dict.get("status_code", "UNKNOWN"),
        "validation_valid": bool(val_dict.get("is_valid", False)),
        "validation_errors": list(val_dict.get("errors") or []),
        "validation_warnings": list(val_dict.get("warnings") or []),
        "observed_values": {k: v for k, v in observed_values.items() if v is not None},
        "calculated_values": {k: v for k, v in calculated_values.items() if v is not None},
        "unavailable_metrics": unavailable_metrics,
        "rule_trace": list(cls_dict.get("rule_trace") or []),
        "family_votes": list(cls_dict.get("family_votes") or []),
        "regime": cls_dict.get("regime", "INSUFFICIENT DATA"),
        "confidence": cls_dict.get("confidence", "NONE"),
        "evidence_status": cls_dict.get("evidence_status", "UNKNOWN"),
        "confidence_explanation": cls_dict.get("confidence_explanation", ""),
        "summary_reasons": list(cls_dict.get("summary_reasons") or []),
    }


def format_trader_summary_text(session_report: Dict[str, Any]) -> str:
    """Renders a standalone human-readable trader report without requiring JSON parsing."""
    lines: List[str] = [
        f"=== Shadow Observer P1 Report ({session_report.get('trading_date')}) ===",
        f"Previous EOD: {session_report.get('prev_eod_date')} | Generated: {session_report.get('generated_at_ist')}",
        f"Calibration: {session_report.get('calibration_status')}",
        f"Disclaimer: {session_report.get('research_disclaimer')}",
        "",
    ]
    trader_views = session_report.get("trader_report") or {}
    for inst, view in trader_views.items():
        lines.append(
            f"[{inst}] Regime: {view.get('regime')} (Confidence: {view.get('confidence')} | Evidence: {view.get('evidence_status')})"
        )
        lines.append(
            f"  Dates/Timestamps: EOD={view.get('eod_timestamp_ist')} | Morning={view.get('morning_timestamp_ist')}"
        )
        lines.append(
            f"  Data Quality: {view.get('validation_status')} | Source={view.get('data_provenance')} | Clock={view.get('execution_clock')}"
        )
        if view.get("test_injected_values"):
            lines.append(f"  [TEST_INJECTED]: {view['test_injected_values']}")
        if view.get("validation_errors"):
            lines.append(f"  Validation Errors: {'; '.join(view['validation_errors'])}")
        lines.append(f"  [OBSERVED]: {view.get('observed_values')}")
        lines.append(f"  [CALCULATED]: {view.get('calculated_values')}")
        if view.get("unavailable_metrics"):
            unavail_txt = ", ".join(
                f"{u['metric']} ({u['reason']})" for u in view["unavailable_metrics"]
            )
            lines.append(f"  [UNAVAILABLE]: {unavail_txt}")
        if view.get("rule_trace"):
            lines.append("  Rules:")
            for r in view["rule_trace"]:
                lines.append(
                    f"    - {r['rule_id']}: value={r['observed_value']} -> {r['vote']} ({r['threshold_summary']})"
                )
        if view.get("family_votes"):
            lines.append("  Families:")
            for f in view["family_votes"]:
                lines.append(
                    f"    - {f['family_id']}: {f['vote']} (rules={','.join(f['contributing_rules']) or 'none'})"
                )
        for reason in view.get("summary_reasons") or []:
            lines.append(f"  Reason: {reason}")
        lines.append("")
    return "\n".join(lines)


class ShadowReportGenerator:
    """Builds per-session and cumulative 10-session screening research reports."""

    def __init__(self, cfg: ShadowObserverConfig, storage: ShadowStorage) -> None:
        self.cfg = cfg
        self.storage = storage

    def generate_session_report(
        self,
        trading_date: str,
        prev_eod_date: str,
        instrument_outcomes: Dict[str, Dict[str, Any]],
        generated_at_ist: datetime.datetime | None = None,
    ) -> Dict[str, Any]:
        now_ist = (generated_at_ist or datetime.datetime.now(IST)).astimezone(IST)
        state = self.storage.load_state()
        eligible_count = len(state.get("eligible_sessions", []))

        trader_views = {
            inst: _build_instrument_trader_view(inst, trading_date, prev_eod_date, outcome)
            for inst, outcome in instrument_outcomes.items()
        }

        payload: Dict[str, Any] = {
            "report_type": "P1_SHADOW_OBSERVER_SESSION_REPORT",
            "generated_at_ist": now_ist.isoformat(),
            "trading_date": trading_date,
            "prev_eod_date": prev_eod_date,
            "experiment_progress": {
                "completed_eligible_sessions": eligible_count,
                "target_sessions": self.cfg.experiment_target_sessions,
                "note": "Initial 10-session screening experiment; not proof of predictive performance.",
            },
            "calibration_status": self.cfg.thresholds.calibration_status,
            "research_disclaimer": RESEARCH_DISCLAIMER,
            "instruments": instrument_outcomes,
            "trader_report": trader_views,
        }

        lines: List[str] = [
            f"# SwingPilot P1 Shadow Observer — Session Report ({trading_date})",
            "",
            f"- **Generated (IST):** `{now_ist.isoformat()}`",
            f"- **Previous EOD Date:** `{prev_eod_date}`",
            f"- **Eligible Screening Sessions:** `{eligible_count} / {self.cfg.experiment_target_sessions}`",
            f"- **Calibration Status:** `{self.cfg.thresholds.calibration_status}`",
            f"- **Disclaimer:** `{RESEARCH_DISCLAIMER}`",
            "",
            "## Instrument Classifications",
            "",
        ]

        for inst, outcome in instrument_outcomes.items():
            cls_dict = outcome.get("classification") or {}
            val_dict = outcome.get("validation") or {}
            view = trader_views[inst]
            regime = cls_dict.get("regime", "INSUFFICIENT DATA")
            confidence = cls_dict.get("confidence", "NONE")
            lines.append(f"### {inst}")
            lines.append(f"- **Trading Date / Previous EOD Date:** `{trading_date}` / `{prev_eod_date}`")
            lines.append(f"- **EOD Snapshot Timestamp (IST):** `{view.get('eod_timestamp_ist')}`")
            lines.append(f"- **Morning Snapshot Timestamp (IST):** `{view.get('morning_timestamp_ist')}`")
            lines.append(
                f"- **Data Provenance / Clock:** `{view.get('data_provenance')}` | `{view.get('execution_clock')}`"
            )
            if view.get("test_injected_values"):
                lines.append(f"- **[TEST_INJECTED]:** `{view['test_injected_values']}`")
            lines.append(f"- **Data Quality / Freshness Status:** `{val_dict.get('status_code', 'UNKNOWN')}`")
            if val_dict.get("errors"):
                lines.append(f"- **Validation Errors:** `{'; '.join(val_dict['errors'])}`")
            if outcome.get("error"):
                lines.append(f"- **Collection Error:** `{outcome['error']}`")
            lines.append(
                f"- **Final Classification:** `{regime}` (**Confidence:** `{confidence}` | **Evidence Sufficiency:** `{cls_dict.get('evidence_status', 'UNKNOWN')}`)"
            )
            if cls_dict.get("confidence_explanation"):
                lines.append(f"- **Confidence Basis:** {cls_dict['confidence_explanation']}")
            lines.append("")
            lines.append(f"- **[OBSERVED] Inputs:** `{view.get('observed_values')}`")
            lines.append(f"- **[CALCULATED] Metrics:** `{view.get('calculated_values')}`")
            if view.get("unavailable_metrics"):
                unavail_str = "; ".join(
                    f"{item['metric']} ({item['reason']})" for item in view["unavailable_metrics"]
                )
                lines.append(f"- **[UNAVAILABLE] Metrics:** {unavail_str}")
            lines.append("")

            rule_trace = cls_dict.get("rule_trace") or []
            if rule_trace:
                lines.append("| Rule | Metric | Value | Vote | Threshold |")
                lines.append("|---|---|---|---|---|")
                for r in rule_trace:
                    lines.append(
                        f"| `{r['rule_id']}` | `{r['metric_name']}` | `{r['observed_value']}` | `{r['vote']}` | `{r['threshold_summary']}` |"
                    )
                lines.append("")

            family_votes = cls_dict.get("family_votes") or []
            if family_votes:
                lines.append("| Evidence Family | Vote | Contributing Rules | Rationale |")
                lines.append("|---|---|---|---|")
                for fv in family_votes:
                    contrib = ", ".join(fv.get("contributing_rules") or []) or "none"
                    lines.append(
                        f"| `{fv['family_id']}` | `{fv['vote']}` | `{contrib}` | {fv.get('rationale', '')} |"
                    )
                lines.append("")

            for reason in cls_dict.get("summary_reasons") or []:
                lines.append(f"- **Reason:** {reason}")
            lines.append("")

        json_path, md_path = self.storage.write_report_files(
            f"p1_session_{trading_date}",
            payload,
            "\n".join(lines),
        )
        payload["report_files"] = {"json": json_path, "markdown": md_path}
        return payload

    def generate_experiment_summary(
        self,
        generated_at_ist: datetime.datetime | None = None,
    ) -> Dict[str, Any]:
        now_ist = (generated_at_ist or datetime.datetime.now(IST)).astimezone(IST)
        state = self.storage.load_state()
        classifications: Dict[str, Dict[str, Any]] = state.get("session_classifications", {})
        eligible_sessions: List[str] = list(state.get("eligible_sessions", []))

        regime_counts: Dict[str, int] = {}
        for rec in classifications.values():
            r = rec.get("regime", "INSUFFICIENT DATA")
            regime_counts[r] = regime_counts.get(r, 0) + 1

        summary: Dict[str, Any] = {
            "report_type": "P1_SHADOW_OBSERVER_EXPERIMENT_SUMMARY",
            "generated_at_ist": now_ist.isoformat(),
            "eligible_sessions_completed": len(eligible_sessions),
            "target_sessions": self.cfg.experiment_target_sessions,
            "eligible_dates": eligible_sessions,
            "regime_counts": regime_counts,
            "partial_failures_count": len(state.get("partial_failures", [])),
            "calibration_status": self.cfg.thresholds.calibration_status,
            "research_disclaimer": RESEARCH_DISCLAIMER,
        }

        lines = [
            "# SwingPilot P1 Shadow Observer — 10-Session Screening Summary",
            "",
            f"- **Generated (IST):** `{now_ist.isoformat()}`",
            f"- **Progress:** `{len(eligible_sessions)} / {self.cfg.experiment_target_sessions}` eligible sessions",
            f"- **Regime Counts:** `{regime_counts}`",
            f"- **Calibration Status:** `{self.cfg.thresholds.calibration_status}`",
            f"- **Disclaimer:** `{RESEARCH_DISCLAIMER}`",
            "",
        ]
        json_path, md_path = self.storage.write_report_files(
            "p1_experiment_summary",
            summary,
            "\n".join(lines),
        )
        summary["report_files"] = {"json": json_path, "markdown": md_path}
        return summary
