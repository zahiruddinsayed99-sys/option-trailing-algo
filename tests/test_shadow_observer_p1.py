"""Offline unit and scenario tests for SwingPilot P1 Shadow Observer."""

from __future__ import annotations

import ast
import datetime
import json
import math
import os
import sys
import tempfile
import unittest
from typing import List

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from shadow_observer import (
    ClassificationResult,
    ShadowObserverConfig,
    ShadowObserverController,
)
from shadow_observer.collectors import EODSnapshotCollector
from shadow_observer.config import IST
from shadow_observer.models import (
    REGIME_HIGH_VOL,
    REGIME_INSUFFICIENT,
    REGIME_LOW_VOL,
    REGIME_NORMAL_VOL,
    FuturesContext,
    OHLCVBar,
)
from shadow_observer.providers import (
    MockDataProvider,
    RawEODInput,
    RawMorningInput,
    StaticFixtureProvider,
)


def _make_bars(
    date_str: str,
    start_hhmm: str,
    closes: List[float],
    step_min: int = 3,
    spread: float = 4.0,
) -> List[OHLCVBar]:
    hh, mm = map(int, start_hhmm.split(":"))
    base_dt = datetime.datetime.fromisoformat(f"{date_str}T{hh:02d}:{mm:02d}:00+05:30")
    bars: List[OHLCVBar] = []
    prev_c = closes[0]
    for idx, c in enumerate(closes):
        ts = base_dt + datetime.timedelta(minutes=idx * step_min)
        o = prev_c
        h = max(o, c) + spread
        l = min(o, c) - spread
        bars.append(
            OHLCVBar(
                timestamp_ist=ts.isoformat(),
                open=round(o, 2),
                high=round(h, 2),
                low=round(l, 2),
                close=round(c, 2),
                volume=1000.0 + idx * 100.0,
            )
        )
        prev_c = c
    return bars


def _sample_eod(
    instrument: str = "NIFTY",
    trading_date: str = "2026-12-07",
    base_price: float = 26000.0,
    range_pts: float = 220.0,
    bar_closes: List[float] | None = None,
    india_vix: float | None = 14.5,
    india_vix_prev: float | None = 14.2,
    atm_iv: float | None = 14.8,
    expiry_date: str = "2026-12-10",
    dte: int | None = None,
) -> RawEODInput:
    closes = bar_closes or [
        base_price - 20,
        base_price,
        base_price + 15,
        base_price - 10,
        base_price + 5,
        base_price + 18,
    ]
    bars = _make_bars(trading_date, "15:00", closes, spread=5.0)
    return RawEODInput(
        instrument=instrument,
        trading_date=trading_date,
        source_timestamp_ist=f"{trading_date}T15:30:00+05:30",
        index_open=base_price - 40.0,
        index_high=base_price + range_pts / 2.0,
        index_low=base_price - range_pts / 2.0,
        index_close=base_price,
        bars=bars,
        india_vix=india_vix,
        india_vix_prev_close=india_vix_prev,
        atm_strike=round(base_price / 100.0) * 100.0,
        atm_iv_pct=atm_iv,
        expiry_date=expiry_date,
        dte=dte,
        futures_context=FuturesContext(
            symbol=f"{instrument}29DEC26FUT",
            exchange="NFO" if instrument == "NIFTY" else "BFO",
            close=base_price + 45.0,
            volume=150000.0,
        ),
        provider_name="mock_offline",
    )


def _sample_morning(
    instrument: str = "NIFTY",
    trading_date: str = "2026-12-08",
    open_price: float = 26060.0,
    morning_price: float = 26085.0,
    bar_closes: List[float] | None = None,
    india_vix: float | None = 14.9,
    atm_iv: float | None = 15.1,
    ce_prem: float | None = 185.0,
    pe_prem: float | None = 175.0,
    expiry_date: str = "2026-12-10",
    dte: int | None = None,
    ts_str: str | None = None,
    index_volume: float | None = 0.0,
    fut_opt_volume: float | None = 42000.0,
) -> RawMorningInput:
    closes = bar_closes or [
        open_price,
        open_price + 10.0,
        open_price + 5.0,
        open_price + 18.0,
        morning_price,
    ]
    bars = _make_bars(trading_date, "09:15", closes, spread=4.0)
    hi = max(open_price, morning_price, max(closes)) + 15.0
    lo = min(open_price, morning_price, min(closes)) - 15.0
    return RawMorningInput(
        instrument=instrument,
        trading_date=trading_date,
        source_timestamp_ist=ts_str if ts_str is not None else f"{trading_date}T09:28:00+05:30",
        open_price=open_price,
        morning_high=hi,
        morning_low=lo,
        morning_price=morning_price,
        bars=bars,
        index_volume=index_volume,
        futures_or_option_volume=fut_opt_volume,
        india_vix=india_vix,
        atm_strike=round(morning_price / 100.0) * 100.0 if math.isfinite(morning_price) else None,
        atm_ce_symbol=f"{instrument}10DEC2626100CE",
        atm_pe_symbol=f"{instrument}10DEC2626100PE",
        atm_ce_premium=ce_prem,
        atm_pe_premium=pe_prem,
        atm_iv_pct=atm_iv,
        expiry_date=expiry_date,
        dte=dte,
        provider_name="mock_offline",
    )


class TestShadowObserverP1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.cfg = ShadowObserverConfig(data_root=os.path.join(self.tmp_dir.name, "shadow_p1"))
        self.provider = MockDataProvider()
        self.ref_now = datetime.datetime.fromisoformat("2026-12-08T09:29:00+05:30")

    def tearDown(self) -> None:
        import logging

        logger = logging.getLogger("shadow_observer.p1")
        for h in list(logger.handlers):
            logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        self.tmp_dir.cleanup()

    def test_01_valid_complete_snapshots_and_regimes(self) -> None:
        # NORMAL VOLATILITY across NIFTY & SENSEX
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07", base_price=26000.0, range_pts=220.0))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08", open_price=26065.0, morning_price=26085.0))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0, range_pts=720.0))
        self.provider.register_morning(_sample_morning("SENSEX", "2026-12-08", open_price=84200.0, morning_price=84260.0))

        ctrl = ShadowObserverController(self.provider, self.cfg)
        eod_res = ctrl.collect_eod("2026-12-07", reference_now_ist=datetime.datetime.fromisoformat("2026-12-07T15:35:00+05:30"))
        self.assertEqual(eod_res["NIFTY"]["status"], "SAVED")
        self.assertEqual(eod_res["SENSEX"]["status"], "SAVED")

        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        instruments = out["session_report"]["instruments"]
        self.assertEqual(instruments["NIFTY"]["classification"]["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(instruments["SENSEX"]["classification"]["regime"], REGIME_NORMAL_VOL)
        self.assertTrue(os.path.isfile(out["session_report"]["report_files"]["json"]))
        self.assertTrue(os.path.isfile(out["session_report"]["report_files"]["markdown"]))

    def test_02_high_and_low_volatility_classifications(self) -> None:
        # HIGH VOLATILITY day
        hi_closes_eod = [26000.0, 26120.0, 25940.0, 26180.0, 25990.0, 26240.0]
        hi_closes_morn = [26480.0, 26390.0, 26520.0, 26410.0, 26590.0]
        self.provider.register_eod(
            _sample_eod(
                "NIFTY",
                "2026-12-07",
                base_price=26000.0,
                range_pts=450.0,
                bar_closes=hi_closes_eod,
                india_vix=19.8,
                india_vix_prev=18.2,
                atm_iv=21.5,
            )
        )
        self.provider.register_morning(
            _sample_morning(
                "NIFTY",
                "2026-12-08",
                open_price=26250.0,
                morning_price=26590.0,
                bar_closes=hi_closes_morn,
                india_vix=21.2,
                atm_iv=23.5,
            )
        )
        # LOW VOLATILITY day on SENSEX
        lo_closes_eod = [84000.0, 84005.0, 84002.0, 84008.0, 84006.0, 84010.0]
        lo_closes_morn = [84040.0, 84042.0, 84041.0, 84044.0, 84045.0]
        self.provider.register_eod(
            _sample_eod(
                "SENSEX",
                "2026-12-07",
                base_price=84000.0,
                range_pts=250.0,
                bar_closes=lo_closes_eod,
                india_vix=10.8,
                india_vix_prev=11.0,
                atm_iv=10.2,
            )
        )
        self.provider.register_morning(
            _sample_morning(
                "SENSEX",
                "2026-12-08",
                open_price=84040.0,
                morning_price=84045.0,
                bar_closes=lo_closes_morn,
                india_vix=10.6,
                atm_iv=9.8,
            )
        )

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_HIGH_VOL)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["classification"]["regime"], REGIME_LOW_VOL)

    def test_03_missing_india_vix_still_classifies_gracefully(self) -> None:
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07", india_vix=None, india_vix_prev=None))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08", india_vix=None))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0, india_vix=None))
        self.provider.register_morning(_sample_morning("SENSEX", "2026-12-08", open_price=84100.0, morning_price=84120.0, india_vix=None))

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        nifty_cls = out["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertIn(nifty_cls["regime"], (REGIME_LOW_VOL, REGIME_NORMAL_VOL, REGIME_HIGH_VOL))
        self.assertIn("india_vix", nifty_cls["missing_optional_metrics"])

    def test_04_missing_atm_iv_still_classifies_gracefully(self) -> None:
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07", atm_iv=None))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08", atm_iv=None))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0, atm_iv=None))
        self.provider.register_morning(_sample_morning("SENSEX", "2026-12-08", open_price=84100.0, morning_price=84120.0, atm_iv=None))

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        nifty_cls = out["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertIn(nifty_cls["regime"], (REGIME_LOW_VOL, REGIME_NORMAL_VOL, REGIME_HIGH_VOL))
        self.assertEqual(nifty_cls["comparison_metrics"]["iv_direction"], "UNAVAILABLE")
        self.assertIn("atm_iv_pct", nifty_cls["missing_optional_metrics"])

    def test_05_stale_data_and_outside_window_rejected(self) -> None:
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        # Stale morning snapshot (09:21:00 checked at 09:29:00 -> 480s > 300s max staleness)
        self.provider.register_morning(
            _sample_morning("NIFTY", "2026-12-08", ts_str="2026-12-08T09:21:00+05:30")
        )
        # Outside 09:20-09:30 observation window (09:42:00)
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0))
        self.provider.register_morning(
            _sample_morning("SENSEX", "2026-12-08", open_price=84100.0, morning_price=84120.0, ts_str="2026-12-08T09:42:00+05:30")
        )

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        nifty_out = out["session_report"]["instruments"]["NIFTY"]
        sensex_out = out["session_report"]["instruments"]["SENSEX"]
        self.assertEqual(nifty_out["validation"]["status_code"], "STALE_DATA")
        self.assertEqual(nifty_out["classification"]["regime"], REGIME_INSUFFICIENT)
        self.assertEqual(sensex_out["validation"]["status_code"], "OUTSIDE_OBSERVATION_WINDOW")
        self.assertEqual(sensex_out["classification"]["regime"], REGIME_INSUFFICIENT)

    def test_06_missing_timestamps_rejected(self) -> None:
        eod = _sample_eod("NIFTY", "2026-12-07")
        eod.source_timestamp_ist = None
        self.provider.register_eod(eod)
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08", ts_str=""))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0))
        self.provider.register_morning(_sample_morning("SENSEX", "2026-12-08", open_price=84100.0, morning_price=84120.0, ts_str=""))

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["validation"]["status_code"], "MISSING_TIMESTAMP")

    def test_07_invalid_or_incomplete_ohlcv_rejected(self) -> None:
        bad_eod = _sample_eod("NIFTY", "2026-12-07")
        bad_eod.index_high = bad_eod.index_low - 10.0  # high < low
        self.provider.register_eod(bad_eod)
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08"))

        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0))
        bad_morn = _sample_morning("SENSEX", "2026-12-08", open_price=84100.0, morning_price=84150.0)
        bad_morn.morning_price = math.nan
        self.provider.register_morning(bad_morn)

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["validation"]["status_code"], "INVALID_OHLCV")
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["classification"]["regime"], REGIME_INSUFFICIENT)

        # Negative volume must also be rejected as INVALID_OHLCV
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08", index_volume=-50.0, fut_opt_volume=None))
        out_neg = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out_neg["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "INVALID_OHLCV")
        ctrl.close()

    def test_08_different_trading_dates_and_expiry_contexts(self) -> None:
        # 0-DTE expiry context vs weekly expiry + date ordering check
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-09", expiry_date="2026-12-10", dte=1))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-10", expiry_date="2026-12-10", dte=0))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-09", base_price=84000.0, expiry_date="2026-12-10", dte=1))
        self.provider.register_morning(_sample_morning("SENSEX", "2026-12-10", open_price=84100.0, morning_price=84150.0, expiry_date="2026-12-10", dte=0))

        ctrl = ShadowObserverController(self.provider, self.cfg)
        ref_dec10 = datetime.datetime.fromisoformat("2026-12-10T09:29:00+05:30")
        out = ctrl.run_morning_session("2026-12-10", "2026-12-09", reference_now_ist=ref_dec10)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["comparison_metrics"]["dte"], 0)
        # Inverted dates (morning <= eod) must fail validation
        out_inv = ctrl.run_morning_session("2026-12-09", "2026-12-10", reference_now_ist=ref_dec10)
        self.assertEqual(out_inv["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)

    def test_09_market_holidays_and_weekends_excluded(self) -> None:
        ctrl = ShadowObserverController(self.provider, self.cfg)
        # Saturday 2026-12-12
        out_wknd = ctrl.run_morning_session("2026-12-12", "2026-12-11")
        self.assertEqual(out_wknd["session_report"]["instruments"]["NIFTY"]["status"], "WEEKEND_SATURDAY")
        self.assertEqual(out_wknd["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
        # Configured holiday Christmas 2026-12-25
        out_hol = ctrl.run_morning_session("2026-12-25", "2026-12-24")
        self.assertEqual(out_hol["session_report"]["instruments"]["NIFTY"]["status"], "MARKET_HOLIDAY")
        self.assertEqual(out_hol["experiment_summary"]["eligible_sessions_completed"], 0)

    def test_10_duplicate_snapshots_and_restart_idempotency(self) -> None:
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08"))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0))
        self.provider.register_morning(_sample_morning("SENSEX", "2026-12-08", open_price=84100.0, morning_price=84150.0))

        ctrl1 = ShadowObserverController(self.provider, self.cfg)
        eod_ref = datetime.datetime.fromisoformat("2026-12-07T15:35:00+05:30")
        e1 = ctrl1.collect_eod("2026-12-07", reference_now_ist=eod_ref)
        self.assertEqual(e1["NIFTY"]["status"], "SAVED")
        e2 = ctrl1.collect_eod("2026-12-07", reference_now_ist=eod_ref)
        self.assertEqual(e2["NIFTY"]["status"], "DUPLICATE_IDENTICAL")

        # Simulate restart: new controller instance with empty provider for EOD reads persisted disk EOD
        provider_restart = MockDataProvider()
        provider_restart.register_morning(_sample_morning("NIFTY", "2026-12-08"))
        provider_restart.register_morning(_sample_morning("SENSEX", "2026-12-08", open_price=84100.0, morning_price=84150.0))

        ctrl2 = ShadowObserverController(provider_restart, self.cfg)
        run1 = ctrl2.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(run1["session_report"]["instruments"]["NIFTY"]["record_status"], "RECORDED")
        # Repeated execution for same trading_date must deduplicate cleanly
        run2 = ctrl2.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(run2["session_report"]["instruments"]["NIFTY"]["status"], "DUPLICATE_IDENTICAL")
        self.assertEqual(run2["session_report"]["instruments"]["NIFTY"]["record_status"], "DUPLICATE_SKIPPED")
        self.assertEqual(run2["experiment_summary"]["eligible_sessions_completed"], 1)

    def test_11_partial_collection_failure_and_recovery(self) -> None:
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08"))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0))
        self.provider.register_morning_error("SENSEX", "2026-12-08", RuntimeError("Simulated fixture read timeout"))

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["status"], "PARTIAL_FAILURE")
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["classification"]["regime"], REGIME_INSUFFICIENT)

        # Next session recovers cleanly after clearing error
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-08"))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-09"))
        self.provider.register_eod(
            _sample_eod(
                "SENSEX",
                "2026-12-08",
                base_price=84000.0,
                range_pts=720.0,
                bar_closes=[83920.0, 84000.0, 84060.0, 83960.0, 84030.0, 84080.0],
            )
        )
        self.provider.register_morning(
            _sample_morning(
                "SENSEX",
                "2026-12-09",
                open_price=84220.0,
                morning_price=84310.0,
                bar_closes=[84220.0, 84260.0, 84240.0, 84290.0, 84310.0],
            )
        )
        ref_dec09 = datetime.datetime.fromisoformat("2026-12-09T09:29:00+05:30")
        out_rec = ctrl.run_morning_session("2026-12-09", "2026-12-08", reference_now_ist=ref_dec09)
        self.assertEqual(out_rec["session_report"]["instruments"]["SENSEX"]["classification"]["regime"], REGIME_NORMAL_VOL)

    def test_12_insufficient_data_when_below_min_metrics(self) -> None:
        # Remove intraday bars, VIX, and ATM IV -> only EOD range + gap (2 metrics) would pass,
        # so require min_required_metrics=3 in custom config to verify threshold gate.
        strict_t = ShadowObserverConfig(
            data_root=os.path.join(self.tmp_dir.name, "strict_p1"),
        )
        from dataclasses import replace

        strict_cfg = replace(strict_t, thresholds=replace(strict_t.thresholds, min_required_metrics=3))
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07", bar_closes=[], india_vix=None, atm_iv=None))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08", bar_closes=[], india_vix=None, atm_iv=None))
        # Empty bars in _sample_eod defaults via `or`, so explicitly clear bars:
        raw_eod = _sample_eod("NIFTY", "2026-12-07", india_vix=None, atm_iv=None)
        raw_eod.bars = []
        raw_morn = _sample_morning("NIFTY", "2026-12-08", india_vix=None, atm_iv=None)
        raw_morn.bars = []
        self.provider.register_eod(raw_eod)
        self.provider.register_morning(raw_morn)

        ctrl = ShadowObserverController(self.provider, strict_cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)

    def test_13_static_fixture_provider_replay(self) -> None:
        fixture_dir = os.path.join(self.tmp_dir.name, "fixtures")
        os.makedirs(os.path.join(fixture_dir, "eod"), exist_ok=True)
        os.makedirs(os.path.join(fixture_dir, "morning"), exist_ok=True)

        eod_payload = {
            "instrument": "NIFTY",
            "trading_date": "2026-12-07",
            "source_timestamp_ist": "2026-12-07T15:30:00+05:30",
            "index_open": 26000.0,
            "index_high": 26150.0,
            "index_low": 25920.0,
            "index_close": 26080.0,
            "india_vix": 14.2,
            "india_vix_prev_close": 13.9,
            "atm_iv_pct": 14.5,
            "bars": [
                {"timestamp_ist": "2026-12-07T15:00:00+05:30", "open": 26050, "high": 26070, "low": 26040, "close": 26060},
                {"timestamp_ist": "2026-12-07T15:03:00+05:30", "open": 26060, "high": 26080, "low": 26055, "close": 26072},
                {"timestamp_ist": "2026-12-07T15:06:00+05:30", "open": 26072, "high": 26085, "low": 26068, "close": 26080},
            ],
        }
        morn_payload = {
            "instrument": "NIFTY",
            "trading_date": "2026-12-08",
            "source_timestamp_ist": "2026-12-08T09:27:00+05:30",
            "open_price": 26140.0,
            "morning_high": 26165.0,
            "morning_low": 26120.0,
            "morning_price": 26155.0,
            "india_vix": 14.4,
            "atm_iv_pct": 14.7,
            "atm_ce_premium": 180.0,
            "atm_pe_premium": 170.0,
            "bars": [
                {"timestamp_ist": "2026-12-08T09:15:00+05:30", "open": 26140, "high": 26150, "low": 26130, "close": 26145},
                {"timestamp_ist": "2026-12-08T09:18:00+05:30", "open": 26145, "high": 26160, "low": 26140, "close": 26150},
                {"timestamp_ist": "2026-12-08T09:21:00+05:30", "open": 26150, "high": 26165, "low": 26145, "close": 26155},
            ],
        }
        with open(os.path.join(fixture_dir, "eod", "NIFTY_2026-12-07.json"), "w", encoding="utf-8") as f:
            json.dump(eod_payload, f)
        with open(os.path.join(fixture_dir, "morning", "NIFTY_2026-12-08.json"), "w", encoding="utf-8") as f:
            json.dump(morn_payload, f)

        provider = StaticFixtureProvider(fixture_dir)
        ctrl = ShadowObserverController(provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["status"], "MISSING_EOD_SNAPSHOT")

    def test_14_isolation_and_zero_trading_dependency_guards(self) -> None:
        # 1. Live API must remain blocked
        with self.assertRaises(RuntimeError):
            ShadowObserverController(self.provider, ShadowObserverConfig(allow_live_api=True, data_root=self.cfg.data_root))

        # 2. Protected write paths must be rejected
        with self.assertRaises(ValueError):
            ShadowObserverController(self.provider, ShadowObserverConfig(data_root=os.path.join(REPO_ROOT, "logs", "bad")))

        # 3. AST import audit: shadow_observer must NOT import broker/engine/openalgo modules
        forbidden_modules = {"broker_adapter", "config", "openalgo", "engines", "morning_launch"}
        pkg_dir = os.path.join(REPO_ROOT, "shadow_observer")
        for fname in os.listdir(pkg_dir):
            if not fname.endswith(".py"):
                continue
            with open(os.path.join(pkg_dir, fname), "r", encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=fname)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, forbidden_modules, f"Forbidden import {alias.name} in {fname}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, forbidden_modules, f"Forbidden import {node.module} in {fname}")

        # 4. Existing engines must NOT import shadow_observer
        for rel in (
            os.path.join("engines", "options_momentum", "engine.py"),
            os.path.join("engines", "equity_intraday", "engine.py"),
            os.path.join("engines", "liquidity_vwap", "engine.py"),
            os.path.join("engines", "liquidity_vwap", "live_runner.py"),
            "broker_adapter.py",
            "config.py",
        ):
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as f:
                content = f.read()
            self.assertNotIn("shadow_observer", content, f"Protected module {rel} references shadow_observer")

    def test_15_stale_eod_timestamp_despite_acceptable_calendar_gap(self) -> None:
        from dataclasses import replace

        # Case A: Acceptable 4-day calendar gap (<=5), but EOD age (4d 18h) exceeds max_eod_staleness_sec (4d)
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-03"))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-07"))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-03", base_price=84000.0, range_pts=720.0))
        self.provider.register_morning(
            _sample_morning("SENSEX", "2026-12-07", open_price=84200.0, morning_price=84250.0)
        )
        ctrl = ShadowObserverController(self.provider, self.cfg)
        ref_dec07 = datetime.datetime.fromisoformat("2026-12-07T09:29:00+05:30")
        # 2026-12-03 15:30 -> 2026-12-07 09:29 is 3d 17h 59m (<4d); test Dec 08 (5d calendar gap, <=5):
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08"))
        self.provider.register_morning(
            _sample_morning("SENSEX", "2026-12-08", open_price=84200.0, morning_price=84250.0)
        )
        out_stale = ctrl.run_morning_session("2026-12-08", "2026-12-03", reference_now_ist=self.ref_now)
        self.assertEqual(out_stale["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "STALE_DATA")
        self.assertEqual(out_stale["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)

        # Case B: 1-day gap (Dec 7 -> Dec 8) with tight max_eod_staleness_sec=36000s (10h)
        tight_cfg = replace(self.cfg, max_eod_staleness_sec=36000.0)
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        ctrl_tight = ShadowObserverController(self.provider, tight_cfg)
        out_tight = ctrl_tight.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out_tight["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "STALE_DATA")
        self.assertEqual(out_tight["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)

        # Case C: EOD timestamp from mid-morning (10:30 IST) rejected as OUTSIDE_EOD_WINDOW
        win_cfg = replace(self.cfg, data_root=os.path.join(self.tmp_dir.name, "shadow_p1_case_c"))
        bad_window_eod = _sample_eod("NIFTY", "2026-12-07")
        bad_window_eod.source_timestamp_ist = "2026-12-07T10:30:00+05:30"
        bad_window_eod.bars = []
        self.provider.register_eod(bad_window_eod)
        ctrl_win = ShadowObserverController(self.provider, win_cfg)
        out_win = ctrl_win.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out_win["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "OUTSIDE_EOD_WINDOW")
        self.assertEqual(out_win["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
        ctrl.close()
        ctrl_tight.close()
        ctrl_win.close()

    def test_16_invalid_ohlcv_bars_rejected_even_with_valid_snapshot_ohlc(self) -> None:
        # Valid snapshot-level OHLC, VIX, and ATM IV, but invalid bar OHLCV (high < low) -> fail-closed
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        bad_morn = _sample_morning("NIFTY", "2026-12-08")
        bad_morn.bars[2].high = bad_morn.bars[2].low - 5.0
        self.provider.register_morning(bad_morn)

        # Invalid EOD bar (negative volume) with valid EOD snapshot OHLC -> fail-closed
        bad_eod = _sample_eod("SENSEX", "2026-12-07", base_price=84000.0, range_pts=720.0)
        bad_eod.bars[1].volume = -10.0
        self.provider.register_eod(bad_eod)
        self.provider.register_morning(
            _sample_morning("SENSEX", "2026-12-08", open_price=84200.0, morning_price=84250.0)
        )

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "INVALID_BAR_OHLCV")
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["validation"]["status_code"], "INVALID_BAR_OHLCV")
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["classification"]["regime"], REGIME_INSUFFICIENT)
        ctrl.close()

    def test_17_duplicate_and_out_of_order_intraday_bars_rejected(self) -> None:
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        dup_morn = _sample_morning("NIFTY", "2026-12-08")
        dup_morn.bars[2].timestamp_ist = dup_morn.bars[1].timestamp_ist
        self.provider.register_morning(dup_morn)

        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0, range_pts=720.0))
        ooo_morn = _sample_morning("SENSEX", "2026-12-08", open_price=84200.0, morning_price=84250.0)
        ooo_morn.bars[1], ooo_morn.bars[3] = ooo_morn.bars[3], ooo_morn.bars[1]
        self.provider.register_morning(ooo_morn)

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "DUPLICATE_BAR_TIMESTAMP")
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["validation"]["status_code"], "OUT_OF_ORDER_BARS")
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["classification"]["regime"], REGIME_INSUFFICIENT)
        ctrl.close()

    def test_18_out_of_window_bars_and_rv_vs_snapshot_window_distinction(self) -> None:
        # Morning snapshot at 09:27 IST (in 09:20-09:30 observation window) with RV bars 09:15..09:27 passes;
        # a pre-open bar (09:12) or lookahead bar (09:33 / > snapshot_ts) must be rejected.
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        morn_pre = _sample_morning("NIFTY", "2026-12-08")
        morn_pre.bars[0].timestamp_ist = "2026-12-08T09:12:00+05:30"
        self.provider.register_morning(morn_pre)

        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0, range_pts=720.0))
        morn_post = _sample_morning("SENSEX", "2026-12-08", open_price=84200.0, morning_price=84250.0)
        morn_post.bars.append(
            OHLCVBar("2026-12-08T09:33:00+05:30", 84250.0, 84270.0, 84240.0, 84260.0, 1200.0)
        )
        self.provider.register_morning(morn_post)

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "OUTSIDE_BAR_WINDOW")
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["validation"]["status_code"], "OUTSIDE_BAR_WINDOW")
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["classification"]["regime"], REGIME_INSUFFICIENT)

        # Verify valid 09:15-09:30 RV window distinction is explicitly persisted in MorningSnapshot
        valid_morn = _sample_morning("NIFTY", "2026-12-08")
        self.provider.register_morning(valid_morn)
        out_ok = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        ms = out_ok["session_report"]["instruments"]["NIFTY"]["morning_snapshot"]
        self.assertEqual(ms["window_start_ist"], "09:20:00")
        self.assertEqual(ms["window_end_ist"], "09:30:00")
        self.assertEqual(ms["rv_window_start_ist"], "09:15:00")
        self.assertEqual(ms["rv_window_end_ist"], "09:30:00")
        ctrl.close()

    def test_19_bars_from_wrong_trading_date_rejected(self) -> None:
        bad_eod = _sample_eod("NIFTY", "2026-12-07")
        bad_eod.bars[0].timestamp_ist = "2026-12-04T15:00:00+05:30"
        self.provider.register_eod(bad_eod)
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08"))

        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0, range_pts=720.0))
        bad_morn = _sample_morning("SENSEX", "2026-12-08", open_price=84200.0, morning_price=84250.0)
        bad_morn.bars[0].timestamp_ist = "2026-12-07T09:15:00+05:30"
        self.provider.register_morning(bad_morn)

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "BAR_DATE_MISMATCH")
        self.assertEqual(out["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["validation"]["status_code"], "BAR_DATE_MISMATCH")
        self.assertEqual(out["session_report"]["instruments"]["SENSEX"]["classification"]["regime"], REGIME_INSUFFICIENT)
        ctrl.close()

    def test_20_correlated_metric_family_voting_and_confidence(self) -> None:
        # Case A: R4 (Morning RV) and R5 (Morning/EOD RV Ratio) are BOTH HIGH, while EOD (R1/R2),
        # Gap (R3), VIX (R6), and ATM IV (R7) are NORMAL.
        # Naive 7-rule count would be 2 HIGH -> HIGH VOLATILITY, but correlated family grouping
        # consolidates R4+R5 into 1 HIGH family vs 4 NORMAL families -> NORMAL VOLATILITY (HIGH confidence).
        eod_norm = _sample_eod(
            "NIFTY",
            "2026-12-07",
            base_price=26000.0,
            range_pts=240.0,
            bar_closes=[25980.0, 26000.0, 25985.0, 26010.0, 25995.0, 26020.0],  # moderate RV (~10-14%)
            india_vix=14.5,
            india_vix_prev=14.3,
            atm_iv=14.8,
        )
        morn_rv_spike = _sample_morning(
            "NIFTY",
            "2026-12-08",
            open_price=26060.0,  # +0.23% gap -> NORMAL
            morning_price=26085.0,
            bar_closes=[26060.0, 26160.0, 26020.0, 26170.0, 26085.0],  # high morning RV & >1.5x ratio
            india_vix=14.7,  # NORMAL
            atm_iv=15.0,  # NORMAL
        )
        # Case B: Opposing HIGH (EOD + Gap) and LOW (Morning RV + VIX) families -> LOW confidence
        eod_high = _sample_eod(
            "SENSEX",
            "2026-12-07",
            base_price=84000.0,
            range_pts=1400.0,  # 1.67% HIGH
            bar_closes=[83600.0, 84000.0, 83700.0, 84150.0, 83800.0, 84200.0],  # HIGH
            india_vix=10.5,  # LOW
            india_vix_prev=10.6,
            atm_iv=10.2,  # LOW
        )
        morn_mixed = _sample_morning(
            "SENSEX",
            "2026-12-08",
            open_price=84650.0,  # +0.77% HIGH gap
            morning_price=84655.0,
            bar_closes=[84650.0, 84652.0, 84651.0, 84653.0, 84655.0],  # LOW morning RV
            india_vix=10.4,  # LOW
            atm_iv=10.1,  # LOW
        )
        self.provider.register_eod(eod_norm)
        self.provider.register_morning(morn_rv_spike)
        self.provider.register_eod(eod_high)
        self.provider.register_morning(morn_mixed)

        ctrl = ShadowObserverController(self.provider, self.cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        nifty_cls = out["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(nifty_cls["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(nifty_cls["confidence"], "HIGH")
        self.assertEqual(nifty_cls["distinct_families_count"], 5)
        self.assertIn("not assumed statistically independent", nifty_cls["confidence_explanation"])
        fam_map = {f["family_id"]: f["vote"] for f in nifty_cls["family_votes"]}
        self.assertEqual(fam_map["MORNING_INTRADAY_VOL"], "HIGH")
        self.assertEqual(fam_map["OPENING_GAP"], "NORMAL")

        sensex_cls = out["session_report"]["instruments"]["SENSEX"]["classification"]
        self.assertEqual(sensex_cls["confidence"], "LOW")
        self.assertIn("Opposing", sensex_cls["confidence_explanation"])
        ctrl.close()

    def test_21_storage_path_traversal_and_symlink_protection(self) -> None:
        from shadow_observer.storage import ShadowStorage

        storage = ShadowStorage(self.cfg)
        # Path traversal tokens rejected
        with self.assertRaises(ValueError):
            storage.load_eod_snapshot("../logs/evil", "2026-12-07")
        with self.assertRaises(ValueError):
            storage.load_eod_snapshot("NIFTY", "../../evil")
        with self.assertRaises(ValueError):
            storage.write_report_files("../logs/escape", {}, "bad")

        # Symlink protection: real symlink on POSIX/capable FS, and mocked islink check fallback
        real_target = os.path.join(self.tmp_dir.name, "outside_target")
        os.makedirs(real_target, exist_ok=True)
        sym_root = os.path.join(self.tmp_dir.name, "symlink_root")
        symlink_created = False
        try:
            os.symlink(real_target, sym_root, target_is_directory=True)
            symlink_created = True
        except (OSError, NotImplementedError):
            symlink_created = False

        if symlink_created:
            with self.assertRaises(ValueError):
                ShadowStorage(ShadowObserverConfig(data_root=sym_root))
            # Symlinked subdirectory inside valid root must also be rejected
            sub_root = os.path.join(self.tmp_dir.name, "sub_sym_test")
            os.makedirs(sub_root, exist_ok=True)
            os.symlink(real_target, os.path.join(sub_root, "snapshots"), target_is_directory=True)
            with self.assertRaises(ValueError):
                ShadowStorage(ShadowObserverConfig(data_root=sub_root))
        else:
            from unittest.mock import patch

            with patch("shadow_observer.storage.os.path.islink", return_value=True):
                with self.assertRaises(ValueError):
                    ShadowStorage(ShadowObserverConfig(data_root=os.path.join(self.tmp_dir.name, "mock_sym")))

    def test_22_interrupted_persistence_and_recovery_consistency(self) -> None:
        from shadow_observer.storage import ShadowStorage

        # 1. Perform one clean EOD collection, then simulate crash artifacts:
        #    - orphan .tmp files in snapshots/ and state/
        #    - truncated/corrupt observer_state.json
        #    - trailing corrupt line in p1_classifications.jsonl
        self.provider.register_eod(_sample_eod("NIFTY", "2026-12-07"))
        self.provider.register_morning(_sample_morning("NIFTY", "2026-12-08"))
        self.provider.register_eod(_sample_eod("SENSEX", "2026-12-07", base_price=84000.0, range_pts=720.0))
        self.provider.register_morning(
            _sample_morning("SENSEX", "2026-12-08", open_price=84200.0, morning_price=84250.0)
        )

        ctrl1 = ShadowObserverController(self.provider, self.cfg)
        ctrl1.collect_eod("2026-12-07", reference_now_ist=datetime.datetime.fromisoformat("2026-12-07T15:35:00+05:30"))
        ctrl1.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        ctrl1.close()

        orphan_snap_tmp = os.path.join(self.cfg.data_root, "snapshots", "eod_NIFTY_2026-12-08.json.999.tmp")
        with open(orphan_snap_tmp, "w", encoding="utf-8") as f:
            f.write('{"partial": ')
        with open(os.path.join(self.cfg.data_root, "state", "observer_state.json"), "w", encoding="utf-8") as f:
            f.write('{"eod_snapshots": {CORRUPT')
        with open(os.path.join(self.cfg.data_root, "reports", "p1_classifications.jsonl"), "a", encoding="utf-8") as f:
            f.write('{"instrument": "NIFTY", "truncated": ')

        # 2. Recovery on restart via ShadowStorage.reconcile_from_disk()
        storage2 = ShadowStorage(self.cfg)
        recovered = storage2.reconcile_from_disk()
        self.assertFalse(os.path.exists(orphan_snap_tmp))
        self.assertIn("NIFTY:2026-12-07", recovered["eod_snapshots"])
        self.assertIn("SENSEX:2026-12-07", recovered["eod_snapshots"])
        self.assertIn("NIFTY:2026-12-08", recovered["session_classifications"])
        self.assertIn("2026-12-08", recovered["eligible_sessions"])
        corrupt_backups = [
            fn for fn in os.listdir(storage2.state_dir) if fn.startswith("observer_state.corrupt.")
        ]
        self.assertTrue(len(corrupt_backups) >= 1)

        # 3. Re-running on recovered state remains idempotent and does not duplicate eligible session
        ctrl2 = ShadowObserverController(self.provider, self.cfg)
        res2 = ctrl2.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        self.assertEqual(res2["session_report"]["instruments"]["NIFTY"]["record_status"], "DUPLICATE_SKIPPED")
        self.assertEqual(res2["experiment_summary"]["eligible_sessions_completed"], 1)
        ctrl2.close()

    def test_23_default_cli_and_omitted_reference_timestamp_enforces_freshness(self) -> None:
        import io
        import subprocess
        from contextlib import redirect_stdout
        from unittest.mock import patch
        import shadow_observer.controller as ctrl_mod
        import shadow_observer.validator as val_mod

        fixture_dir = os.path.join(self.tmp_dir.name, "cli_fixtures")
        os.makedirs(os.path.join(fixture_dir, "eod"), exist_ok=True)
        os.makedirs(os.path.join(fixture_dir, "morning"), exist_ok=True)

        def _write_eod_json(t_date: str) -> None:
            payload = {
                "instrument": "NIFTY",
                "trading_date": t_date,
                "source_timestamp_ist": f"{t_date}T15:30:00+05:30",
                "index_open": 26000.0,
                "index_high": 26150.0,
                "index_low": 25920.0,
                "index_close": 26080.0,
                "india_vix": 14.2,
                "india_vix_prev_close": 13.9,
                "atm_iv_pct": 14.5,
                "bars": [
                    {"timestamp_ist": f"{t_date}T15:00:00+05:30", "open": 26050, "high": 26070, "low": 26040, "close": 26060},
                    {"timestamp_ist": f"{t_date}T15:03:00+05:30", "open": 26060, "high": 26080, "low": 26055, "close": 26072},
                    {"timestamp_ist": f"{t_date}T15:06:00+05:30", "open": 26072, "high": 26085, "low": 26068, "close": 26080},
                ],
            }
            with open(os.path.join(fixture_dir, "eod", f"NIFTY_{t_date}.json"), "w", encoding="utf-8") as f:
                json.dump(payload, f)

        def _write_morning_json(t_date: str, ts_hhmm: str = "09:27:00") -> None:
            payload = {
                "instrument": "NIFTY",
                "trading_date": t_date,
                "source_timestamp_ist": f"{t_date}T{ts_hhmm}+05:30",
                "open_price": 26140.0,
                "morning_high": 26165.0,
                "morning_low": 26120.0,
                "morning_price": 26155.0,
                "india_vix": 14.4,
                "atm_iv_pct": 14.7,
                "atm_ce_premium": 180.0,
                "atm_pe_premium": 170.0,
                "bars": [
                    {"timestamp_ist": f"{t_date}T09:15:00+05:30", "open": 26140, "high": 26150, "low": 26130, "close": 26145},
                    {"timestamp_ist": f"{t_date}T09:18:00+05:30", "open": 26145, "high": 26160, "low": 26140, "close": 26150},
                    {"timestamp_ist": f"{t_date}T09:21:00+05:30", "open": 26150, "high": 26165, "low": 26145, "close": 26155},
                ],
            }
            with open(os.path.join(fixture_dir, "morning", f"NIFTY_{t_date}.json"), "w", encoding="utf-8") as f:
                json.dump(payload, f)

        # 1. Real unpatched CLI subprocess execution on an old 2026-12-01 EOD / 2026-12-02 morning fixture
        #    proves default wall-clock IST timestamp is generated inside main() and rejects stale snapshots.
        _write_eod_json("2026-12-01")
        _write_morning_json("2026-12-02", "09:27:00")
        cli_root_stale = os.path.join(self.tmp_dir.name, "cli_real_stale")
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "shadow_observer.controller",
                "--fixture-dir",
                fixture_dir,
                "--eod-date",
                "2026-12-01",
                "--morning-date",
                "2026-12-02",
                "--data-root",
                cli_root_stale,
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        cli_report_stale = json.loads(proc.stdout)
        self.assertEqual(cli_report_stale["instruments"]["NIFTY"]["validation"]["status_code"], "STALE_DATA")
        self.assertEqual(cli_report_stale["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)

        # 2. Simulate CLI main() running at 2026-12-08 09:28:00 IST with NO explicit reference_now_ist:
        fixed_now = datetime.datetime.fromisoformat("2026-12-08T09:28:00+05:30")

        class _FakeDateTimeModule:
            date = datetime.date
            time = datetime.time
            timedelta = datetime.timedelta
            timezone = datetime.timezone

            class datetime(datetime.datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed_now if tz is None else fixed_now.astimezone(tz)

        _write_eod_json("2026-12-07")
        _write_morning_json("2026-12-08", "09:27:00")
        cli_root_ok = os.path.join(self.tmp_dir.name, "cli_ok")
        with (
            patch.object(ctrl_mod, "datetime", _FakeDateTimeModule),
            patch.object(val_mod, "datetime", _FakeDateTimeModule),
            patch.object(
                sys,
                "argv",
                [
                    "shadow_observer.controller",
                    "--fixture-dir",
                    fixture_dir,
                    "--eod-date",
                    "2026-12-07",
                    "--morning-date",
                    "2026-12-08",
                    "--data-root",
                    cli_root_ok,
                ],
            ),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ctrl_mod.main()
            self.assertEqual(rc, 0)
            out_ok = json.loads(buf.getvalue())
            self.assertEqual(out_ok["instruments"]["NIFTY"]["classification"]["regime"], REGIME_NORMAL_VOL)
            self.assertEqual(out_ok["instruments"]["NIFTY"]["morning_snapshot"]["collected_at_ist"], fixed_now.isoformat())

        # 3. Same clock (2026-12-08 09:28:00 IST), omitted reference_now_ist:
        #    - Stale EOD (2026-12-03 -> >4 days) rejected as STALE_DATA
        #    - Stale Morning (09:21:00 -> 420s > 300s) rejected as STALE_DATA
        _write_eod_json("2026-12-03")
        with (
            patch.object(ctrl_mod, "datetime", _FakeDateTimeModule),
            patch.object(val_mod, "datetime", _FakeDateTimeModule),
        ):
            ctrl = ShadowObserverController(
                StaticFixtureProvider(fixture_dir),
                ShadowObserverConfig(data_root=os.path.join(self.tmp_dir.name, "omitted_ref_eod")),
            )
            res_stale_eod = ctrl.run_morning_session("2026-12-08", "2026-12-03")
            self.assertEqual(res_stale_eod["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "STALE_DATA")
            self.assertEqual(res_stale_eod["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
            ctrl.close()

            _write_morning_json("2026-12-08", "09:21:00")
            ctrl_m = ShadowObserverController(
                StaticFixtureProvider(fixture_dir),
                ShadowObserverConfig(data_root=os.path.join(self.tmp_dir.name, "omitted_ref_morn")),
            )
            res_stale_morn = ctrl_m.run_morning_session("2026-12-08", "2026-12-07")
            self.assertEqual(res_stale_morn["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"], "STALE_DATA")
            self.assertEqual(res_stale_morn["session_report"]["instruments"]["NIFTY"]["classification"]["regime"], REGIME_INSUFFICIENT)
            ctrl_m.close()

    def test_24_excl_lockfile_concurrency_active_over_10s_and_dead_pid_recovery(self) -> None:
        import socket
        import subprocess
        import time
        from dataclasses import replace
        from shadow_observer.storage import ShadowStorage

        excl_cfg = replace(
            self.cfg,
            data_root=os.path.join(self.tmp_dir.name, "excl_lock_p1"),
            force_excl_lock=True,
            lock_acquire_timeout_sec=10.0,
        )
        storage = ShadowStorage(excl_cfg)

        # A. Active lock held >10s (25s old) by a live PID must NOT be broken/deleted
        live_lock_payload = {
            "pid": os.getpid(),
            "tid": 999999,
            "host": socket.gethostname(),
            "lock_token": "live-owner-over-10s",
            "acquired_at_epoch": time.time() - 25.0,
        }
        with open(storage.lock_path, "w", encoding="utf-8") as f:
            json.dump(live_lock_payload, f)
        try:
            with self.assertRaises(TimeoutError):
                with storage._locked_transaction(acquire_timeout_sec=0.25):
                    pass  # pragma: no cover
            # Verify live owner's lockfile is still intact
            self.assertTrue(os.path.isfile(storage.lock_path))
            with open(storage.lock_path, "r", encoding="utf-8") as f:
                preserved = json.load(f)
            self.assertEqual(preserved["lock_token"], "live-owner-over-10s")
        finally:
            if os.path.exists(storage.lock_path):
                os.remove(storage.lock_path)

        # B. Stale lock held by a terminated PID must be safely reclaimed and recovered
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=10)
        stale_lock_payload = {
            "pid": dead_proc.pid,
            "tid": 1,
            "host": socket.gethostname(),
            "lock_token": "dead-owner-token",
            "acquired_at_epoch": time.time() - 2.0,
        }
        with open(storage.lock_path, "w", encoding="utf-8") as f:
            json.dump(stale_lock_payload, f)

        collector = EODSnapshotCollector(excl_cfg)
        eod_snap = collector.collect(
            _sample_eod("NIFTY", "2026-12-07"),
            collected_at_ist=datetime.datetime.fromisoformat("2026-12-07T15:35:00+05:30"),
        )
        status, _ = storage.save_eod_snapshot(eod_snap)
        self.assertEqual(status, "SAVED")
        self.assertFalse(os.path.exists(storage.lock_path))

        # C. Two real concurrent writer processes using O_EXCL lockfile protocol
        #    Verify no overlapping critical sections and no corrupted state.
        conc_root = os.path.join(self.tmp_dir.name, "excl_concurrent_writers")
        worker_code = (
            "import datetime, json, os, sys, time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from shadow_observer.config import ShadowObserverConfig\n"
            "from shadow_observer.models import ClassificationResult, EODSnapshot\n"
            "from shadow_observer.storage import ShadowStorage\n"
            "root = sys.argv[2]\n"
            "wid = sys.argv[3]\n"
            "active_marker = os.path.join(root, 'state', 'active_writer.txt')\n"
            "cfg = ShadowObserverConfig(data_root=root, force_excl_lock=True, lock_acquire_timeout_sec=15.0)\n"
            "st = ShadowStorage(cfg)\n"
            "for idx in range(1, 6):\n"
            "    tdate = f'2026-11-{10 + idx:02d}' if wid == 'A' else f'2026-11-{20 + idx:02d}'\n"
            "    inst = 'NIFTY' if wid == 'A' else 'SENSEX'\n"
            "    snap = EODSnapshot(inst, tdate, '2026-12-07T15:30:00+05:30', f'{tdate}T15:30:00+05:30', 26000.0, 26100.0, 25950.0, 26050.0, 150.0, 0.5758)\n"
            "    res, _ = st.save_eod_snapshot(snap)\n"
            "    assert res == 'SAVED', res\n"
            "    with st._locked_transaction():\n"
            "        assert not os.path.exists(active_marker), 'Overlap detected!'\n"
            "        with open(active_marker, 'w', encoding='utf-8') as mf: mf.write(wid)\n"
            "        time.sleep(0.02)\n"
            "        os.remove(active_marker)\n"
            "    cls = ClassificationResult(inst, tdate, tdate, 'NORMAL VOLATILITY', 'MEDIUM')\n"
            "    rstat = st.record_classification(cls, eligible_session=True)\n"
            "    assert rstat == 'RECORDED', rstat\n"
        )
        p_a = subprocess.Popen([sys.executable, "-c", worker_code, REPO_ROOT, conc_root, "A"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p_b = subprocess.Popen([sys.executable, "-c", worker_code, REPO_ROOT, conc_root, "B"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out_a, err_a = p_a.communicate(timeout=30)
        out_b, err_b = p_b.communicate(timeout=30)
        self.assertEqual(p_a.returncode, 0, f"Worker A failed: {err_a}")
        self.assertEqual(p_b.returncode, 0, f"Worker B failed: {err_b}")

        conc_storage = ShadowStorage(ShadowObserverConfig(data_root=conc_root, force_excl_lock=True))
        final_state = conc_storage.load_state()
        self.assertEqual(len(final_state["eod_snapshots"]), 10)
        self.assertEqual(len(final_state["session_classifications"]), 10)
        with open(conc_storage.history_jsonl_path, "r", encoding="utf-8") as f:
            jsonl_lines = [ln.strip() for ln in f if ln.strip()]
        self.assertEqual(len(jsonl_lines), 10)
        for ln in jsonl_lines:
            self.assertIsInstance(json.loads(ln), dict)

    def test_25_controlled_crash_recovery_snapshot_state_jsonl_and_concurrent(self) -> None:
        from unittest.mock import patch
        from shadow_observer.collectors import EODSnapshotCollector
        from shadow_observer.storage import ShadowStorage

        storage = ShadowStorage(self.cfg)
        collector = EODSnapshotCollector(self.cfg)
        snap1 = collector.collect(
            _sample_eod("NIFTY", "2026-12-07"),
            collected_at_ist=datetime.datetime.fromisoformat("2026-12-07T15:35:00+05:30"),
        )
        self.assertEqual(storage.save_eod_snapshot(snap1)[0], "SAVED")

        # 1. Crash during snapshot persistence (os.replace fails inside save_eod_snapshot)
        snap2 = collector.collect(
            _sample_eod("SENSEX", "2026-12-07", base_price=84000.0, range_pts=720.0),
            collected_at_ist=datetime.datetime.fromisoformat("2026-12-07T15:35:00+05:30"),
        )
        with patch("shadow_observer.storage.os.replace", side_effect=OSError("Simulated crash during snapshot replace")):
            with self.assertRaises(OSError):
                storage.save_eod_snapshot(snap2)

        # Target SENSEX snapshot must NOT exist, no .tmp left behind, NIFTY preserved
        self.assertIsNone(storage.load_eod_snapshot("SENSEX", "2026-12-07"))
        self.assertIsNotNone(storage.load_eod_snapshot("NIFTY", "2026-12-07"))
        leftover_tmps = [fn for fn in os.listdir(storage.snapshots_dir) if fn.endswith(".tmp")]
        self.assertEqual(leftover_tmps, [])
        self.assertNotIn("SENSEX:2026-12-07", storage.load_state()["eod_snapshots"])

        # 2. Crash between state update and JSONL append:
        #    State gets updated with NIFTY:2026-12-08 classification, while JSONL append crashes!
        cls_obj = ClassificationResult(
            instrument="NIFTY",
            trading_date="2026-12-08",
            prev_eod_date="2026-12-07",
            regime=REGIME_NORMAL_VOL,
            confidence="HIGH",
        )
        real_open = open

        def _fail_jsonl_append(path, mode="r", *args, **kwargs):
            if os.path.abspath(str(path)) == os.path.abspath(storage.history_jsonl_path) and "a" in mode:
                raise OSError("Simulated crash before JSONL append")
            return real_open(path, mode, *args, **kwargs)

        with patch("builtins.open", side_effect=_fail_jsonl_append):
            with self.assertRaises(OSError):
                storage.record_classification(cls_obj, eligible_session=True)

        # Confirm state has the record while JSONL is still missing/empty
        self.assertIn("NIFTY:2026-12-08", storage.load_state()["session_classifications"])
        self.assertFalse(os.path.exists(storage.history_jsonl_path))

        # 3. Restart & reconcile_from_disk() repairs JSONL from state cleanly & preserves idempotency
        storage_restarted = ShadowStorage(self.cfg)
        reconciled = storage_restarted.reconcile_from_disk()
        self.assertIn("NIFTY:2026-12-08", reconciled["session_classifications"])
        self.assertTrue(os.path.isfile(storage_restarted.history_jsonl_path))
        with open(storage_restarted.history_jsonl_path, "r", encoding="utf-8") as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["instrument"], "NIFTY")
        self.assertEqual(rows[0]["trading_date"], "2026-12-08")
        # Subsequent call remains idempotent (no duplicate JSONL entry)
        self.assertEqual(storage_restarted.record_classification(cls_obj, eligible_session=True), "DUPLICATE_SKIPPED")
        with open(storage_restarted.history_jsonl_path, "r", encoding="utf-8") as f:
            rows_after = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(rows_after), 1)

    def test_26_complete_bidirectional_jsonl_state_reconciliation(self) -> None:
        from shadow_observer.storage import ShadowStorage

        storage = ShadowStorage(self.cfg)

        # 1. Seed 4 distinct discrepancy scenarios between observer_state.json and p1_classifications.jsonl:
        #    (a) NIFTY:2026-12-02 -> identical in both, with duplicate identical line in JSONL
        #    (b) NIFTY:2026-12-03 -> present ONLY in State (missing in JSONL)
        #    (c) SENSEX:2026-12-04 -> present ONLY in JSONL (missing in State, eligible_sessions missing date)
        #    (d) NIFTY:2026-12-05 -> SAME KEY CONTENT CONFLICT (State=NORMAL/HIGH conf vs JSONL=HIGH/LOW conf)
        #    (e) SENSEX:2026-12-06 -> internal JSONL conflict (two differing valid JSONL lines, missing from State)
        #    (f) corrupt truncated JSONL line + missing-key JSONL dict
        rec_identical = ClassificationResult(
            instrument="NIFTY",
            trading_date="2026-12-02",
            prev_eod_date="2026-12-01",
            regime=REGIME_NORMAL_VOL,
            confidence="MEDIUM",
        ).to_dict()
        rec_state_only = ClassificationResult(
            instrument="NIFTY",
            trading_date="2026-12-03",
            prev_eod_date="2026-12-02",
            regime=REGIME_LOW_VOL,
            confidence="HIGH",
        ).to_dict()
        rec_jsonl_only = ClassificationResult(
            instrument="SENSEX",
            trading_date="2026-12-04",
            prev_eod_date="2026-12-03",
            regime=REGIME_HIGH_VOL,
            confidence="HIGH",
        ).to_dict()
        rec_conflict_state = ClassificationResult(
            instrument="NIFTY",
            trading_date="2026-12-05",
            prev_eod_date="2026-12-04",
            regime=REGIME_NORMAL_VOL,
            confidence="HIGH",
        ).to_dict()
        rec_conflict_jsonl = ClassificationResult(
            instrument="NIFTY",
            trading_date="2026-12-05",
            prev_eod_date="2026-12-04",
            regime=REGIME_HIGH_VOL,
            confidence="LOW",
        ).to_dict()
        rec_internal_old = ClassificationResult(
            instrument="SENSEX",
            trading_date="2026-12-06",
            prev_eod_date="2026-12-05",
            regime=REGIME_LOW_VOL,
            confidence="MEDIUM",
        ).to_dict()
        rec_internal_new = ClassificationResult(
            instrument="SENSEX",
            trading_date="2026-12-06",
            prev_eod_date="2026-12-05",
            regime=REGIME_HIGH_VOL,
            confidence="HIGH",
        ).to_dict()

        seeded_state = {
            "eod_snapshots": {},
            "morning_snapshots": {},
            "session_classifications": {
                "NIFTY:2026-12-02": rec_identical,
                "NIFTY:2026-12-03": rec_state_only,
                "NIFTY:2026-12-05": rec_conflict_state,
            },
            "eligible_sessions": ["2026-12-02", "2026-12-03", "2026-12-05"],
            "partial_failures": [],
        }
        storage.save_state(seeded_state)

        jsonl_lines = [
            json.dumps(rec_identical),
            json.dumps(rec_identical),  # duplicate identical
            json.dumps(rec_jsonl_only),
            json.dumps(rec_conflict_jsonl),
            json.dumps(rec_internal_old),
            json.dumps(rec_internal_new),
            '{"instrument": "NIFTY"}',  # missing trading_date -> corrupt
            '{"truncated": ',  # corrupt JSON
        ]
        with open(storage.history_jsonl_path, "w", encoding="utf-8") as f:
            f.write("\n".join(jsonl_lines) + "\n")

        # 2. Restart and run deterministic reconciliation
        restarted = ShadowStorage(self.cfg)
        reconciled = restarted.reconcile_from_disk()
        rep = reconciled["last_reconciliation_report"]

        self.assertEqual(rep["recovered_to_jsonl"], ["NIFTY:2026-12-03"])
        self.assertEqual(rep["recovered_to_state"], ["SENSEX:2026-12-04", "SENSEX:2026-12-06"])
        self.assertEqual(rep["deduplicated_jsonl_keys"], ["NIFTY:2026-12-02"])
        self.assertEqual(len(rep["discarded_corrupt_jsonl"]), 2)
        self.assertTrue(rep["corrupt_jsonl_backup_path"] and os.path.isfile(rep["corrupt_jsonl_backup_path"]))
        self.assertTrue(rep["rebuilt_state"])
        self.assertTrue(rep["rebuilt_jsonl"])

        # Both conflict types detected & authoritative policy honored
        conflict_map = {(c["key"], c["conflict_type"]): c for c in rep["conflicting_records"]}
        self.assertIn(("NIFTY:2026-12-05", "state_jsonl_mismatch"), conflict_map)
        self.assertEqual(conflict_map[("NIFTY:2026-12-05", "state_jsonl_mismatch")]["authoritative_source"], "state")
        self.assertIn(("SENSEX:2026-12-06", "jsonl_internal_duplicate_conflict"), conflict_map)

        # Authoritative State updated cleanly with JSONL-recovered records and eligible_sessions
        self.assertEqual(sorted(reconciled["session_classifications"].keys()), [
            "NIFTY:2026-12-02",
            "NIFTY:2026-12-03",
            "NIFTY:2026-12-05",
            "SENSEX:2026-12-04",
            "SENSEX:2026-12-06",
        ])
        self.assertEqual(reconciled["session_classifications"]["NIFTY:2026-12-05"]["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(reconciled["session_classifications"]["SENSEX:2026-12-06"]["regime"], REGIME_HIGH_VOL)
        self.assertEqual(reconciled["eligible_sessions"], [
            "2026-12-02",
            "2026-12-03",
            "2026-12-04",
            "2026-12-05",
            "2026-12-06",
        ])

        # Rebuilt JSONL matches State exactly (5 canonical lines, zero duplicates/corrupt)
        with open(restarted.history_jsonl_path, "r", encoding="utf-8") as f:
            rebuilt_rows = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(rebuilt_rows), 5)
        rebuilt_by_key = {f"{r['instrument']}:{r['trading_date']}": r for r in rebuilt_rows}
        self.assertEqual(rebuilt_by_key["NIFTY:2026-12-05"]["regime"], REGIME_NORMAL_VOL)
        self.assertIn("SENSEX:2026-12-04", rebuilt_by_key)

        # Displaced valid records preserved (never silently discarded) in reconciliation_conflicts.jsonl
        self.assertTrue(os.path.isfile(restarted.conflicts_jsonl_path))
        with open(restarted.conflicts_jsonl_path, "r", encoding="utf-8") as f:
            archived_conflicts = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(archived_conflicts), 2)
        archived_by_key = {c["key"]: c for c in archived_conflicts}
        self.assertEqual(archived_by_key["NIFTY:2026-12-05"]["displaced_record"]["regime"], REGIME_HIGH_VOL)
        self.assertEqual(archived_by_key["SENSEX:2026-12-06"]["displaced_record"]["regime"], REGIME_LOW_VOL)

        # 3. Second reconciliation run after restart is strictly idempotent (zero duplicate work/archives)
        restarted_again = ShadowStorage(self.cfg)
        second = restarted_again.reconcile_from_disk()
        rep2 = second["last_reconciliation_report"]
        self.assertEqual(rep2["recovered_to_jsonl"], [])
        self.assertEqual(rep2["recovered_to_state"], [])
        self.assertEqual(rep2["conflicting_records"], [])
        self.assertEqual(rep2["discarded_corrupt_jsonl"], [])
        self.assertEqual(rep2["deduplicated_jsonl_keys"], [])
        self.assertFalse(rep2["rebuilt_state"])
        self.assertFalse(rep2["rebuilt_jsonl"])
        with open(restarted_again.conflicts_jsonl_path, "r", encoding="utf-8") as f:
            self.assertEqual(len([ln for ln in f if ln.strip()]), 2)
        self.assertEqual(
            restarted_again.record_classification(
                ClassificationResult("SENSEX", "2026-12-04", "2026-12-03", REGIME_HIGH_VOL, "HIGH"),
                eligible_session=True,
            ),
            "DUPLICATE_SKIPPED",
        )

    def test_27_windows_lock_release_retry_failure_and_subsequent_recovery(self) -> None:
        import threading
        import time
        from dataclasses import replace
        from unittest.mock import patch
        from shadow_observer.storage import ShadowLockReleaseError, ShadowStorage

        cfg_lock = replace(
            self.cfg,
            data_root=os.path.join(self.tmp_dir.name, "excl_release_p2"),
            force_excl_lock=True,
            lock_acquire_timeout_sec=1.0,
            lock_release_timeout_sec=0.2,
        )
        storage_a = ShadowStorage(cfg_lock)

        # 1. Sharing-retry success: transient Windows PermissionError (or live open reader on Windows)
        #    clears within timeout -> release succeeds cleanly and lockfile is verified absent.
        if os.name == "nt":
            cfg_nt_retry = replace(cfg_lock, lock_release_timeout_sec=1.5)
            st_nt = ShadowStorage(cfg_nt_retry)
            release_holder_done = threading.Event()
            holder_started = threading.Event()

            with st_nt._locked_transaction():
                def _brief_reader_hold() -> None:
                    with open(st_nt.lock_path, "r", encoding="utf-8") as _:
                        holder_started.set()
                        time.sleep(0.12)
                    release_holder_done.set()

                t_hold = threading.Thread(target=_brief_reader_hold, daemon=True)
                t_hold.start()
                holder_started.wait(timeout=2.0)
            release_holder_done.wait(timeout=2.0)
            t_hold.join(timeout=2.0)
            self.assertFalse(os.path.exists(st_nt.lock_path))

        real_remove = os.remove
        attempts = {"count": 0}

        def _transient_perm_error(path, *args, **kwargs):
            if os.path.abspath(str(path)) == os.path.abspath(storage_a.lock_path):
                attempts["count"] += 1
                if attempts["count"] <= 3:
                    raise PermissionError(13, "Simulated transient WinError 32 sharing violation")
            return real_remove(path, *args, **kwargs)

        with patch("shadow_observer.storage.os.remove", side_effect=_transient_perm_error):
            with storage_a._locked_transaction():
                pass
        self.assertGreaterEqual(attempts["count"], 4)
        self.assertFalse(os.path.exists(storage_a.lock_path))

        # 2. Failed release when os.remove fails persistently -> must NEVER silently ignore:
        #    raises ShadowLockReleaseError loudly and writes RELEASE_FAILED diagnostics + marker.
        cfg_fail = replace(
            self.cfg,
            data_root=os.path.join(self.tmp_dir.name, "excl_release_fail"),
            force_excl_lock=True,
            lock_acquire_timeout_sec=0.2,
            lock_release_timeout_sec=0.12,
        )
        storage_fail = ShadowStorage(cfg_fail)

        def _always_fail_remove(path, *args, **kwargs):
            if os.path.abspath(str(path)) == os.path.abspath(storage_fail.lock_path):
                raise PermissionError(13, "Simulated persistent Windows lockfile handle")
            return real_remove(path, *args, **kwargs)

        with patch("shadow_observer.storage.os.remove", side_effect=_always_fail_remove):
            with self.assertRaises(ShadowLockReleaseError) as ctx_err:
                with storage_fail._locked_transaction():
                    pass
        self.assertIn("CRITICAL lock release failure", str(ctx_err.exception))
        self.assertTrue(os.path.isfile(storage_fail.lock_path))
        self.assertTrue(os.path.isfile(storage_fail.release_failed_path))
        self.assertTrue(os.path.isfile(storage_fail.lock_diagnostic_path))
        with open(storage_fail.lock_diagnostic_path, "r", encoding="utf-8") as f:
            diag = json.load(f)
        self.assertEqual(diag["status"], "RELEASE_FAILED")
        self.assertEqual(diag["recovery_status"], "PENDING_RECOVERY")

        # 3. Subsequent writer while lockfile STILL cannot be deleted must NOT mistake it for
        #    a normally active lock; it surfaces ShadowLockReleaseError (status=RELEASE_FAILED).
        storage_b = ShadowStorage(cfg_fail)
        with patch("shadow_observer.storage.os.remove", side_effect=_always_fail_remove):
            with self.assertRaises(ShadowLockReleaseError) as ctx_b:
                with storage_b._locked_transaction(acquire_timeout_sec=0.15):
                    pass  # pragma: no cover
        self.assertIn("RELEASE_FAILED", str(ctx_b.exception))
        self.assertNotIn("active shadow storage lock", str(ctx_b.exception))

        # 4. Once transient lock hold clears (even though original PID == os.getpid() is STILL ALIVE),
        #    subsequent writer safely reclaims RELEASE_FAILED lock, marks diagnostics RECOVERED,
        #    persists snapshot cleanly, and leaves zero stray lockfiles.
        collector = EODSnapshotCollector(cfg_fail)
        snap = collector.collect(
            _sample_eod("NIFTY", "2026-12-07"),
            collected_at_ist=datetime.datetime.fromisoformat("2026-12-07T15:35:00+05:30"),
        )
        save_status, _ = storage_b.save_eod_snapshot(snap)
        self.assertEqual(save_status, "SAVED")
        self.assertFalse(os.path.exists(storage_fail.lock_path))
        self.assertFalse(os.path.exists(storage_fail.release_failed_path))
        with open(storage_fail.lock_diagnostic_path, "r", encoding="utf-8") as f:
            diag_after = json.load(f)
        self.assertEqual(diag_after["recovery_status"], "RECOVERED")

        # 5. Also verify silent no-op unlink failure is caught by release verification!
        cfg_silent = replace(
            self.cfg,
            data_root=os.path.join(self.tmp_dir.name, "excl_silent_unlink"),
            force_excl_lock=True,
            lock_acquire_timeout_sec=0.2,
            lock_release_timeout_sec=0.12,
        )
        st_silent = ShadowStorage(cfg_silent)
        with patch("shadow_observer.storage.os.remove", return_value=None):
            with self.assertRaises(ShadowLockReleaseError):
                with st_silent._locked_transaction():
                    pass


if __name__ == "__main__":
    unittest.main()
