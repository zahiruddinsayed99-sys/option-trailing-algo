from datetime import date, datetime, timedelta
import json
import os
import tempfile
import unittest

from engines.liquidity_vwap.engine import LiquidityVWAPEngine, SharedBrokerBridge
from engines.liquidity_vwap.live_runner import _recover_daily_stats_from_telemetry
from engines.liquidity_vwap.models import Candle, EngineConfig, EngineState


def _make_engine(tmp_log, sim_option_vwap=68.0):
    cfg = EngineConfig(
        paper_mode=True,
        telemetry_mode_tag="TEST",
        telemetry_log_path=tmp_log,
    )
    broker = SharedBrokerBridge(cfg, offline_sim=True)
    broker.sim_option_vwap = sim_option_vwap
    eng = LiquidityVWAPEngine(cfg=cfg, broker=broker, index_name="NIFTY", expiry_str="08DEC26")
    eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
    # Warm up 1 bar in opening cooldown with volume=0 (spot index)
    eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
    return eng, broker


class TestCommit8LiqVwapV2(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        self._tmp.close()

    def tearDown(self):
        if os.path.isfile(self._tmp.name):
            os.remove(self._tmp.name)

    def test_no_synthetic_spot_vwap_and_pure_spot_reclaim_with_option_vwap_gate(self):
        eng, broker = _make_engine(self._tmp.name, sim_option_vwap=80.0)
        # Spot index has volume=0 -> tracker.vwap must stay None (no synthetic equal-weight VWAP)
        self.assertIsNone(eng.tracker.vwap)

        # Sweep PDL 25480 -> 25470 (10 pts = 0.039% < 0.05%) and reclaim on bar 2
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25480, 25472, 25476, 0.0))  # Green
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25476, 25479, 25473, 25475, 0.0))  # Red (high=25479)
        # Option LTP=75.0 <= Option VWAP 80.0 -> MUST REJECT (ABORT_OPTION_VWAP)
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 33), 25475, 25486, 25474, 25484, 0.0), sim_option_ltp=75.0)
        self.assertIsNone(eng.position)

        # Now test Option Close > Option VWAP using PDH sweep with valid Option candles
        eng2, broker2 = _make_engine(self._tmp.name, sim_option_vwap=None)
        broker2.sim_strike_quotes = {"NIFTY08DEC2625600PE": 76.0}
        broker2.sim_option_candles["NIFTY08DEC2625600PE"] = [
            {"timestamp": "2026-12-02 09:30:00", "open": 62.0, "high": 66.0, "low": 61.0, "close": 65.0, "volume": 10000},
            {"timestamp": "2026-12-02 09:31:00", "open": 65.0, "high": 77.0, "low": 64.0, "close": 76.0, "volume": 20000},
        ]
        # PDH=25620 -> sweep to 25632 -> Green -> Red reclaim below 25620
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25615, 25632, 25614, 25625, 0.0))
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25625, 25630, 25622, 25628, 0.0))  # Green (low=25622)
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25628, 25629, 25615, 25617, 0.0))  # Red < 25622 & < 25620
        self.assertIsNotNone(eng2.position)
        self.assertEqual(eng2.position.option_symbol, "NIFTY08DEC2625600PE")
        self.assertEqual(eng2.position.option_entry, 76.0)

    def test_sweep_reclaim_window_5_bars_vs_6_7_bars_on_0_05pct_penetration(self):
        # 1. Shallow sweep (< 0.05% of 25480 = 12.74 pts): 8 pts -> expires after 5 bars (bar 6 fails)
        eng1, _ = _make_engine(self._tmp.name, sim_option_vwap=65.0)
        eng1.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25472, 25475, 0.0))  # 8 pts
        for i in range(1, 6):  # bars 1..5 inside sweep
            eng1.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30 + i), 25475, 25479, 25473, 25474, 0.0))
        self.assertEqual(eng1.state, EngineState.AWAITING_1M_CONFIRMATION)
        # Bar 6 -> expired!
        eng1.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 36), 25474, 25486, 25473, 25484, 0.0), sim_option_ltp=75.0)
        self.assertEqual(eng1.state, EngineState.SCANNING_LIQUIDITY)
        self.assertIsNone(eng1.position)

        # 2. Deep sweep (>= 0.05% of 25480 = 12.74 pts): 16 pts (0.063%) -> reclaims cleanly on bar 7!
        eng2, _ = _make_engine(self._tmp.name, sim_option_vwap=65.0)
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25464, 25470, 0.0))  # 16 pts = 0.063%
        for i in range(1, 7):  # bars 1..6 (bar 6 is Red with high=25479)
            eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30 + i), 25476, 25479, 25469, 25472, 0.0))
        self.assertEqual(eng2.state, EngineState.AWAITING_1M_CONFIRMATION)
        # Bar 7 -> Green reclaim > 25479 and > PDL 25480 -> ENTERS TRADE!
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 37), 25472, 25485, 25471, 25483, 0.0), sim_option_ltp=75.0)
        self.assertIsNotNone(eng2.position)
        self.assertEqual(eng2.state, EngineState.IN_POSITION)

    def test_closest_to_atm_capital_band_selection_and_daily_1200_loss_cap(self):
        eng, broker = _make_engine(self._tmp.name, sim_option_vwap=60.0)
        # Spot ~25500 -> ATM is 25500 (too expensive ₹120), 25550 is ₹90 (too expensive),
        # 25600 is ₹78 (₹5,070 in band - CLOSEST to ATM!), 25650 is ₹65 (₹4,225 also in band)
        broker.sim_strike_quotes = {
            "NIFTY08DEC2625500CE": 120.0,
            "NIFTY08DEC2625550CE": 90.0,
            "NIFTY08DEC2625600CE": 78.0,
            "NIFTY08DEC2625650CE": 65.0,
        }
        chosen = broker.select_option_strike_in_capital_band(
            "NIFTY", 25502.0, "08DEC26", "CE", qty=65, min_cap=4000.0, max_cap=5500.0
        )
        self.assertEqual(chosen, ("NIFTY08DEC2625600CE", 78.0))

        # Daily loss cap ₹1,200 enforcement
        eng.daily_realized_pnl = -1200.0
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        self.assertEqual(eng.state, EngineState.DAILY_HALT)

        # Verify telemetry recovery recovers today's P&L across restarts
        today_str = date.today().strftime("%Y-%m-%d")
        with open(self._tmp.name, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": f"{today_str}T10:05:00", "mode": "PAPER", "event": "POSITION_CLOSED", "reason": "FULL_STOP_LOSS", "pnl": -750.0}) + "\n")
            f.write(json.dumps({"ts": f"{today_str}T10:25:00", "mode": "FORWARD_TEST", "event": "POSITION_CLOSED", "reason": "FULL_STOP_LOSS", "pnl": -9999.0}) + "\n")
        pnl, sls, cnt = _recover_daily_stats_from_telemetry(date.today(), self._tmp.name)
        self.assertEqual(pnl, -750.0)
        self.assertEqual(sls, 1)
        self.assertEqual(cnt, 1)


if __name__ == "__main__":
    unittest.main()
