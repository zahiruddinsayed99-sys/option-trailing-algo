"""Regression tests for Round 7 post-market BA fixes."""

from __future__ import annotations

import datetime
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

import broker_adapter
import config
from engines.common.lifecycle import TelemetryWriter
from engines.liquidity_vwap.engine import LiquidityVWAPEngine, SharedBrokerBridge
from engines.liquidity_vwap.live_runner import FeedHealthWatchdog, _process_live_tick_step
from unittest.mock import patch
from engines.liquidity_vwap.models import ActiveSweep, Candle, EngineConfig, EngineState, LiquidityLevel, LiquidityType, Position
from engines.options_momentum import screener as opt_screener
from engines.options_momentum.engine import (
    OptionsRiskHeadroomGuard,
    evaluate_and_emit_candidate_telemetry,
    evaluate_confluence_conditions,
    evaluate_option_spread_and_depth,
    execute_validated_entry,
)
from engines.options_momentum.screener import resolve_market_structure_direction, screen_strikes
from scripts.eod_collect import QUALIFIED_OR_REJECTED_EVENTS


class _MockRootBroker:
    def __init__(self, *, mode="OPENALGO", ws_connected=True):
        self.mode = mode
        self.ws_connected = ws_connected
        self.client = None
        self.ws_quotes = {}
        self.rest_quotes = {}
        self.positions = []
        self.orders_placed = []

    def is_ws_healthy(self):
        return bool(self.ws_connected)

    def ensure_subscribed(self, symbol, exchange):
        return True

    def is_rate_limited(self):
        return False

    def _try_ws_quote(self, symbol, exchange):
        return dict(self.ws_quotes[(symbol, exchange)]) if (symbol, exchange) in self.ws_quotes else None

    def get_quote(self, symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=False):
        if allow_rest and (symbol, exchange) in self.rest_quotes:
            return dict(self.rest_quotes[(symbol, exchange)])
        if (symbol, exchange) in self.ws_quotes:
            return dict(self.ws_quotes[(symbol, exchange)])
        return None

    def fetch_on_demand_depth(self, symbol, exchange):
        return dict(self.rest_quotes[(symbol, exchange)]) if (symbol, exchange) in self.rest_quotes else None

    def place_market_order(self, sym, exchange, action, qty, strategy="", ltp=None):
        self.orders_placed.append((sym, action, qty, ltp))
        return {"status": "success", "orderid": f"ORD-{len(self.orders_placed)}", "fill_price": ltp or 200.0}

    def get_positions(self):
        return list(self.positions)

    def get_orderbook(self):
        return []


class TestRound7BAFixes(unittest.TestCase):
    def setUp(self):
        self._tmp_log = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        self._tmp_log.close()
        self._tmp_state = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self._tmp_state.close()

    def tearDown(self):
        for p in (self._tmp_log.name, self._tmp_state.name):
            if os.path.isfile(p):
                os.remove(p)

    def _read_jsonl(self):
        with open(self._tmp_log.name, "r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_fix1_liq_vwap_bar_close_quote_eval_prevents_future_timestamp_false_warn(self):
        rb = _MockRootBroker(mode="OPENALGO", ws_connected=True)
        cfg = EngineConfig(
            paper_mode=True,
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
            require_quote_timestamp_for_entry=True,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="SENSEX", expiry_str="10DEC26")
        eng.state = EngineState.IN_POSITION
        eng.position = Position(
            trade_id="T01",
            index_name="SENSEX",
            option_symbol="SENSEX10DEC2684300PE",
            option_type="PE",
            qty=20,
            option_entry=260.0,
            option_sl=211.24,
            option_target=406.28,
            index_stop_level=84800.0,
            entry_time=datetime.datetime(2026, 12, 8, 13, 35, 0),
            liq_type=LiquidityType.FRESH_SWING_HIGH,
            risk_per_unit=48.76,
            orderid="PAPER_1",
        )

        # Quote tick arrives at 13:36:58 (58s after 13:36:00 bar open, 2s before 13:37:00 close)
        rb.ws_quotes[("SENSEX10DEC2684300PE", "BFO")] = {
            "ltp": 255.0,
            "timestamp": "2026-12-08 13:36:58",
            "valid_depth": False,
        }
        bar = Candle(datetime.datetime(2026, 12, 8, 13, 36, 0), 84710.0, 84720.0, 84700.0, 84705.0, 0.0)
        eng.on_1m_bar(bar)

        events = self._read_jsonl()
        self.assertFalse(any(e["event"] == "QUOTE_WARN" for e in events))
        self.assertIsNotNone(eng.position)

        # Genuine future timestamp (+20s ahead of bar close / eval_dt) still fails closed
        rb.ws_quotes[("SENSEX10DEC2684300PE", "BFO")] = {
            "ltp": 255.0,
            "timestamp": "2026-12-08 13:38:20",
            "valid_depth": False,
        }
        bar2 = Candle(datetime.datetime(2026, 12, 8, 13, 37, 0), 84705.0, 84715.0, 84700.0, 84710.0, 0.0)
        eng.on_1m_bar(bar2, eval_dt=datetime.datetime(2026, 12, 8, 13, 38, 0))
        events = self._read_jsonl()
        self.assertTrue(any(e["event"] == "QUOTE_WARN" and "future_timestamp" in e.get("error", "") for e in events))

        # Live runner tick step passes eval_dt=now at bar rollover and triggers SL cleanly without QUOTE_WARN
        rb.ws_quotes[("SENSEX", "BSE_INDEX")] = {"ltp": 84750.0, "timestamp": "2026-12-08 13:39:00", "valid_depth": True}
        rb.ws_quotes[("SENSEX10DEC2684300PE", "BFO")] = {
            "ltp": 210.0,
            "timestamp": "2026-12-08 13:38:59",
            "valid_depth": False,
        }
        wd = FeedHealthWatchdog()
        prev_bar = Candle(datetime.datetime(2026, 12, 8, 13, 38, 0), 84710.0, 84755.0, 84705.0, 84750.0, 0.0)
        _process_live_tick_step(
            engine=eng,
            bridge=bridge,
            watchdog=wd,
            cfg=cfg,
            idx="SENSEX",
            spot_symbol="SENSEX",
            spot_exchange="BSE_INDEX",
            now=datetime.datetime(2026, 12, 8, 13, 39, 0),
            current_bar=prev_bar,
        )
        self.assertIsNone(eng.position)
        self.assertTrue(any(e["event"] == "POSITION_CLOSED" and e.get("reason") == "FULL_STOP_LOSS" for e in self._read_jsonl()))

    def test_fix2_depth_parsing_and_no_depth_fallback_preserve_wide_spread_guard(self):
        # L2 bids/asks lists parsed accurately
        parsed_l2 = broker_adapter.BrokerAdapter._parse_depth_payload({
            "ltp": 220.0,
            "bids": [{"price": 219.8, "quantity": 40}],
            "asks": [{"price": 220.2, "quantity": 40}],
        })
        self.assertTrue(parsed_l2["valid_depth"])
        self.assertEqual(parsed_l2["spread"], 0.4)

        # Nested depth buy/sell parsed accurately
        parsed_nested = broker_adapter.BrokerAdapter._parse_depth_payload({
            "ltp": 220.0,
            "depth": {"buy": [{"price": 219.5}], "sell": [{"price": 220.5}]},
        })
        self.assertTrue(parsed_nested["valid_depth"])
        self.assertEqual(parsed_nested["spread"], 1.0)

        # Missing L2 depth with valid LTP passes when fallback enabled, rejected when disabled
        rb = _MockRootBroker()
        ltp_only_q = {"ltp": 220.0, "bid": 219.5, "ask": 220.5, "spread": 999.0, "valid_depth": False}
        ok_fb, _, status_fb, reason_fb = evaluate_option_spread_and_depth(
            rb, "SENSEX10DEC2684100PE", "BFO", ltp_only_q, allow_no_depth_fallback=True, fetch_depth_on_miss=False
        )
        self.assertTrue(ok_fb)
        self.assertEqual(status_fb, "NO_DEPTH_LTP_ONLY")
        self.assertIsNone(reason_fb)

        ok_strict, _, status_strict, reason_strict = evaluate_option_spread_and_depth(
            rb, "SENSEX10DEC2684100PE", "BFO", ltp_only_q, allow_no_depth_fallback=False, fetch_depth_on_miss=False
        )
        self.assertFalse(ok_strict)
        self.assertEqual(reason_strict, "NO_DEPTH")

        # Wide L2 spread is still strictly rejected even when NO_DEPTH fallback is enabled
        wide_q = {"ltp": 200.0, "bid": 198.0, "ask": 201.0, "spread": 3.0, "valid_depth": True}
        ok_wide, _, _, reason_wide = evaluate_option_spread_and_depth(
            rb, "SENSEX10DEC2684100PE", "BFO", wide_q, allow_no_depth_fallback=True, fetch_depth_on_miss=False
        )
        self.assertFalse(ok_wide)
        self.assertEqual(reason_wide, "SPREAD_TOO_WIDE")

        # fetch_on_demand_depth falls back to quotes() when depth() has zero bid/ask
        ba = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
        ba.mode = "OPENALGO"
        ba._quote_lock = __import__("threading").Lock()
        ba._quote_cache = {}
        ba._last_rest_quote_ts = 0.0
        ba.is_rate_limited = lambda: False
        ba._is_429_error = lambda msg: False
        ba.client = SimpleNamespace(
            depth=lambda symbol, exchange: {"status": "success", "data": {"ltp": 220.0, "bids": [], "asks": []}},
            quotes=lambda symbol, exchange: {"status": "success", "data": {"ltp": 220.0, "bid": 219.8, "ask": 220.1}},
        )
        fetched = ba.fetch_on_demand_depth("SENSEX10DEC2684100PE", "BFO")
        self.assertIsNotNone(fetched)
        self.assertTrue(fetched["valid_depth"])
        self.assertEqual(fetched["spread"], 0.3)

    def test_fix3_market_structure_bias_replaces_fragile_sideways_tie_breaker(self):
        # Dec 8 morning exact case: breadth -0.066% SIDEWAYS, spot 84562.07 > PDH 84505.04 -> CE (not PE!)
        d_ce, r_ce = resolve_market_structure_direction(
            equity_regime="SIDEWAYS",
            avg_move_pct=-0.066,
            spot=84562.07,
            pdh=84505.04,
            pdl=83694.59,
        )
        self.assertEqual(d_ce, "CE")
        self.assertIn("spot_gt_pdh", r_ce)

        # Opposite structure case: spot below PDL even with +0.05% breadth -> PE
        d_pe, r_pe = resolve_market_structure_direction(
            equity_regime="SIDEWAYS",
            avg_move_pct=0.05,
            spot=83600.0,
            pdh=84505.04,
            pdl=83694.59,
        )
        self.assertEqual(d_pe, "PE")
        self.assertIn("spot_lt_pdl", r_pe)

        # Midday reassessment enabled by default
        self.assertTrue(getattr(config, "OPTIONS_ENABLE_MIDDAY_REASSESSMENT", True))

    def test_fix4_options_candidate_telemetry_emission_and_eod_classification(self):
        tel = TelemetryWriter(self._tmp_log.name, engine="options_momentum", mode="PAPER")
        conf = evaluate_confluence_conditions(
            c_open=190.85,
            c_close=185.90,
            session_vwap=185.54,
            ema9=177.41,
            ema21=170.68,
            closes_count=40,
            c_volume=900.0,
            vol_sma20=1000.0,
            now_t=datetime.time(13, 15),
        )
        reasons = evaluate_and_emit_candidate_telemetry(
            tel,
            symbol="SENSEX10DEC2684100PE",
            direction="PE",
            c_open=190.85,
            c_close=185.90,
            session_vwap=185.54,
            ema9=177.41,
            ema21=170.68,
            c_volume=900.0,
            vol_sma20=1000.0,
            conf=conf,
            cond_spread=True,
            spread_status="NO_DEPTH_LTP_ONLY",
            spread_reason=None,
            daily_pnl=0.0,
        )
        self.assertIn("BEARISH_OR_DOJI_CANDLE", reasons)
        self.assertIn("VOL_BELOW_THRESHOLD", reasons)

        # Pre-trade capital band gate also emits CANDIDATE_REJECTED
        rb = _MockRootBroker(mode="SIMULATION")
        guard = OptionsRiskHeadroomGuard(1200.0)
        resp, _ = execute_validated_entry(
            rb,
            "SENSEX10DEC2684100PE",
            "BFO",
            20,
            cached_quote={"ltp": 350.0, "valid_depth": True, "spread": 0.2},  # ₹7,000 > ₹5,500
            min_cap=4000.0,
            max_cap=5500.0,
            risk_guard=guard,
            telemetry=tel,
            direction="PE",
        )
        self.assertIsNone(resp)

        recs = self._read_jsonl()
        events = [r["event"] for r in recs]
        self.assertEqual(events, ["CANDIDATE_EVALUATED", "CANDIDATE_REJECTED", "CANDIDATE_REJECTED"])
        self.assertEqual(recs[1]["spread_status"], "NO_DEPTH_LTP_ONLY")
        self.assertEqual(recs[2]["reject_reason"], "CAPITAL_BAND_OUT_OF_RANGE")

        self.assertIn("CANDIDATE_REJECTED", QUALIFIED_OR_REJECTED_EVENTS)

    def test_fix5_screener_no_depth_fallback_alignment(self):
        mock_candidates = [
            ("SENSEX10DEC2684600CE", 84600.0, "10DEC26", 20),
            ("SENSEX10DEC2684700CE", 84700.0, "10DEC26", 20),
            ("SENSEX10DEC2684800CE", 84800.0, "10DEC26", 20),
            ("SENSEX10DEC2684900CE", 84900.0, "10DEC26", 20),
            ("SENSEX10DEC2685000CE", 85000.0, "10DEC26", 20),
        ]

        class _ScreenerBroker:
            def get_multiquotes(self, symbols, exchange="BFO"):
                return {
                    # Wide spread despite valid depth -> MUST stay rejected even with fallback
                    "SENSEX10DEC2684600CE": {"ltp": 250.0, "bid": 240.0, "ask": 260.0},
                    # No depth (bid=0, ask=0) inside capital band [4000, 5500] -> qualifies on LTP fallback
                    "SENSEX10DEC2684700CE": {"ltp": 240.0, "bid": 0.0, "ask": 0.0},
                    "SENSEX10DEC2684800CE": {"ltp": 210.0, "bid": 0.0, "ask": 0.0},
                    # No depth below capital band -> kept in all_valid OTM ladder
                    "SENSEX10DEC2684900CE": {"ltp": 180.0, "bid": 0.0, "ask": 0.0},
                    "SENSEX10DEC2685000CE": {"ltp": 150.0, "bid": 0.0, "ask": 0.0},
                }

        with (
            patch.object(config, "MODE", "OPENALGO"),
            patch.object(config, "MIN_CAPITAL_PER_LOT", 4000.0),
            patch.object(config, "MAX_CAPITAL_PER_LOT", 5500.0),
            patch.object(opt_screener, "_get_expiry_strikes", return_value=("BFO", "10DEC26", 20, mock_candidates)),
            patch.object(opt_screener, "_save_active_options_config"),
        ):
            with patch.object(config, "OPTIONS_ALLOW_NO_DEPTH_FALLBACK", True):
                res_fb = screen_strikes(index_name="SENSEX", opt_type="CE", spot=84500.0, auto=True, broker=_ScreenerBroker())
                self.assertEqual(
                    res_fb["candidate_strikes"],
                    [
                        "SENSEX10DEC2684700CE",
                        "SENSEX10DEC2684800CE",
                        "SENSEX10DEC2684900CE",
                        "SENSEX10DEC2685000CE",
                    ],
                )
                self.assertNotIn("SENSEX10DEC2684600CE", res_fb["candidate_strikes"])

            with patch.object(config, "OPTIONS_ALLOW_NO_DEPTH_FALLBACK", False):
                res_strict = screen_strikes(index_name="SENSEX", opt_type="CE", spot=84500.0, auto=True, broker=_ScreenerBroker())
                self.assertEqual(res_strict["candidate_strikes"], [])

    def test_fix6_liq_vwap_pre_trade_1r_headroom_guard(self):
        cfg = EngineConfig(
            paper_mode=True,
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            daily_max_loss=-1200.0,
            estimated_charges_per_trade=55.0,
        )
        bridge = SharedBrokerBridge(cfg, offline_sim=True)
        bridge.select_option_strike_in_capital_band = lambda **kwargs: ("SENSEX10DEC2684500CE", 240.0)
        bridge.fetch_option_vwap = lambda **kwargs: (242.0, 235.0)

        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="SENSEX", expiry_str="10DEC26")
        eng.state = EngineState.SWEEP_DETECTED
        # Prior realized loss = -700 => remaining_headroom = 1200 - 700 = 500
        # idx_risk = 84500 - (84460 - 10) = 50 -> opt_risk = 25 -> planned_1r_loss = (25 * 20) + 55 = 555 > 500
        eng.daily_realized_pnl = -700.0
        lvl = LiquidityLevel("PDL_1", LiquidityType.PDL, 84490.0, datetime.datetime(2026, 12, 8, 9, 15, 0), is_high=False)
        sweep = ActiveSweep(level=lvl, sweep_candle_time=datetime.datetime(2026, 12, 8, 10, 0, 0), sweep_extreme=84460.0)
        reclaim_bar = Candle(datetime.datetime(2026, 12, 8, 10, 1, 0), 84475.0, 84505.0, 84470.0, 84500.0, 0.0)

        eng._enter_trade(reclaim_bar, option_type="CE", sweep=sweep, sim_option_ltp=240.0)
        self.assertIsNone(eng.position)

        events = self._read_jsonl()
        abort_ev = [e for e in events if e.get("event") == "ABORT_INSUFFICIENT_HEADROOM"]
        self.assertEqual(len(abort_ev), 1)
        self.assertEqual(abort_ev[0]["reject_reason"], "ABORT_INSUFFICIENT_HEADROOM")
        self.assertEqual(abort_ev[0]["remaining_headroom"], 500.0)
        self.assertEqual(abort_ev[0]["planned_1r_loss"], 555.0)

        # Positive P&L caps headroom at daily_max_loss (1200.0 >= 555.0) and allows valid entry
        eng.daily_realized_pnl = 200.0
        lvl2 = LiquidityLevel("FSL_1", LiquidityType.FRESH_SWING_LOW, 84490.0, datetime.datetime(2026, 12, 8, 13, 0, 0), is_high=False)
        sweep2 = ActiveSweep(level=lvl2, sweep_candle_time=datetime.datetime(2026, 12, 8, 13, 35, 0), sweep_extreme=84460.0)
        eng._enter_trade(reclaim_bar, option_type="CE", sweep=sweep2, sim_option_ltp=240.0)
        self.assertIsNotNone(eng.position)
        self.assertEqual(eng.position.option_symbol, "SENSEX10DEC2684500CE")


if __name__ == "__main__":
    unittest.main()
