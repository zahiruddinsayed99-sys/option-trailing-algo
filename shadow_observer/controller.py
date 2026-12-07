"""Independent controller and CLI for P1 Shadow Observer (offline research only)."""

from __future__ import annotations

import argparse
import datetime
import json
from typing import Any, Dict, Optional

from shadow_observer.classifier import VolatilityClassifier
from shadow_observer.collectors import EODSnapshotCollector, MorningSnapshotCollector
from shadow_observer.config import IST, ShadowObserverConfig
from shadow_observer.models import (
    REGIME_INSUFFICIENT,
    RESEARCH_DISCLAIMER,
    ClassificationResult,
    EODSnapshot,
    MorningSnapshot,
    ValidationResult,
)
from shadow_observer.providers import SnapshotDataProvider, StaticFixtureProvider
from shadow_observer.reporting import ShadowReportGenerator
from shadow_observer.storage import ShadowStorage, create_shadow_logger
from shadow_observer.validator import parse_trade_date, validate_eod_snapshot, validate_session_pair


class ShadowObserverController:
    """Orchestrates P1 EOD-to-Morning shadow observation with strict per-instrument isolation."""

    def __init__(
        self,
        provider: SnapshotDataProvider,
        cfg: Optional[ShadowObserverConfig] = None,
    ) -> None:
        self.cfg = cfg or ShadowObserverConfig()
        if self.cfg.allow_live_api:
            raise RuntimeError(
                "Live API polling is blocked in P1 Shadow Observer without an approved API-impact sign-off."
            )
        self.provider = provider
        self.storage = ShadowStorage(self.cfg)
        self.logger = create_shadow_logger(self.storage.logs_dir)
        self.eod_collector = EODSnapshotCollector(self.cfg)
        self.morning_collector = MorningSnapshotCollector(self.cfg)
        self.classifier = VolatilityClassifier(self.cfg)
        self.reporter = ShadowReportGenerator(self.cfg, self.storage)
        self._eod_cache: Dict[tuple[str, str], EODSnapshot] = {}

    def close(self) -> None:
        """Releases isolated logger file handles cleanly on shutdown."""
        for handler in list(self.logger.handlers):
            self.logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

    def collect_eod(
        self,
        trading_date: str,
        reference_now_ist: Optional[datetime.datetime] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Collects, validates, and stores EOD snapshots independently per instrument."""
        ref_now = (reference_now_ist or datetime.datetime.now(IST)).astimezone(IST)
        outcomes: Dict[str, Dict[str, Any]] = {}
        for inst in self.cfg.instruments:
            try:
                raw = self.provider.get_eod_input(inst, trading_date)
                if raw is None:
                    val = ValidationResult(
                        is_valid=False,
                        eligible_session=True,
                        status_code="MISSING_EOD_SNAPSHOT",
                        errors=[f"No EOD raw input for {inst} on {trading_date}"],
                    )
                    outcomes[inst] = {"status": "MISSING", "validation": val.to_dict(), "snapshot": None}
                    self.logger.warning("EOD missing for %s on %s", inst, trading_date)
                    continue

                snap = self.eod_collector.collect(raw, collected_at_ist=ref_now)
                val = validate_eod_snapshot(snap, self.cfg, reference_now_ist=ref_now)
                if val.is_valid:
                    save_status, out_path = self.storage.save_eod_snapshot(snap)
                    self._eod_cache[(inst, trading_date)] = snap
                    outcomes[inst] = {
                        "status": save_status,
                        "file": out_path,
                        "validation": val.to_dict(),
                        "snapshot": snap.to_dict(),
                    }
                    self.logger.info(
                        "EOD %s %s: status=%s close=%.2f range=%.2f%% rv=%s",
                        inst,
                        trading_date,
                        save_status,
                        snap.index_close,
                        snap.daily_range_pct,
                        snap.realized_vol_pct,
                    )
                else:
                    outcomes[inst] = {
                        "status": val.status_code,
                        "validation": val.to_dict(),
                        "snapshot": snap.to_dict(),
                    }
                    self.logger.warning(
                        "EOD validation failed for %s %s: %s", inst, trading_date, val.errors
                    )
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                self.logger.exception("EOD collection error for %s on %s", inst, trading_date)
                self._record_partial_failure("EOD", inst, trading_date, err_msg)
                outcomes[inst] = {
                    "status": "PARTIAL_FAILURE",
                    "error": err_msg,
                    "validation": ValidationResult(
                        is_valid=False,
                        eligible_session=False,
                        status_code="COLLECTION_ERROR",
                        errors=[err_msg],
                    ).to_dict(),
                    "snapshot": None,
                }
        return outcomes

    def _get_or_load_eod(
        self,
        instrument: str,
        trading_date: str,
        reference_now_ist: Optional[datetime.datetime] = None,
    ) -> Optional[EODSnapshot]:
        ref_now = (reference_now_ist or datetime.datetime.now(IST)).astimezone(IST)
        cached = self._eod_cache.get((instrument, trading_date))
        if cached is not None:
            return cached
        disk = self.storage.load_eod_snapshot(instrument, trading_date)
        if disk is not None:
            fc = disk.get("futures_context")
            from shadow_observer.models import FuturesContext, OHLCVBar

            futures_obj = FuturesContext(**fc) if isinstance(fc, dict) else None
            bars_list = [
                OHLCVBar(**b) for b in (disk.get("bars") or []) if isinstance(b, dict)
            ]
            snap = EODSnapshot(
                instrument=disk["instrument"],
                trading_date=disk["trading_date"],
                collected_at_ist=disk["collected_at_ist"],
                source_timestamp_ist=disk.get("source_timestamp_ist"),
                index_open=disk["index_open"],
                index_high=disk["index_high"],
                index_low=disk["index_low"],
                index_close=disk["index_close"],
                daily_range_points=disk["daily_range_points"],
                daily_range_pct=disk["daily_range_pct"],
                realized_vol_pct=disk.get("realized_vol_pct"),
                rv_method=disk.get("rv_method"),
                rv_bar_count=disk.get("rv_bar_count", 0),
                india_vix=disk.get("india_vix"),
                india_vix_prev_close=disk.get("india_vix_prev_close"),
                india_vix_change=disk.get("india_vix_change"),
                india_vix_change_pct=disk.get("india_vix_change_pct"),
                atm_strike=disk.get("atm_strike"),
                atm_iv_pct=disk.get("atm_iv_pct"),
                expiry_date=disk.get("expiry_date"),
                dte=disk.get("dte"),
                futures_context=futures_obj,
                rv_window_start_ist=disk.get("rv_window_start_ist", "09:15:00"),
                rv_window_end_ist=disk.get("rv_window_end_ist", "15:30:00"),
                bars=bars_list,
                provider_name=disk.get("provider_name", "disk_cache"),
                missing_optional_fields=list(disk.get("missing_optional_fields") or []),
                raw_metadata=dict(disk.get("raw_metadata") or {}),
            )
            self._eod_cache[(instrument, trading_date)] = snap
            return snap
        raw = self.provider.get_eod_input(instrument, trading_date)
        if raw is None:
            return None
        snap = self.eod_collector.collect(raw, collected_at_ist=ref_now)
        if validate_eod_snapshot(snap, self.cfg, reference_now_ist=ref_now).is_valid:
            self.storage.save_eod_snapshot(snap)
            self._eod_cache[(instrument, trading_date)] = snap
        return snap

    def _record_partial_failure(self, stage: str, instrument: str, trading_date: str, error: str) -> None:
        self.storage.record_partial_failure(stage, instrument, trading_date, error)

    def run_morning_session(
        self,
        trading_date: str,
        prev_eod_date: str,
        reference_now_ist: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        """Runs morning 9:20-9:30 IST snapshot collection, validation, classification, and reporting."""
        ref_now = (reference_now_ist or datetime.datetime.now(IST)).astimezone(IST)
        m_dt = parse_trade_date(trading_date)
        if m_dt is not None:
            from shadow_observer.validator import is_trading_day

            eligible, cal_reason = is_trading_day(m_dt, self.cfg)
        else:
            eligible, cal_reason = False, "INVALID_DATE"

        instrument_outcomes: Dict[str, Dict[str, Any]] = {}

        for inst in self.cfg.instruments:
            if not eligible:
                val = ValidationResult(
                    is_valid=False,
                    eligible_session=False,
                    status_code=cal_reason,
                    errors=[f"Trading date {trading_date} is not an eligible trading session ({cal_reason})"],
                )
                cls_res = self.classifier.classify(None, None, val)
                self.storage.record_classification(cls_res, eligible_session=False)
                instrument_outcomes[inst] = {
                    "status": cal_reason,
                    "validation": val.to_dict(),
                    "classification": cls_res.to_dict(),
                }
                continue

            try:
                eod_snap = self._get_or_load_eod(inst, prev_eod_date, reference_now_ist=ref_now)
                raw_morning = self.provider.get_morning_input(inst, trading_date)
                if eod_snap is None or raw_morning is None:
                    missing_parts = []
                    if eod_snap is None:
                        missing_parts.append(f"EOD({prev_eod_date})")
                    if raw_morning is None:
                        missing_parts.append(f"Morning({trading_date})")
                    code = "MISSING_EOD_SNAPSHOT" if eod_snap is None else "MISSING_MORNING_SNAPSHOT"
                    val = ValidationResult(
                        is_valid=False,
                        eligible_session=True,
                        status_code=code,
                        errors=[f"Missing {', '.join(missing_parts)} for {inst}"],
                    )
                    cls_res = self.classifier.classify(eod_snap, None, val)
                    self.storage.record_classification(cls_res, eligible_session=True)
                    instrument_outcomes[inst] = {
                        "status": code,
                        "validation": val.to_dict(),
                        "classification": cls_res.to_dict(),
                    }
                    self.logger.warning("Morning %s %s skipped: %s", inst, trading_date, val.errors)
                    continue

                morning_snap = self.morning_collector.collect(
                    raw_morning, prev_eod=eod_snap, collected_at_ist=ref_now
                )
                val = validate_session_pair(
                    eod_snap, morning_snap, self.cfg, reference_now_ist=ref_now
                )
                save_status = "NOT_SAVED_INVALID"
                if val.is_valid:
                    save_status, _ = self.storage.save_morning_snapshot(morning_snap)

                cls_res = self.classifier.classify(eod_snap, morning_snap, val)
                record_status = self.storage.record_classification(
                    cls_res, eligible_session=val.eligible_session
                )

                instrument_outcomes[inst] = {
                    "status": save_status if val.is_valid else val.status_code,
                    "record_status": record_status,
                    "validation": val.to_dict(),
                    "morning_snapshot": morning_snap.to_dict(),
                    "classification": cls_res.to_dict(),
                }
                self.logger.info(
                    "Morning %s %s: regime=%s confidence=%s val=%s record=%s",
                    inst,
                    trading_date,
                    cls_res.regime,
                    cls_res.confidence,
                    val.status_code,
                    record_status,
                )
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                self.logger.exception("Morning observation failed for %s on %s", inst, trading_date)
                self._record_partial_failure("MORNING", inst, trading_date, err_msg)
                val = ValidationResult(
                    is_valid=False,
                    eligible_session=True,
                    status_code="COLLECTION_ERROR",
                    errors=[err_msg],
                )
                cls_res = ClassificationResult(
                    instrument=inst,
                    trading_date=trading_date,
                    prev_eod_date=prev_eod_date,
                    regime=REGIME_INSUFFICIENT,
                    confidence="NONE",
                    summary_reasons=[f"Partial collection failure: {err_msg}"],
                    research_disclaimer=RESEARCH_DISCLAIMER,
                )
                self.storage.record_classification(cls_res, eligible_session=True)
                instrument_outcomes[inst] = {
                    "status": "PARTIAL_FAILURE",
                    "error": err_msg,
                    "validation": val.to_dict(),
                    "classification": cls_res.to_dict(),
                }

        session_report = self.reporter.generate_session_report(
            trading_date=trading_date,
            prev_eod_date=prev_eod_date,
            instrument_outcomes=instrument_outcomes,
            generated_at_ist=ref_now,
        )
        summary_report = self.reporter.generate_experiment_summary(generated_at_ist=ref_now)
        return {
            "session_report": session_report,
            "experiment_summary": summary_report,
        }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="SwingPilot P1 Shadow Observer (Offline Fixture Replay Only)"
    )
    parser.add_argument("--fixture-dir", required=True, help="Directory with eod/ and morning/ JSON fixtures")
    parser.add_argument("--eod-date", required=True, help="Previous trading-day EOD date (YYYY-MM-DD)")
    parser.add_argument("--morning-date", required=True, help="Morning observation date (YYYY-MM-DD)")
    parser.add_argument("--data-root", default=None, help="Override shadow_data output root")
    args = parser.parse_args()

    cfg = (
        ShadowObserverConfig(data_root=args.data_root)
        if args.data_root
        else ShadowObserverConfig()
    )
    provider = StaticFixtureProvider(args.fixture_dir)
    controller = ShadowObserverController(provider=provider, cfg=cfg)
    try:
        controller.collect_eod(args.eod_date)
        result = controller.run_morning_session(args.morning_date, args.eod_date)
        print(json.dumps(result["session_report"], indent=2))
        return 0
    finally:
        controller.close()


if __name__ == "__main__":
    raise SystemExit(main())
