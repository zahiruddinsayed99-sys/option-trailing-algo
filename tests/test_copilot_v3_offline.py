"""Offline unit tests for SwingPilot V3.0 Step 1A: Freshness, Greeks, and HTF Levels."""

from __future__ import annotations

import datetime
import os
import sys
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from web_app.backend.config import (
    EST_ROUNDTRIP_CHARGES_RS,
    IST,
    MAX_BAR_AGE_SEC,
    MAX_QUOTE_AGE_SEC,
    RISK_FREE_RATE,
)
from web_app.backend.schemas import (
    DualHorizonTargets,
    FreshnessInfo,
    HorizonTarget,
    HtfLevelsInfo,
    OptionGreeksInfo,
    VirtualLifecycle,
)
from web_app.backend.services.freshness import evaluate_freshness
from web_app.backend.services.greeks import (
    bs_price,
    compute_ivp,
    compute_option_greeks,
    solve_implied_volatility,
)
from web_app.backend.services.levels_htf import (
    compute_htf_alignment,
    compute_opening_range,
    compute_pdh_pdl,
    compute_swing_invalidation,
)
from web_app.backend.services.regime import (
    score_index_buyer_regime,
    score_stock_buyer_setup,
)
from web_app.backend.services.risk_math import (
    build_dual_horizon_targets,
    compute_post_friction_max_loss_rs,
)
from web_app.backend.services.screener import evaluate_contract_quote
from web_app.backend.routers.setup import enrich_inspect_with_v3
from web_app.backend.schemas import (
    DualEntryPlan,
    LifecycleState,
    SetupEvaluateResponse,
    SetupInspectResponse,
    StrategyScorecard,
)


class TestFreshnessGate(unittest.TestCase):
    def setUp(self) -> None:
        self.now_ist = datetime.datetime(2026, 12, 18, 10, 15, 30, tzinfo=IST)

    def test_fresh_iso_epoch_sec_and_ms(self) -> None:
        iso_ts = (self.now_ist - datetime.timedelta(seconds=4)).isoformat()
        res_iso = evaluate_freshness(iso_ts, self.now_ist, max_age_sec=10.0)
        self.assertEqual(res_iso.status, "FRESH")
        self.assertTrue(res_iso.is_tradable)
        self.assertAlmostEqual(res_iso.age_sec or 0.0, 4.0, places=2)

        epoch_sec = (self.now_ist - datetime.timedelta(seconds=9)).timestamp()
        res_sec = evaluate_freshness(epoch_sec, self.now_ist, max_age_sec=10.0)
        self.assertEqual(res_sec.status, "FRESH")
        self.assertTrue(res_sec.is_tradable)
        self.assertAlmostEqual(res_sec.age_sec or 0.0, 9.0, places=2)

        epoch_ms = int((self.now_ist - datetime.timedelta(seconds=2)).timestamp() * 1000)
        res_ms = evaluate_freshness(epoch_ms, self.now_ist, max_age_sec=10.0)
        self.assertEqual(res_ms.status, "FRESH")
        self.assertTrue(res_ms.is_tradable)
        self.assertAlmostEqual(res_ms.age_sec or 0.0, 2.0, places=2)

    def test_stale_quote_not_tradable(self) -> None:
        stale_ts = (self.now_ist - datetime.timedelta(seconds=25)).isoformat()
        res = evaluate_freshness(stale_ts, self.now_ist, max_age_sec=10.0)
        self.assertEqual(res.status, "STALE")
        self.assertFalse(res.is_tradable)
        self.assertAlmostEqual(res.age_sec or 0.0, 25.0, places=2)

    def test_missing_or_invalid_timestamp_not_tradable(self) -> None:
        for bad in (None, "", "not-a-timestamp", -10, True):
            res = evaluate_freshness(bad, self.now_ist, max_age_sec=10.0)
            self.assertEqual(res.status, "MISSING")
            self.assertFalse(res.is_tradable)
            self.assertIsNone(res.age_sec)


class TestGreeksAndIV(unittest.TestCase):
    def test_bs_iv_round_trip_and_greeks(self) -> None:
        spot = 24500.0
        strike = 24600.0
        dte = 6.0
        true_iv = 0.165

        for side in ("CE", "PE"):
            theo_price = bs_price(spot, strike, dte, true_iv, side, rate=RISK_FREE_RATE)
            self.assertIsNotNone(theo_price)
            solved_iv = solve_implied_volatility(
                theo_price or 0.0, spot, strike, dte, side, rate=RISK_FREE_RATE
            )
            self.assertIsNotNone(solved_iv)
            self.assertAlmostEqual(solved_iv or 0.0, true_iv, places=5)

            greeks = compute_option_greeks(
                theo_price, spot, strike, dte, side, rate=RISK_FREE_RATE
            )
            self.assertIsNotNone(greeks.iv)
            self.assertAlmostEqual(greeks.iv or 0.0, true_iv, places=4)
            self.assertIsNotNone(greeks.theta_per_day)
            self.assertIsNotNone(greeks.theta_per_hour)
            self.assertLess(greeks.theta_per_day or 0.0, 0.0)
            self.assertLess(greeks.theta_per_hour or 0.0, 0.0)
            self.assertAlmostEqual(
                (greeks.theta_per_day or 0.0) / 6.25,
                greeks.theta_per_hour or 0.0,
                places=4,
            )
            self.assertGreater(greeks.gamma or 0.0, 0.0)
            self.assertGreater(greeks.vega or 0.0, 0.0)
            if side == "CE":
                self.assertGreater(greeks.delta or 0.0, 0.0)
                self.assertLess(greeks.delta or 0.0, 1.0)
            else:
                self.assertLess(greeks.delta or 0.0, 0.0)
                self.assertGreater(greeks.delta or 0.0, -1.0)

    def test_invalid_inputs_and_dte_zero_safe_none(self) -> None:
        self.assertIsNone(solve_implied_volatility(100.0, 24500.0, 24500.0, 0.0, "CE"))
        self.assertIsNone(solve_implied_volatility(100.0, 24500.0, 24500.0, -2.0, "PE"))
        greeks = compute_option_greeks(100.0, 24500.0, 24500.0, 0.0, "CE")
        self.assertIsNone(greeks.iv)
        self.assertIsNone(greeks.delta)
        self.assertIsNone(greeks.theta_per_hour)

    def test_compute_ivp(self) -> None:
        hist = [0.10, 0.12, 0.14, 0.16, 0.18, 0.20, 0.22, 0.24, 0.26, 0.28]
        self.assertEqual(compute_ivp(0.18, hist), 50.0)
        self.assertEqual(compute_ivp(0.30, hist), 100.0)
        self.assertEqual(compute_ivp(0.08, hist), 0.0)
        self.assertIsNone(compute_ivp(0.18, [0.12, 0.14, 0.16]))
        self.assertIsNone(compute_ivp(None, hist))


class TestLevelsHTF(unittest.TestCase):
    def test_pdh_pdl_with_and_without_today_bar(self) -> None:
        now_ist = datetime.datetime(2026, 12, 18, 10, 0, tzinfo=IST)
        daily_bars = [
            {"timestamp": "2026-12-16T09:15:00+05:30", "high": 24400, "low": 24100, "close": 24300},
            {"timestamp": "2026-12-17T09:15:00+05:30", "high": 24550, "low": 24250, "close": 24480},
            {"timestamp": "2026-12-18T09:15:00+05:30", "high": 24610, "low": 24450, "close": 24590},
        ]
        res = compute_pdh_pdl(daily_bars, now_ist=now_ist)
        self.assertEqual(res["pdh"], 24550.0)
        self.assertEqual(res["pdl"], 24250.0)
        self.assertEqual(res["prev_close"], 24480.0)

        res_hist_only = compute_pdh_pdl(daily_bars[:2], now_ist=now_ist)
        self.assertEqual(res_hist_only["pdh"], 24550.0)

    def test_opening_range_15m(self) -> None:
        base = datetime.datetime(2026, 12, 18, 9, 15, tzinfo=IST)
        bars = [
            {"timestamp": (base + datetime.timedelta(minutes=0)).isoformat(), "high": 24510, "low": 24460, "close": 24495},
            {"timestamp": (base + datetime.timedelta(minutes=5)).isoformat(), "high": 24535, "low": 24470, "close": 24520},
            {"timestamp": (base + datetime.timedelta(minutes=10)).isoformat(), "high": 24525, "low": 24455, "close": 24505},
            {"timestamp": (base + datetime.timedelta(minutes=15)).isoformat(), "high": 24650, "low": 24400, "close": 24620},
        ]
        or_res = compute_opening_range(bars, minutes=15)
        self.assertEqual(or_res["orh"], 24535.0)
        self.assertEqual(or_res["orl"], 24455.0)

    def test_htf_alignment_ce_and_pe(self) -> None:
        base = datetime.datetime(2026, 12, 18, 9, 15, tzinfo=IST)
        uptrend_bars = []
        for idx in range(25):
            c = 24000.0 + idx * 12.0
            uptrend_bars.append(
                {
                    "timestamp": (base + datetime.timedelta(minutes=15 * idx)).isoformat(),
                    "open": c - 6.0,
                    "high": c + 8.0,
                    "low": c - 10.0,
                    "close": c,
                    "volume": 1000.0 + idx * 50.0,
                }
            )
        ce_res = compute_htf_alignment(uptrend_bars, spot=24320.0, side="CE")
        self.assertTrue(ce_res["aligned"])
        self.assertGreater(ce_res["ema9"], ce_res["ema21"])
        self.assertGreater(ce_res["rsi14"], 50.0)
        self.assertGreater(ce_res["atr14"], 0.0)

        pe_res_on_uptrend = compute_htf_alignment(uptrend_bars, spot=24320.0, side="PE")
        self.assertFalse(pe_res_on_uptrend["aligned"])

    def test_swing_invalidation(self) -> None:
        # Clear pivot low at index 5 (101.0) and pivot high at index 8 (115.0)
        lows = [108, 106, 104, 105, 103, 101, 104, 107, 109, 106, 105]
        highs = [110, 109, 107, 108, 106, 105, 109, 112, 115, 111, 110]
        bars = [
            {"open": l + 1, "high": h, "low": l, "close": h - 1}
            for l, h in zip(lows, highs)
        ]
        self.assertEqual(compute_swing_invalidation(bars, side="CE"), 101.0)
        self.assertEqual(compute_swing_invalidation(bars, side="PE"), 115.0)


class TestV3ConfigAndSchemas(unittest.TestCase):
    def test_config_and_schemas_compatible(self) -> None:
        self.assertGreater(MAX_QUOTE_AGE_SEC, 0)
        self.assertGreater(MAX_BAR_AGE_SEC, 0)
        self.assertAlmostEqual(RISK_FREE_RATE, 0.065)
        self.assertEqual(EST_ROUNDTRIP_CHARGES_RS, 60.0)

        fresh = FreshnessInfo(status="FRESH", age_sec=1.2, is_tradable=True)
        greeks = OptionGreeksInfo(delta=0.52, theta_per_hour=-1.2, iv=0.16, ivp=42.0)
        htf = HtfLevelsInfo(pdh=24550.0, pdl=24250.0, aligned=True)
        targets = DualHorizonTargets(
            intraday=HorizonTarget(horizon="INTRADAY", target_1r=140.0, target_2r=170.0),
            short_term=HorizonTarget(horizon="SHORT_TERM", target_1r=165.0, target_2r=220.0),
        )
        lifecycle = VirtualLifecycle(state="WATCH_ZONE", summary="In watch zone")

        self.assertTrue(fresh.is_tradable)
        self.assertEqual(greeks.ivp, 42.0)
        self.assertTrue(htf.aligned)
        self.assertEqual(targets.intraday.horizon, "INTRADAY")
        self.assertEqual(targets.short_term.horizon, "SHORT_TERM")
        self.assertEqual(lifecycle.state, "WATCH_ZONE")


class TestTwoTierBuyerRegime(unittest.TestCase):
    def test_index_buyer_regime_favorable_and_avoid(self) -> None:
        # Optimal VIX (15.2), strong breadth (|avg| >= 0.35, 9 adv / 1 dec), 10:00 IST, DTE=4
        fav_time = datetime.datetime(2026, 12, 18, 10, 0, tzinfo=IST)
        fav = score_index_buyer_regime(
            vix=15.2,
            constituent_changes=[0.8, 0.6, 0.5, 0.4, 0.7, 0.9, 0.3, 0.5, 0.4, -0.2],
            max_index_dte=4,
            now_ist=fav_time,
        )
        self.assertEqual(fav.verdict, "FAVORABLE")
        self.assertGreaterEqual(fav.score, 70)
        self.assertEqual(fav.vix_score, 25)
        self.assertEqual(fav.dte_score, 25)

        # DTE == 0 hard avoid even with otherwise decent inputs
        avoid = score_index_buyer_regime(
            vix=15.2,
            constituent_changes=[0.1, -0.1, 0.05, -0.05],
            max_index_dte=0,
            now_ist=datetime.datetime(2026, 12, 18, 11, 0, tzinfo=IST),
        )
        self.assertEqual(avoid.verdict, "AVOID")
        self.assertEqual(avoid.dte_score, 0)

    def test_stock_buyer_score_independent_of_index(self) -> None:
        strong = score_stock_buyer_setup(
            rvol=1.8, ivp=25.0, spread_pct=0.5, dte=7, htf_aligned=True
        )
        self.assertEqual(strong.verdict, "FAVORABLE")
        self.assertEqual(strong.score, 100)

        weak = score_stock_buyer_setup(
            rvol=0.7, ivp=85.0, spread_pct=3.2, dte=1, htf_aligned=False
        )
        self.assertEqual(weak.verdict, "AVOID")
        self.assertEqual(weak.score, 0)


class TestDualHorizonTargetsAndFriction(unittest.TestCase):
    def test_dual_horizon_short_term_dte_gating_and_sr_cap(self) -> None:
        # DTE >= 5 and IVP < 45 -> Short-term enabled
        enabled = build_dual_horizon_targets(
            entry=100.0,
            sl=85.0,
            delta=0.5,
            theta_per_day=-4.0,
            dte=7,
            ivp=30.0,
            atr14=60.0,
            nearest_sr=140.0,
        )
        self.assertIsNotNone(enabled.intraday)
        self.assertEqual(enabled.intraday.target_1r, 115.0)
        self.assertEqual(enabled.intraday.target_2r, 130.0)
        # +3R would be 145.0, capped by nearest_sr=140.0
        self.assertEqual(enabled.intraday.target_3r, 140.0)
        self.assertIn("S/R cap", enabled.intraday.note)

        self.assertIsNotNone(enabled.short_term)
        self.assertTrue(enabled.short_term.enabled)
        # 1d: 60 * 0.5 - 4 = 26 -> 126.0; 3d: 120 * 0.5 - 8 = 52 -> 152.0
        self.assertEqual(enabled.short_term.target_1r, 126.0)
        self.assertEqual(enabled.short_term.target_2r, 152.0)

        # DTE < 5 -> Short-term disabled
        disabled_dte = build_dual_horizon_targets(
            entry=100.0, sl=85.0, delta=0.5, theta_per_day=-4.0, dte=3, ivp=30.0, atr14=60.0
        )
        self.assertIsNotNone(disabled_dte.short_term)
        self.assertFalse(disabled_dte.short_term.enabled)

        # IVP >= 45 -> Short-term disabled
        disabled_ivp = build_dual_horizon_targets(
            entry=100.0, sl=85.0, delta=0.5, theta_per_day=-4.0, dte=7, ivp=55.0, atr14=60.0
        )
        self.assertIsNotNone(disabled_ivp.short_term)
        self.assertFalse(disabled_ivp.short_term.enabled)

    def test_post_friction_max_loss_rs(self) -> None:
        loss = compute_post_friction_max_loss_rs(entry=100.0, sl=85.0, qty=50)
        self.assertEqual(loss, (100.0 - 85.0) * 50 + EST_ROUNDTRIP_CHARGES_RS)


class TestScreenerQuoteV3Enrichment(unittest.TestCase):
    def test_evaluate_contract_quote_parses_oi_freshness_and_greeks(self) -> None:
        now_ist = datetime.datetime(2026, 12, 18, 10, 15, 0, tzinfo=IST)
        quote_ts = (now_ist - datetime.timedelta(seconds=3)).isoformat()
        theo = bs_price(24500.0, 24500.0, 6.0, 0.16, "CE", rate=RISK_FREE_RATE)
        q = evaluate_contract_quote(
            symbol="NIFTY26DEC24500CE",
            side="CE",
            strike=24500.0,
            spot=24500.0,
            lot_size=25,
            raw_quote={
                "ltp": theo,
                "bid": (theo or 100.0) - 0.5,
                "ask": (theo or 100.0) + 0.5,
                "volume": 50000,
                "oi": 1250000,
                "timestamp": quote_ts,
            },
            is_stock=False,
            dte=6,
            now_ist=now_ist,
        )
        self.assertEqual(q.oi, 1250000.0)
        self.assertIsNotNone(q.freshness)
        self.assertEqual(q.freshness.status, "FRESH")
        self.assertTrue(q.freshness.is_tradable)
        self.assertIsNotNone(q.greeks)
        self.assertIsNotNone(q.greeks.delta)
        self.assertGreater(q.greeks.delta or 0.0, 0.4)


class TestSetupRouterV3Enrichment(unittest.TestCase):
    def test_stale_quote_blocks_lifecycle_with_stale_blocked(self) -> None:
        now_ist = datetime.datetime(2026, 12, 18, 10, 30, 0, tzinfo=IST)
        stale_ts = (now_ist - datetime.timedelta(seconds=45)).isoformat()
        inspect_res = SetupInspectResponse(
            query="NIFTY 24500 CE",
            underlying="NIFTY",
            underlying_exchange="NSE_INDEX",
            option_exchange="NFO",
            expiry="2026-12-24",
            dte=6,
            lot_size=25,
            strike=24500.0,
            side="CE",
            ce_symbol="NIFTY26DEC24500CE",
            pe_symbol="NIFTY26DEC24500PE",
            selected_symbol="NIFTY26DEC24500CE",
            scorecard=StrategyScorecard(
                symbol="NIFTY26DEC24500CE",
                side="CE",
                ltp=150.0,
                spot_ltp=24500.0,
            ),
            lifecycle=VirtualLifecycle(state="READY", summary="Ready"),
            dual_plan=DualEntryPlan(),
            evaluation=SetupEvaluateResponse(
                direction_lock="CE",
                blocked_side="PE",
                lock_reason="Aligned",
                gate_passed=True,
            ),
        )
        enriched = enrich_inspect_with_v3(
            res=inspect_res,
            spot_bars_3m=[],
            bars_15m=None,
            daily_bars=None,
            opt_quote={"ltp": 150.0, "timestamp": stale_ts},
            now_ist=now_ist,
        )
        self.assertIsNotNone(enriched.freshness)
        self.assertEqual(enriched.freshness.status, "STALE")
        self.assertEqual(enriched.lifecycle.state, "STALE_BLOCKED")
        self.assertFalse(enriched.evaluation.gate_passed)


class TestScreenerBatchPacingAndRetry(unittest.TestCase):
    def test_multiquotes_retry_on_empty_and_transient_429_timeout(self) -> None:
        from unittest.mock import patch
        from web_app.backend.routers import screener as screener_router

        req_syms = [{"symbol": "NIFTY26DEC24500CE", "exchange": "NFO"}]

        class _EmptyThenSuccessBroker:
            def __init__(self) -> None:
                self.calls = 0

            def get_multiquotes(self, symbols, exchange="NSE"):
                self.calls += 1
                if self.calls == 1:
                    return []
                return {"NIFTY26DEC24500CE": {"ltp": 120.0}}

        b1 = _EmptyThenSuccessBroker()
        with patch("web_app.backend.routers.screener.time.sleep") as mock_sleep:
            res1 = screener_router._fetch_multiquotes_with_retry(b1, req_syms, "NFO", "NIFTY")
        self.assertEqual(b1.calls, 2)
        self.assertEqual(res1, {"NIFTY26DEC24500CE": {"ltp": 120.0}})
        mock_sleep.assert_called_once_with(2.0)

        class _TimeoutThenSuccessBroker:
            def __init__(self) -> None:
                self.calls = 0

            def get_multiquotes(self, symbols, exchange="NSE"):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("HTTP 429 too many requests")
                return {"NIFTY26DEC24500CE": {"ltp": 125.0}}

        b2 = _TimeoutThenSuccessBroker()
        with patch("web_app.backend.routers.screener.time.sleep") as mock_sleep:
            res2 = screener_router._fetch_multiquotes_with_retry(b2, req_syms, "NFO", "NIFTY")
        self.assertEqual(b2.calls, 2)
        self.assertEqual(res2, {"NIFTY26DEC24500CE": {"ltp": 125.0}})
        mock_sleep.assert_called_once_with(2.0)

        class _AlwaysTimeoutBroker:
            def __init__(self) -> None:
                self.calls = 0

            def get_multiquotes(self, symbols, exchange="NSE"):
                self.calls += 1
                raise TimeoutError("request timed out")

        b3 = _AlwaysTimeoutBroker()
        with patch("web_app.backend.routers.screener.time.sleep") as mock_sleep:
            res3 = screener_router._fetch_multiquotes_with_retry(b3, req_syms, "NFO", "NIFTY")
        self.assertEqual(b3.calls, 2)
        self.assertEqual(res3, {})
        mock_sleep.assert_called_once_with(2.0)


if __name__ == "__main__":
    unittest.main()
