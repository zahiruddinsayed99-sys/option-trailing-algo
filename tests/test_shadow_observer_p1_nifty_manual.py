"""NIFTY-first validation scenarios, manual CSV/JSON workflow, and reporting tests for P1 Shadow Observer."""

from __future__ import annotations

import ast
import csv
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from shadow_observer import ShadowObserverConfig, ShadowObserverController
from shadow_observer.manual_input import import_manual_csv_to_fixtures, write_manual_templates
from shadow_observer.models import (
    REGIME_HIGH_VOL,
    REGIME_INSUFFICIENT,
    REGIME_LOW_VOL,
    REGIME_NORMAL_VOL,
)
from shadow_observer.providers import StaticFixtureProvider


def _bars_3m(date_str: str, start_hhmm: str, closes: list[float], spread: float = 4.0) -> list[dict]:
    hh, mm = map(int, start_hhmm.split(":"))
    base_dt = datetime.datetime.fromisoformat(f"{date_str}T{hh:02d}:{mm:02d}:00+05:30")
    out = []
    prev_c = closes[0]
    for idx, c in enumerate(closes):
        ts = base_dt + datetime.timedelta(minutes=idx * 3)
        o = prev_c
        out.append(
            {
                "timestamp_ist": ts.isoformat(),
                "open": round(o, 2),
                "high": round(max(o, c) + spread, 2),
                "low": round(min(o, c) - spread, 2),
                "close": round(c, 2),
                "volume": 1000.0 + idx * 100.0,
            }
        )
        prev_c = c
    return out


class TestShadowObserverNiftyManualP1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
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

    def _run_nifty_pair(
        self,
        name: str,
        eod_payload: dict,
        morn_payload: dict,
        *,
        cfg_override: ShadowObserverConfig | None = None,
        ref_now: datetime.datetime | None = None,
    ) -> dict:
        fix_dir = os.path.join(self.tmp_dir.name, f"fix_{name}")
        os.makedirs(os.path.join(fix_dir, "eod"), exist_ok=True)
        os.makedirs(os.path.join(fix_dir, "morning"), exist_ok=True)
        e_date = eod_payload["trading_date"]
        m_date = morn_payload["trading_date"]
        with open(os.path.join(fix_dir, "eod", f"NIFTY_{e_date}.json"), "w", encoding="utf-8") as f:
            json.dump(eod_payload, f)
        with open(os.path.join(fix_dir, "morning", f"NIFTY_{m_date}.json"), "w", encoding="utf-8") as f:
            json.dump(morn_payload, f)

        cfg = cfg_override or ShadowObserverConfig(
            instruments=("NIFTY",),
            data_root=os.path.join(self.tmp_dir.name, f"out_{name}"),
        )
        ctrl = ShadowObserverController(StaticFixtureProvider(fix_dir), cfg)
        try:
            return ctrl.run_morning_session(
                m_date,
                e_date,
                reference_now_ist=ref_now if ref_now is not None else self.ref_now,
            )
        finally:
            ctrl.close()

    def test_01_nifty_11_validation_scenarios_via_static_fixtures(self) -> None:
        base_eod = {
            "instrument": "NIFTY",
            "trading_date": "2026-12-07",
            "source_timestamp_ist": "2026-12-07T15:30:00+05:30",
            "index_open": 25960.0,
            "index_high": 26110.0,
            "index_low": 25890.0,
            "index_close": 26000.0,
            "bars": _bars_3m("2026-12-07", "15:00", [25980, 26000, 26015, 25990, 26005, 26000]),
            "india_vix": 14.5,
            "india_vix_prev_close": 14.2,
            "atm_iv_pct": 14.8,
            "expiry_date": "2026-12-10",
            "data_source": "manual-data-based",
        }
        base_morn = {
            "instrument": "NIFTY",
            "trading_date": "2026-12-08",
            "source_timestamp_ist": "2026-12-08T09:28:00+05:30",
            "open_price": 26065.0,
            "morning_high": 26100.0,
            "morning_low": 26045.0,
            "morning_price": 26068.0,
            "bars": _bars_3m("2026-12-08", "09:15", [26065, 26085, 26065, 26088, 26068]),
            "india_vix": 14.9,
            "atm_iv_pct": 15.1,
            "atm_ce_premium": 185.0,
            "atm_pe_premium": 175.0,
            "expiry_date": "2026-12-10",
            "data_source": "manual-data-based",
        }

        def _assert_votes(cls_dict: dict, expected_rules: dict[str, str], expected_fams: dict[str, str]) -> None:
            rule_map = {r["rule_id"]: r for r in cls_dict["rule_trace"]}
            fam_map = {f["family_id"]: f["vote"] for f in cls_dict["family_votes"]}
            for rid, evote in expected_rules.items():
                self.assertEqual(rule_map[rid]["vote"], evote, f"{rid} got {rule_map[rid]}")
            for fid, evote in expected_fams.items():
                self.assertEqual(fam_map[fid], evote, f"{fid} got {fam_map}")

        # 1. HIGH volatility (all 7 rules HIGH, all 5 families HIGH)
        hi_eod = {
            **base_eod,
            "index_high": 26230.0,
            "index_low": 25810.0,  # 1.6154% >= 1.40% -> HIGH
            "bars": _bars_3m("2026-12-07", "15:00", [25950, 25990, 25955, 26000, 25960, 26005]),  # ~30.31% >= 20% -> HIGH
            "india_vix": 19.8,
            "india_vix_prev_close": 18.2,
            "atm_iv_pct": 21.5,
        }
        hi_morn = {
            **base_morn,
            "open_price": 26250.0,  # +0.9615% >= 0.65% -> HIGH
            "morning_high": 26340.0,
            "morning_low": 26230.0,
            "morning_price": 26255.0,
            "bars": _bars_3m("2026-12-08", "09:15", [26250, 26315, 26240, 26325, 26255]),  # ~57.79% >= 20% & ~1.91x >= 1.50x -> HIGH
            "india_vix": 21.2,
            "atm_iv_pct": 23.5,
        }
        res_hi = self._run_nifty_pair("hi", hi_eod, hi_morn)
        hi_cls = res_hi["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(hi_cls["regime"], REGIME_HIGH_VOL)
        self.assertEqual(hi_cls["confidence"], "HIGH")
        self.assertEqual(hi_cls["evidence_status"], "FULL_EVIDENCE")
        self.assertEqual(hi_cls["distinct_families_count"], 5)
        _assert_votes(
            hi_cls,
            {
                "R1_EOD_RANGE_PCT": "HIGH",
                "R2_EOD_RV_PCT": "HIGH",
                "R3_OPENING_GAP_ABS_PCT": "HIGH",
                "R4_MORNING_RV_PCT": "HIGH",
                "R5_RV_MORNING_TO_EOD_RATIO": "HIGH",
                "R6_INDIA_VIX_LEVEL": "HIGH",
                "R7_ATM_IV_PCT": "HIGH",
            },
            {
                "EOD_PRICE_VOLATILITY": "HIGH",
                "OPENING_GAP": "HIGH",
                "MORNING_INTRADAY_VOL": "HIGH",
                "INDIA_VIX": "HIGH",
                "ATM_IV": "HIGH",
            },
        )

        # 2. NORMAL volatility (all 7 rules NORMAL, all 5 families NORMAL)
        res_norm = self._run_nifty_pair("norm", base_eod, base_morn)
        norm_cls = res_norm["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(norm_cls["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(norm_cls["confidence"], "HIGH")
        self.assertEqual(norm_cls["evidence_status"], "FULL_EVIDENCE")
        self.assertEqual(norm_cls["distinct_families_count"], 5)
        _assert_votes(
            norm_cls,
            {
                "R1_EOD_RANGE_PCT": "NORMAL",
                "R2_EOD_RV_PCT": "NORMAL",
                "R3_OPENING_GAP_ABS_PCT": "NORMAL",
                "R4_MORNING_RV_PCT": "NORMAL",
                "R5_RV_MORNING_TO_EOD_RATIO": "NORMAL",
                "R6_INDIA_VIX_LEVEL": "NORMAL",
                "R7_ATM_IV_PCT": "NORMAL",
            },
            {
                "EOD_PRICE_VOLATILITY": "NORMAL",
                "OPENING_GAP": "NORMAL",
                "MORNING_INTRADAY_VOL": "NORMAL",
                "INDIA_VIX": "NORMAL",
                "ATM_IV": "NORMAL",
            },
        )

        # 3. LOW volatility (all 7 rules LOW, all 5 families LOW)
        lo_eod = {
            **base_eod,
            "index_high": 26050.0,
            "index_low": 25960.0,  # 0.3462% < 0.60% -> LOW
            "bars": _bars_3m("2026-12-07", "15:00", [25995, 26000, 25998, 26003, 26001, 26000]),  # ~2.51% < 10% -> LOW
            "india_vix": 10.8,
            "india_vix_prev_close": 11.0,
            "atm_iv_pct": 10.2,
        }
        lo_morn = {
            **base_morn,
            "open_price": 26020.0,  # +0.0769% < 0.20% -> LOW
            "morning_high": 26035.0,
            "morning_low": 26015.0,
            "morning_price": 26025.0,
            "bars": _bars_3m("2026-12-08", "09:15", [26020, 26022, 26021, 26024, 26025]),  # ~1.16% < 10%, 0.46x < 0.70x -> LOW
            "india_vix": 10.6,
            "atm_iv_pct": 9.8,
        }
        res_lo = self._run_nifty_pair("lo", lo_eod, lo_morn)
        lo_cls = res_lo["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(lo_cls["regime"], REGIME_LOW_VOL)
        self.assertEqual(lo_cls["confidence"], "HIGH")
        self.assertEqual(lo_cls["evidence_status"], "FULL_EVIDENCE")
        self.assertEqual(lo_cls["distinct_families_count"], 5)
        _assert_votes(
            lo_cls,
            {
                "R1_EOD_RANGE_PCT": "LOW",
                "R2_EOD_RV_PCT": "LOW",
                "R3_OPENING_GAP_ABS_PCT": "LOW",
                "R4_MORNING_RV_PCT": "LOW",
                "R5_RV_MORNING_TO_EOD_RATIO": "LOW",
                "R6_INDIA_VIX_LEVEL": "LOW",
                "R7_ATM_IV_PCT": "LOW",
            },
            {
                "EOD_PRICE_VOLATILITY": "LOW",
                "OPENING_GAP": "LOW",
                "MORNING_INTRADAY_VOL": "LOW",
                "INDIA_VIX": "LOW",
                "ATM_IV": "LOW",
            },
        )

        # 4. Opening gap isolated HIGH (0.85%) while remaining 6 rules & 4 families are strictly NORMAL
        gap_morn = {
            **base_morn,
            "open_price": 26221.0,  # +0.85% -> HIGH gap
            "morning_high": 26250.0,
            "morning_low": 26205.0,
            "morning_price": 26224.0,
            "bars": _bars_3m("2026-12-08", "09:15", [26221, 26241, 26221, 26244, 26224]),  # ~16.23% NORMAL, ~1.26x NORMAL
        }
        res_gap = self._run_nifty_pair("gap", base_eod, gap_morn)
        gap_cls = res_gap["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(gap_cls["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(gap_cls["confidence"], "HIGH")
        self.assertEqual(gap_cls["distinct_families_count"], 5)
        _assert_votes(
            gap_cls,
            {
                "R1_EOD_RANGE_PCT": "NORMAL",
                "R2_EOD_RV_PCT": "NORMAL",
                "R3_OPENING_GAP_ABS_PCT": "HIGH",
                "R4_MORNING_RV_PCT": "NORMAL",
                "R5_RV_MORNING_TO_EOD_RATIO": "NORMAL",
                "R6_INDIA_VIX_LEVEL": "NORMAL",
                "R7_ATM_IV_PCT": "NORMAL",
            },
            {
                "EOD_PRICE_VOLATILITY": "NORMAL",
                "OPENING_GAP": "HIGH",
                "MORNING_INTRADAY_VOL": "NORMAL",
                "INDIA_VIX": "NORMAL",
                "ATM_IV": "NORMAL",
            },
        )

        # 5. Missing morning candles (bars=[])
        no_morn_bars = {**base_morn, "bars": []}
        res_nomorn = self._run_nifty_pair("no_morn_bars", base_eod, no_morn_bars)
        nom_cls = res_nomorn["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(nom_cls["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(nom_cls["distinct_families_count"], 4)
        self.assertIn("morning_realized_vol_pct", nom_cls["missing_optional_metrics"])

        # 6. Missing daily history (bars=[] and prior_daily_closes=[])
        no_eod_hist = {**base_eod, "bars": [], "prior_daily_closes": []}
        res_nohist = self._run_nifty_pair("no_eod_hist", no_eod_hist, base_morn)
        noh_cls = res_nohist["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(noh_cls["regime"], REGIME_NORMAL_VOL)
        self.assertIn("eod_realized_vol_pct", noh_cls["missing_optional_metrics"])
        self.assertIn("rv_morning_to_eod_ratio", noh_cls["missing_optional_metrics"])

        # 7. Missing VIX
        no_vix_eod = {**base_eod, "india_vix": None, "india_vix_prev_close": None}
        no_vix_morn = {**base_morn, "india_vix": None}
        res_novix = self._run_nifty_pair("no_vix", no_vix_eod, no_vix_morn)
        nov_cls = res_novix["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(nov_cls["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(nov_cls["distinct_families_count"], 4)
        self.assertIn("india_vix", nov_cls["missing_optional_metrics"])

        # 8. Missing ATM IV
        no_iv_eod = {**base_eod, "atm_iv_pct": None}
        no_iv_morn = {**base_morn, "atm_iv_pct": None}
        res_noiv = self._run_nifty_pair("no_iv", no_iv_eod, no_iv_morn)
        noi_cls = res_noiv["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(noi_cls["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(noi_cls["distinct_families_count"], 4)
        self.assertIn("atm_iv_pct", noi_cls["missing_optional_metrics"])

        # 9. Stale EOD snapshot (age > 4 days -> Dec 01 vs Dec 08)
        stale_eod = {
            **base_eod,
            "trading_date": "2026-12-01",
            "source_timestamp_ist": "2026-12-01T15:30:00+05:30",
            "bars": _bars_3m("2026-12-01", "15:00", [25980, 26000, 26015, 25990, 26005, 26000]),
        }
        res_stale_eod = self._run_nifty_pair("stale_eod", stale_eod, base_morn)
        self.assertEqual(
            res_stale_eod["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"],
            "STALE_DATA",
        )
        self.assertEqual(
            res_stale_eod["session_report"]["instruments"]["NIFTY"]["classification"]["regime"],
            REGIME_INSUFFICIENT,
        )

        # 10. Stale morning snapshot (09:21 checked at 09:29 -> 480s > 300s)
        stale_morn = {**base_morn, "source_timestamp_ist": "2026-12-08T09:21:00+05:30"}
        res_stale_morn = self._run_nifty_pair("stale_morn", base_eod, stale_morn)
        self.assertEqual(
            res_stale_morn["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"],
            "STALE_DATA",
        )
        self.assertEqual(
            res_stale_morn["session_report"]["instruments"]["NIFTY"]["classification"]["regime"],
            REGIME_INSUFFICIENT,
        )

        # 11. Insufficient evidence families (only 2/5 available when min_distinct_families=3)
        base_strict = ShadowObserverConfig(
            instruments=("NIFTY",),
            data_root=os.path.join(self.tmp_dir.name, "out_insuff"),
        )
        strict_cfg = replace(
            base_strict,
            thresholds=replace(base_strict.thresholds, min_distinct_families=3),
        )
        min_eod = {**base_eod, "bars": [], "prior_daily_closes": [], "india_vix": None, "atm_iv_pct": None}
        min_morn = {**base_morn, "bars": [], "india_vix": None, "atm_iv_pct": None}
        res_insuff = self._run_nifty_pair("insuff", min_eod, min_morn, cfg_override=strict_cfg)
        ins_cls = res_insuff["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(ins_cls["distinct_families_count"], 2)
        self.assertEqual(ins_cls["regime"], REGIME_INSUFFICIENT)
        self.assertEqual(ins_cls["evidence_status"], "INSUFFICIENT_EVIDENCE")

        # 12 (2-family default LIMITED_EVIDENCE check): mandatory OHLC only -> permitted by default,
        # capped at LOW confidence and explicitly labelled LIMITED_EVIDENCE (not equivalent to 5-family).
        res_lim = self._run_nifty_pair("limited_2fam", min_eod, min_morn)
        lim_cls = res_lim["session_report"]["instruments"]["NIFTY"]["classification"]
        self.assertEqual(lim_cls["distinct_families_count"], 2)
        self.assertEqual(lim_cls["regime"], REGIME_NORMAL_VOL)
        self.assertEqual(lim_cls["evidence_status"], "LIMITED_EVIDENCE")
        self.assertEqual(lim_cls["confidence"], "LOW")
        self.assertIn("LIMITED_EVIDENCE", lim_cls["confidence_explanation"])
        self.assertIn("NOT equivalent to a full 5-family", lim_cls["confidence_explanation"])
        self.assertEqual(res_lim["session_report"]["trader_report"]["NIFTY"]["evidence_status"], "LIMITED_EVIDENCE")

    def test_02_manual_csv_workflow_templates_and_auto_derived_atm_dte(self) -> None:
        tpl_dir = os.path.join(self.tmp_dir.name, "templates")
        tpls = write_manual_templates(tpl_dir, instrument="NIFTY", eod_date="2026-12-07", morning_date="2026-12-08")
        for path in tpls.values():
            self.assertTrue(os.path.isfile(path))

        # Populate trader CSVs with raw values only (blank optional VIX/IV -> preserved as None, NOT 0)
        eod_csv = os.path.join(self.tmp_dir.name, "eod_input.csv")
        morn_csv = os.path.join(self.tmp_dir.name, "morn_input.csv")
        eod_bars_csv = os.path.join(self.tmp_dir.name, "eod_bars.csv")
        morn_bars_csv = os.path.join(self.tmp_dir.name, "morn_bars.csv")

        with open(eod_csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow([
                "instrument", "trading_date", "source_timestamp_ist",
                "index_open", "index_high", "index_low", "index_close",
                "prior_daily_closes", "india_vix", "india_vix_prev_close", "atm_iv_pct", "expiry_date",
            ])
            w.writerow(["NIFTY", "2026-12-07", "15:30:00", "25960", "26110", "25890", "26018", "", "", "", "", "2026-12-10"])

        with open(morn_csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow([
                "instrument", "trading_date", "source_timestamp_ist",
                "open_price", "morning_high", "morning_low", "morning_price",
                "india_vix", "atm_iv_pct", "atm_ce_premium", "atm_pe_premium", "futures_or_option_volume", "expiry_date",
            ])
            w.writerow(["NIFTY", "2026-12-08", "09:28:00", "26075", "26110", "26050", "26092", "", "", "185", "175", "45000", "2026-12-10"])

        with open(eod_bars_csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["timestamp_ist", "open", "high", "low", "close"])
            for b in _bars_3m("2026-12-07", "15:00", [25980, 26000, 26015, 25995, 26018]):
                w.writerow([b["timestamp_ist"], b["open"], b["high"], b["low"], b["close"]])

        with open(morn_bars_csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["timestamp_ist", "open", "high", "low", "close"])
            for b in _bars_3m("2026-12-08", "09:15", [26075, 26085, 26078, 26095, 26092]):
                w.writerow([b["timestamp_ist"], b["open"], b["high"], b["low"], b["close"]])

        fix_dir = os.path.join(self.tmp_dir.name, "manual_fixtures")
        written = import_manual_csv_to_fixtures(
            fixture_dir=fix_dir,
            eod_csv=eod_csv,
            morning_csv=morn_csv,
            eod_bars_csv=eod_bars_csv,
            morning_bars_csv=morn_bars_csv,
        )
        self.assertTrue(os.path.isfile(written["eod"]))
        self.assertTrue(os.path.isfile(written["morning"]))

        cfg = ShadowObserverConfig(
            instruments=("NIFTY",),
            data_root=os.path.join(self.tmp_dir.name, "manual_out"),
        )
        ctrl = ShadowObserverController(StaticFixtureProvider(fix_dir), cfg)
        out = ctrl.run_morning_session("2026-12-08", "2026-12-07", reference_now_ist=self.ref_now)
        ctrl.close()

        nifty = out["session_report"]["instruments"]["NIFTY"]
        # Auto-derived ATM strike (26092 -> 26100) & DTE (Dec 10 - Dec 8 = 2)
        self.assertEqual(nifty["morning_snapshot"]["atm_strike"], 26100.0)
        self.assertEqual(nifty["morning_snapshot"]["dte"], 2)
        # Missing VIX/IV remain None/unavailable, NEVER silently replaced with 0
        self.assertIsNone(nifty["morning_snapshot"]["india_vix"])
        self.assertIsNone(nifty["morning_snapshot"]["atm_iv_pct"])
        self.assertEqual(nifty["classification"]["regime"], REGIME_NORMAL_VOL)

        t_view = out["session_report"]["trader_report"]["NIFTY"]
        self.assertEqual(t_view["data_provenance"], "manual-data-based")
        self.assertEqual(t_view["execution_clock"], "TEST_INJECTED")
        self.assertEqual(t_view["calculated_values"]["derived_atm_strike"], 26100.0)
        self.assertEqual(t_view["calculated_values"]["derived_dte"], 2)

        with open(out["session_report"]["report_files"]["markdown"], "r", encoding="utf-8") as f:
            md_txt = f.read()
        self.assertIn("R1_EOD_RANGE_PCT", md_txt)
        self.assertIn("EOD_PRICE_VOLATILITY", md_txt)
        self.assertIn("manual-data-based", md_txt)
        self.assertIn("[TEST_INJECTED]", md_txt)

    def test_03_missing_candle_interval_and_dte_expiry_mismatch_fail_closed(self) -> None:
        # Missing 09:21 bar inside 3m series -> MISSING_BAR_INTERVAL -> INSUFFICIENT DATA
        gapped_bars = _bars_3m("2026-12-08", "09:15", [26065, 26075, 26080, 26085])
        # Delete the 09:21 bar (index 2) leaving 09:15, 09:18, 09:24
        del gapped_bars[2]
        eod_ok = {
            "instrument": "NIFTY",
            "trading_date": "2026-12-07",
            "source_timestamp_ist": "2026-12-07T15:30:00+05:30",
            "index_open": 25960.0,
            "index_high": 26110.0,
            "index_low": 25890.0,
            "index_close": 26000.0,
            "bars": _bars_3m("2026-12-07", "15:00", [25980, 26000, 26015, 25995]),
        }
        morn_gap = {
            "instrument": "NIFTY",
            "trading_date": "2026-12-08",
            "source_timestamp_ist": "2026-12-08T09:28:00+05:30",
            "open_price": 26065.0,
            "morning_high": 26100.0,
            "morning_low": 26050.0,
            "morning_price": 26085.0,
            "bars": gapped_bars,
        }
        res_gap = self._run_nifty_pair("bar_gap", eod_ok, morn_gap)
        self.assertEqual(
            res_gap["session_report"]["instruments"]["NIFTY"]["validation"]["status_code"],
            "MISSING_BAR_INTERVAL",
        )
        self.assertEqual(
            res_gap["session_report"]["instruments"]["NIFTY"]["classification"]["regime"],
            REGIME_INSUFFICIENT,
        )

        # Inconsistent DTE vs expiry_date (Dec 10 - Dec 8 = 2, supplied dte=5)
        morn_bad_dte = {
            "instrument": "NIFTY",
            "trading_date": "2026-12-08",
            "source_timestamp_ist": "2026-12-08T09:28:00+05:30",
            "open_price": 26065.0,
            "morning_high": 26100.0,
            "morning_low": 26050.0,
            "morning_price": 26085.0,
            "expiry_date": "2026-12-10",
            "dte": 5,
        }
        res_dte = self._run_nifty_pair("bad_dte", eod_ok, morn_bad_dte)
        self.assertFalse(res_dte["session_report"]["instruments"]["NIFTY"]["validation"]["is_valid"])
        self.assertEqual(
            res_dte["session_report"]["instruments"]["NIFTY"]["classification"]["regime"],
            REGIME_INSUFFICIENT,
        )

    def test_04_cli_nifty_only_validate_only_and_wall_clock_stale_rejection(self) -> None:
        fix_dir = os.path.join(self.tmp_dir.name, "cli_nifty_fix")
        os.makedirs(os.path.join(fix_dir, "eod"), exist_ok=True)
        os.makedirs(os.path.join(fix_dir, "morning"), exist_ok=True)
        with open(os.path.join(fix_dir, "eod", "NIFTY_2026-12-07.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "instrument": "NIFTY",
                    "trading_date": "2026-12-07",
                    "source_timestamp_ist": "2026-12-07T15:30:00+05:30",
                    "index_open": 25960.0,
                    "index_high": 26110.0,
                    "index_low": 25890.0,
                    "index_close": 26000.0,
                    "raw_metadata": {"data_source": "manual-data-based"},
                },
                f,
            )
        with open(os.path.join(fix_dir, "morning", "NIFTY_2026-12-08.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "instrument": "NIFTY",
                    "trading_date": "2026-12-08",
                    "source_timestamp_ist": "2026-12-08T09:28:00+05:30",
                    "open_price": 26065.0,
                    "morning_high": 26100.0,
                    "morning_low": 26050.0,
                    "morning_price": 26085.0,
                    "raw_metadata": {"data_source": "manual-data-based"},
                },
                f,
            )

        out_root = os.path.join(self.tmp_dir.name, "cli_nifty_out")
        # 1. --validate-only on wall-clock post-15:30 IST fails closed with exit 1 & STALE_DATA
        proc_val = subprocess.run(
            [
                sys.executable,
                "-m",
                "shadow_observer.controller",
                "--fixture-dir",
                fix_dir,
                "--eod-date",
                "2026-12-07",
                "--morning-date",
                "2026-12-08",
                "--instrument",
                "NIFTY",
                "--validate-only",
                "--data-root",
                out_root,
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_val.returncode, 1)
        val_json = json.loads(proc_val.stdout)
        self.assertEqual(list(val_json["instruments"].keys()), ["NIFTY"])
        self.assertEqual(val_json["instruments"]["NIFTY"]["validation"]["status_code"], "STALE_DATA")
        # Must not persist state/snapshots in --validate-only mode
        self.assertFalse(os.path.exists(os.path.join(out_root, "snapshots", "morning_NIFTY_2026-12-08.json")))

        # 2. Normal wall-clock CLI run with --format text prints trader report + STALE_DATA -> INSUFFICIENT DATA
        proc_txt = subprocess.run(
            [
                sys.executable,
                "-m",
                "shadow_observer.controller",
                "--fixture-dir",
                fix_dir,
                "--eod-date",
                "2026-12-07",
                "--morning-date",
                "2026-12-08",
                "--instrument",
                "NIFTY",
                "--format",
                "text",
                "--data-root",
                out_root,
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("[NIFTY] Regime: INSUFFICIENT DATA", proc_txt.stdout)
        self.assertIn("STALE_DATA", proc_txt.stdout)
        self.assertIn("WALL_CLOCK_IST", proc_txt.stdout)

    def test_05_manual_input_has_no_trading_or_live_api_imports(self) -> None:
        forbidden = {"broker_adapter", "config", "openalgo", "engines", "morning_launch", "urllib", "requests", "http"}
        with open(os.path.join(REPO_ROOT, "shadow_observer", "manual_input.py"), "r", encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename="manual_input.py")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], forbidden)


if __name__ == "__main__":
    unittest.main()
