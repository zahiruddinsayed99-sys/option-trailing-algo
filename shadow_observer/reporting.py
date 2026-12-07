"""Independent JSON and Markdown report generator for P1 Shadow Observer."""

from __future__ import annotations

import datetime
from typing import Any, Dict, List

from shadow_observer.config import IST, ShadowObserverConfig
from shadow_observer.models import RESEARCH_DISCLAIMER, ClassificationResult
from shadow_observer.storage import ShadowStorage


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
            regime = cls_dict.get("regime", "INSUFFICIENT DATA")
            confidence = cls_dict.get("confidence", "NONE")
            lines.append(f"### {inst}")
            lines.append(f"- **Regime:** `{regime}` (Confidence: `{confidence}`)")
            if cls_dict.get("confidence_explanation"):
                lines.append(f"- **Confidence Basis:** {cls_dict['confidence_explanation']}")
            lines.append(f"- **Validation Status:** `{val_dict.get('status_code', 'UNKNOWN')}`")
            if outcome.get("error"):
                lines.append(f"- **Collection Error:** `{outcome['error']}`")
            comp = cls_dict.get("comparison_metrics") or {}
            if comp:
                lines.append(
                    f"- **EOD Close / Range:** `{comp.get('eod_close')}` / `{comp.get('eod_range_pct')}%` | "
                    f"**EOD RV:** `{comp.get('eod_realized_vol_pct')}%`"
                )
                lines.append(
                    f"- **Morning Gap:** `{comp.get('opening_gap_pct')}%` (`{comp.get('opening_gap_points')}` pts) | "
                    f"**Morning RV:** `{comp.get('morning_realized_vol_pct')}%`"
                )
                lines.append(
                    f"- **India VIX (EOD -> Morning):** `{comp.get('eod_india_vix')}` -> `{comp.get('morning_india_vix')}` | "
                    f"**ATM IV:** `{comp.get('eod_atm_iv_pct')}` -> `{comp.get('morning_atm_iv_pct')}` (`{comp.get('iv_direction')}`)"
                )
            for reason in cls_dict.get("summary_reasons") or []:
                lines.append(f"- **Note:** {reason}")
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
