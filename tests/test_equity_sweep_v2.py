import datetime
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import broker_adapter
import config
from engines.common.feed_health import (
    FEED_DEAD,
    FEED_LIVE,
    FEED_STALE,
    FeedHealthMachine,
    _verify_protective_exit,
    is_cross_process_rate_limited,
    trigger_cross_process_rate_limit,
)
from engines.common.lifecycle import (
    EnginePhase,
    EngineSubstate,
    TelemetryWriter,
)
from engines.equity_intraday import engine as eq_engine
from engines.equity_intraday.engine import (
    EquitySweepEngine,
    assert_paper_or_analyze_mode,
    check_index_rs_gate,
    compute_cost_adjusted_sizing,
    compute_structural_target,
)
from engines.equity_intraday.levels import (
    Candle3m,
    EquityLevel,
    LevelType,
    MarketRegimePublisher,
    SymbolLevelEngine,
    cluster_levels,
)
from engines.equity_intraday.screener import (
    load_equity_pdh_pdl_cache,
    select_trending_sensex_stocks,
)
import morning_launch

IST = ZoneInfo("Asia/Kolkata")


def _ts(hour, minute, day="2026-12-03"):
    return datetime.datetime.strptime(f"{day} {hour:02d}:{minute:02d}:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)


def _bar(hour, minute, o, h, l, c, vol=20000.0, day="2026-12-03"):
    return Candle3m(timestamp=_ts(hour, minute, day=day), open=o, high=h, low=l, close=c, volume=vol)


class _DummyOrderBroker:
    def __init__(self, mode="SIMULATION"):
        self.mode = mode
        self.ws_connected = True
        self.subscribed = set()
        self.quotes = {}
        self.allow_rest_calls = 0
        self.market_orders = []
        self.limit_orders = []
        self.cancelled_orders = []
        self.orderbook_rows = []
        self.positions_rows = []
        self.client = None

    def is_rate_limited(self):
        return False

    def is_analyze_or_paper_mode(self, strategy=None):
        return True

    def subscribe_batch(self, symbols, exchange=None):
        for item in symbols:
            if isinstance(item, tuple):
                self.subscribed.add(item)

    def get_quote(self, sym, exchange, advance_sim=False, allow_rest=True, for_order_entry=False):
        if allow_rest:
            self.allow_rest_calls += 1
        return self.quotes.get(sym)

    def fetch_intraday_history(self, sym, exchange, interval="3m"):
        return []

    def place_market_order(self, sym, exchange, action, qty, strategy=None, ltp=None):
        oid = f"SIM-MKT-{len(self.market_orders) + 1}"
        px = float(ltp or (self.quotes.get(sym) or {}).get("ltp", 1000.0))
        self.market_orders.append((sym, action, qty, px))
        return {"status": "success", "orderid": oid, "fill_price": px}

    def place_limit_order(self, sym, exchange, action, qty, price, strategy=None, product="MIS"):
        oid = f"SIM-LMT-{len(self.limit_orders) + 1}"
        self.limit_orders.append((oid, sym, action, qty, price))
        row = {
            "orderid": oid,
            "symbol": sym,
            "exchange": exchange,
            "action": action,
            "price": price,
            "average_price": 0.0,
            "quantity": qty,
            "filled_quantity": 0,
            "order_status": "open",
        }
        self.orderbook_rows.append(row)
        return {
            "status": "success",
            "orderid": oid,
            "order_status": "open",
            "price": price,
            "fill_price": 0.0,
            "filled_quantity": 0,
            "quantity": qty,
        }

    def cancel_order(self, orderid, strategy=None):
        self.cancelled_orders.append(orderid)
        for o in self.orderbook_rows:
            if o["orderid"] == orderid:
                o["order_status"] = "cancelled"
                return {
                    "status": "success",
                    "orderid": orderid,
                    "order_status": "cancelled",
                    "filled_quantity": o["filled_quantity"],
                    "average_price": o["average_price"],
                }
        return {"status": "error", "message": "not found"}

    def get_orderbook(self):
        return [dict(o) for o in self.orderbook_rows]

    def get_positions(self):
        return [dict(p) for p in self.positions_rows]


class TestEquitySweepV2(unittest.TestCase):
    def test_common_lifecycle_telemetry_and_cross_process_429_guard(self):
        self.assertEqual(len(list(EnginePhase)), 7)
        self.assertEqual(
            {s.value for s in EngineSubstate},
            {"AWAITING_RECLAIM", "PENDING_LIMIT", "INITIAL_SL", "BREAKEVEN", "PROFIT_TRAIL", "DAILY_HALT"},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            tel_path = os.path.join(tmpdir, "tel.jsonl")
            tw = TelemetryWriter(tel_path, engine="equity_sweep_v2_1", mode="PAPER")
            rec = tw.emit(
                state=EnginePhase.IN_POSITION,
                substate=EngineSubstate.BREAKEVEN,
                event="BREAKEVEN_ARMED",
                symbol="RELIANCE",
                direction="LONG",
                daily_pnl=125.5,
                mfe_r=1.15,
                mae_r=0.2,
                pnl_net=0.0,
                ts=_ts(11, 0),
            )
            self.assertIn("+05:30", rec["ts"])
            with open(tel_path, "r", encoding="utf-8") as f:
                loaded = json.loads(f.readline())
            for k in (
                "ts", "mode", "engine", "state", "substate", "event",
                "symbol", "direction", "daily_pnl", "reject_reason", "mfe_r", "mae_r", "pnl_net",
            ):
                self.assertIn(k, loaded)

            lock_path = os.path.join(tmpdir, "rest_rate_limit_lock.json")
            self.assertFalse(is_cross_process_rate_limited(lock_path=lock_path, now_epoch=1000.0))
            trigger_cross_process_rate_limit(60.0, reason="429", source="test", lock_path=lock_path, now_epoch=1000.0)
            self.assertTrue(is_cross_process_rate_limited(lock_path=lock_path, now_epoch=1030.0))
            self.assertFalse(is_cross_process_rate_limited(lock_path=lock_path, now_epoch=1061.0))

            # 429-safe _verify_protective_exit: must trigger cooldown and return False on 429
            class _Client429:
                def orderbook(self):
                    return {"status": "error", "message": "429 Too Many Requests"}

                def positionbook(self):
                    return {"status": "success", "data": []}

            class _Broker429:
                mode = "OPENALGO"
                client = _Client429()
                triggered = 0

                def is_rate_limited(self):
                    return False

                def _trigger_429_cooldown(self, sec=60.0):
                    self.triggered += 1

            b429 = _Broker429()
            ok, msg = _verify_protective_exit(b429, "TCS", "NSE", {"status": "success", "orderid": "O1"}, lock_path=lock_path)
            self.assertFalse(ok)
            self.assertIn("429", msg)
            self.assertEqual(b429.triggered, 1)

    def test_broker_adapter_tuple_ws_keys_mixed_batch_and_limit_partial_fill_cancel(self):
        # 1. Mixed-exchange subscribe_batch and (symbol, exchange) _ws_quotes isolation
        ba = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
        ba.mode = "OPENALGO"
        ba.ws_connected = True
        ba.subscribed = set()
        ba._sub_lock = threading.Lock()
        ba._quote_lock = threading.Lock()
        ba._order_lock = threading.Lock()
        ba._quote_cache = {}
        ba._ws_quotes = {}
        ba._ws_last_valid_ts = {}
        ba._last_resub_ts = {}
        ba._last_rest_quote_ts = 0.0
        ba._rate_limit_until = 0.0
        ba._rate_limit_lock_path = None
        ba._sim_orders = {}
        ba._sim_positions = {}
        ba._sim_order_seq = 0

        class _MixedWSClient:
            def __init__(self):
                self.subs = []

            def subscribe_quote(self, items):
                self.subs.extend(items)

            def get_quotes(self, symbol, exchange):
                ltp = 2500.0 if exchange == "NSE" else 2505.0
                return {"quote": {exchange: {symbol: {"ltp": ltp, "bid": ltp - 0.5, "ask": ltp + 0.5, "timestamp": "10:30:00"}}}}

        ba.client = _MixedWSClient()
        with patch("time.sleep", return_value=None):
            ba.subscribe_batch([("RELIANCE", "NSE"), ("RELIANCE", "BSE"), ("SENSEX", "BSE_INDEX")])
        self.assertEqual(len(ba.subscribed), 3)
        q_nse = ba._try_ws_quote("RELIANCE", "NSE")
        q_bse = ba._try_ws_quote("RELIANCE", "BSE")
        self.assertEqual(q_nse["ltp"], 2500.0)
        self.assertEqual(q_bse["ltp"], 2505.0)
        self.assertIn(("RELIANCE", "NSE"), ba._ws_quotes)
        self.assertIn(("RELIANCE", "BSE"), ba._ws_quotes)

        # 2. SIMULATION place_limit_order -> partial fill -> cancel -> positionbook accuracy
        with patch.object(config, "MODE", "SIMULATION"):
            sim_b = broker_adapter.BrokerAdapter()
            # TCS in BULLISH sim starts at 3515.0; place BUY LIMIT below market at 3500.0
            res = sim_b.place_limit_order("TCS", "NSE", "BUY", 10, 3500.0)
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["order_status"], "open")
            oid = res["orderid"]

            # Partial fill 4 of 10
            sim_b.simulate_limit_fill(oid, filled_qty=4, fill_price=3500.0)
            ob = sim_b.get_orderbook()
            row = [o for o in ob if o["orderid"] == oid][0]
            self.assertEqual(row["order_status"], "partial")
            self.assertEqual(row["filled_quantity"], 4)

            # Cancel remaining 6
            c_res = sim_b.cancel_order(oid)
            self.assertEqual(c_res["status"], "success")
            self.assertEqual(c_res["filled_quantity"], 4)
            self.assertEqual(c_res["cancelled_quantity"], 6)

            pos = sim_b.get_positions()
            self.assertEqual(pos[0]["symbol"], "TCS")
            self.assertEqual(pos[0]["quantity"], 4)
            self.assertEqual(pos[0]["average_price"], 3500.0)

    def test_screener_regime_agnostic_top4_gap_ltp_lazy_atr_and_pdh_pdl_cache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            atr_cache = os.path.join(tmpdir, "atr_cache.json")
            pdh_cache = os.path.join(tmpdir, "pdh_cache.json")
            daily_bars = [
                {"timestamp": f"2026-11-{10 + i:02d}", "open": 1000.0, "high": 1015.0, "low": 985.0, "close": 1002.0}
                for i in range(18)
            ]

            class _ScreenerBroker:
                def __init__(self, quotes):
                    self.mode = "OPENALGO"
                    self.client = object()
                    self.quotes = quotes
                    self.history_calls = 0

                def is_rate_limited(self):
                    return False

                def get_multiquotes(self, symbols, exchange="NSE"):
                    return self.quotes

                def fetch_intraday_history(self, sym, exchange="NSE", interval="D", start_date=None, end_date=None):
                    self.history_calls += 1
                    return daily_bars

            quotes = {}
            for sym in config.SENSEX_30_SYMBOLS:
                quotes[sym] = {
                    "ltp": 1001.0,
                    "prev_close": 1000.0,
                    "open": 1000.5,
                    "high": 1003.0,
                    "low": 999.0,
                    "bid": 1000.8,
                    "ask": 1001.2,
                    "volume": 3500000,
                }
            # MARUTI & TRENT > ₹5000 must be filtered out; HCLTECH gaps > 1.50% after 09:08 IST
            quotes["MARUTI"].update({"ltp": 11400.0, "prev_close": 11380.0, "open": 11390.0, "bid": 11398.0, "ask": 11402.0})
            quotes["HCLTECH"].update({"ltp": 1020.0, "prev_close": 1000.0, "open": 1018.0, "bid": 1019.8, "ask": 1020.2, "volume": 9000000})
            # Top liquid stocks with small sideways move (+0.1% avg breadth)
            for s in ("RELIANCE", "TCS", "INFY", "SBIN"):
                quotes[s].update({"volume": 8000000, "open": 1002.0, "ltp": 1003.0})

            b1 = _ScreenerBroker(quotes)
            res = select_trending_sensex_stocks(
                b1,
                return_details=True,
                now_ist=_ts(9, 10),
                atr_cache_path=atr_cache,
                pdh_pdl_cache_path=pdh_cache,
            )
            self.assertEqual(res["regime"], "SIDEWAYS")
            self.assertEqual(len(res["watchlist"]), 4)
            self.assertNotIn("MARUTI", res["watchlist"])
            self.assertNotIn("HCLTECH", res["watchlist"])
            # Lazy ATR + PDH/PDL should make <= 4 history calls (zero 30-stock burst!)
            self.assertLessEqual(b1.history_calls, 4)
            self.assertEqual(len(res["pdh_pdl"]), 4)

            # Second run with warm caches must make 0 history REST calls!
            b2 = _ScreenerBroker(quotes)
            res2 = select_trending_sensex_stocks(
                b2,
                return_details=True,
                now_ist=_ts(9, 12),
                atr_cache_path=atr_cache,
                pdh_pdl_cache_path=pdh_cache,
            )
            self.assertEqual(b2.history_calls, 0)
            self.assertEqual(res2["watchlist"], res["watchlist"])
            cached_pd = load_equity_pdh_pdl_cache(_ts(9, 12).date(), cache_path=pdh_cache)
            self.assertEqual(len(cached_pd), 4)

    def test_morning_launch_launches_on_sideways_and_seeds_pdh_pdl(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dt_path = os.path.join(tmpdir, "daily_targets.json")
            pd_cache = os.path.join(tmpdir, "pdh_pdl.json")
            eq_res = {
                "regime": "SIDEWAYS",
                "direction": "BOTH",
                "avg_move_pct": 0.08,
                "watchlist": ["RELIANCE", "TCS", "INFY", "SBIN"],
                "pdh_pdl": {
                    "RELIANCE": {"pdh": 2520.0, "pdl": 2480.0, "prev_ts": "2026-12-02"},
                },
            }
            payload = morning_launch.save_daily_targets({"candidate_strikes": ["NIFTY01DEC2626200CE"]}, eq_res, path=dt_path)
            self.assertTrue(bool(payload["equity"]["watchlist"]))
            self.assertIn("RELIANCE", payload["equity"]["pdh_pdl"])
            morning_launch.seed_pdh_pdl_cache(eq_res["pdh_pdl"], cache_path=pd_cache)
            self.assertIn("RELIANCE", load_equity_pdh_pdl_cache(cache_path=pd_cache))

    def test_levels_or_lock_5bar_fractal_eqh_eql_clustering_and_non_self_invalidating_mss(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            reg_path = os.path.join(tmpdir, "market_regime_state.json")
            pub = MarketRegimePublisher(path=reg_path)
            le = SymbolLevelEngine("RELIANCE", regime_publisher=pub)
            le.set_pdh_pdl(2520.0, 2480.0, ts=_ts(9, 10))

            # 09:15..10:12 OR candles (ORH=2505, ORL=2490)
            le.on_3m_candle(_bar(9, 15, 2498, 2505, 2495, 2500))
            le.on_3m_candle(_bar(9, 18, 2500, 2502, 2490, 2494))
            self.assertFalse(le.or_locked)

            # 10:15 candle locks ORH/ORL
            le.on_3m_candle(_bar(10, 15, 2494, 2498, 2492, 2496))
            self.assertTrue(le.or_locked)
            self.assertEqual(le.orh, 2505.0)
            self.assertEqual(le.orl, 2490.0)

            # 5-bar fractal FSH confirmed strictly on bar i+2 close
            le2 = SymbolLevelEngine("TCS")
            le2.on_3m_candle(_bar(10, 15, 1000, 1005, 998, 1004))
            le2.on_3m_candle(_bar(10, 18, 1004, 1008, 1002, 1007))
            le2.on_3m_candle(_bar(10, 21, 1007, 1012, 1006, 1009))  # i (peak 1012)
            le2.on_3m_candle(_bar(10, 24, 1009, 1010, 1003, 1004))  # i+1 -> NOT confirmed yet!
            self.assertNotIn("FSH_1021", le2.levels)
            le2.on_3m_candle(_bar(10, 27, 1004, 1006, 1000, 1002))  # i+2 -> CONFIRMED!
            self.assertIn("FSH_1021", le2.levels)

            # Second FSH within 0.05% (1012.40 vs 1012.00 -> 0.0395% <= 0.05%) upgrades to Tier-1 EQH
            le2.on_3m_candle(_bar(10, 30, 1002, 1007, 1001, 1006))
            le2.on_3m_candle(_bar(10, 33, 1006, 1010, 1005, 1009))
            le2.on_3m_candle(_bar(10, 36, 1009, 1012.4, 1008, 1010))
            le2.on_3m_candle(_bar(10, 39, 1010, 1011, 1005, 1006))
            le2.on_3m_candle(_bar(10, 42, 1006, 1008, 1002, 1004))
            self.assertIn("EQH_1036", le2.levels)
            self.assertEqual(le2.levels["EQH_1036"].tier, 1)

            # Isolated High vs Low 0.08% clustering anchored to highest tier
            lvls = [
                EquityLevel("PDH", LevelType.PDH, 1000.0, is_high=True, tier=1, created_at=_ts(9, 0)),
                EquityLevel("ORH", LevelType.ORH, 1000.5, is_high=True, tier=2, created_at=_ts(9, 30)),
                EquityLevel("FSH_1", LevelType.FSH, 1000.7, is_high=True, tier=3, created_at=_ts(10, 20)),
                EquityLevel("PDL", LevelType.PDL, 1000.3, is_high=False, tier=1, created_at=_ts(9, 0)),
            ]
            clustered = cluster_levels(lvls, cluster_pct=0.08)
            self.assertEqual(len(clustered), 2)
            self.assertEqual({c.level_id for c in clustered}, {"PDH", "PDL"})

            # Non-self-invalidating MSS_INVALIDATED (2 consec closes > Tier-1/2 & > VWAP)
            le3 = SymbolLevelEngine("INFY", regime_publisher=pub)
            le3.set_pdh_pdl(1000.0, 980.0, ts=_ts(9, 10))
            # 1 close > PDH (<= 0.60%) does NOT trigger MSS on Bar 0
            res1 = le3.on_3m_candle(_bar(10, 18, 998, 1004, 997, 1002, vol=10000))
            self.assertEqual(res1["mss_events"], [])
            self.assertFalse(le3.mss_high_invalidated)
            # 2nd consecutive close > PDH and > VWAP triggers MSS_INVALIDATED for HIGH (blocks SHORT, keeps LONG)
            res2 = le3.on_3m_candle(_bar(10, 21, 1002, 1005, 1001, 1003, vol=10000))
            self.assertEqual(len(res2["mss_events"]), 1)
            self.assertTrue(le3.mss_high_invalidated)
            self.assertFalse(le3.mss_low_invalidated)
            self.assertTrue(os.path.isfile(reg_path))
            with open(reg_path, "r", encoding="utf-8") as f:
                reg_data = json.load(f)
            self.assertIn("INFY", reg_data["mss_invalidated_symbols"])

    def _make_engine(self, tmpdir, broker, watchlist=None):
        return EquitySweepEngine(
            broker=broker,
            watchlist=watchlist or ["RELIANCE"],
            state_path=os.path.join(tmpdir, "state.json"),
            regime_path=os.path.join(tmpdir, "regime.json"),
            telemetry_path=os.path.join(tmpdir, "tel.jsonl"),
            pdh_pdl_cache_path=os.path.join(tmpdir, "pd.json"),
            simulation_clock=False,
        )

    def test_bar0_and_bars1_to_4_reclaim_rs_gate_target_sizing_and_trailing(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            eq_engine, "LOG_FILE", os.path.join(tmpdir, "eq_trades.csv")
        ):
            b = _DummyOrderBroker()
            eng = self._make_engine(tmpdir, b)
            eng.initialize_session(
                pdh_pdl_override={"RELIANCE": {"pdh": 1030.0, "pdl": 1000.0}},
                now_dt=_ts(10, 10),
                hydrate_history=False,
            )
            eng.on_3m_bar_close("RELIANCE", _bar(9, 15, 1010.0, 1025.0, 1000.0, 1012.0, vol=10000.0), now_dt=_ts(9, 18))
            le = eng.level_engines["RELIANCE"]
            le.lock_opening_range("TEST")
            eng.phase = EnginePhase.HUNTING_SETUP

            # Seed 19 more prior bars (total 20) with vol=10000
            for i in range(1, 20):
                m_total = 9 * 60 + 15 + i * 3
                hh, mm = m_total // 60, m_total % 60
                eng.candles_by_sym["RELIANCE"].append(
                    {"timestamp": f"2026-12-03 {hh:02d}:{mm:02d}:00", "open": 1005.0, "high": 1008.0, "low": 1002.0, "close": 1006.0, "volume": 10000.0}
                )

            # Live ticks: RELIANCE +0.20%, SENSEX +0.05% -> RS = +0.15% >= 0
            b.quotes["RELIANCE"] = {"ltp": 1002.0, "prev_close": 1000.0, "bid": 1001.9, "ask": 1002.1, "spread": 0.2, "valid_depth": True}
            b.quotes["SENSEX"] = {"ltp": 83041.5, "prev_close": 83000.0, "bid": 83040.0, "ask": 83043.0, "spread": 3.0, "valid_depth": True}
            eng.on_live_tick("SENSEX", b.quotes["SENSEX"], _ts(10, 20), now_mono=100.0)
            eng.on_live_tick("RELIANCE", b.quotes["RELIANCE"], _ts(10, 20), now_mono=100.0)

            # Bar 0 sweep of PDL=1000.0 (low=998.0 -> 0.20% sweep in [0.10%, 0.60%]), closes back at 1002.0 with vol=12000 (>=1.0x SMA20)
            eng.on_3m_bar_close("RELIANCE", _bar(10, 21, 1001.5, 1002.5, 998.0, 1002.0, vol=12000.0), now_dt=_ts(10, 21))
            self.assertEqual(eng.phase, EnginePhase.IN_POSITION)
            self.assertEqual(eng.substate, EngineSubstate.INITIAL_SL)
            pos = eng.active_position
            self.assertEqual(pos["direction"], "LONG")
            # SL = 998.0 - 0.05 = 997.95, risk_sh = 4.05, cost = 1002*0.0012 = 1.2024 -> eff_risk = 5.2524
            # qty = min(int(400/5.2524)=76, int(25000/1002)=24) = 24
            self.assertEqual(pos["qty"], 24)

            # +1.0R Breakeven (entry 1002 + 4.05 = 1006.05 -> SL moves to entry + 0.12% = 1003.20)
            eng.on_live_tick("RELIANCE", {"ltp": 1006.2, "prev_close": 1000.0, "valid_depth": True, "spread": 0.2}, _ts(10, 22), now_mono=105.0)
            self.assertEqual(eng.substate, EngineSubstate.BREAKEVEN)
            self.assertAlmostEqual(eng.active_position["stop_loss"], 1003.20, places=2)

            # +1.5R Climactic Exhaustion Exit into Tier-1 PDH (1030.0) with >= 2.5x SMA20 (30000)
            eng.on_live_tick("RELIANCE", {"ltp": 1029.5, "prev_close": 1000.0, "valid_depth": True, "spread": 0.2}, _ts(10, 24), now_mono=110.0)
            self.assertEqual(eng.substate, EngineSubstate.PROFIT_TRAIL)
            eng.on_3m_bar_close("RELIANCE", _bar(10, 24, 1020.0, 1030.2, 1019.0, 1028.0, vol=35000.0), now_dt=_ts(10, 24))
            self.assertIsNone(eng.active_position)
            self.assertEqual(eng.trades_today, 1)
            self.assertGreater(eng.daily_pnl, 0.0)

    def test_limit_ttl_partial_fill_short_target_rs_inversion_and_handover(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            eq_engine, "LOG_FILE", os.path.join(tmpdir, "eq_trades.csv")
        ):
            b = _DummyOrderBroker()
            eng = self._make_engine(tmpdir, b)
            eng.initialize_session(
                pdh_pdl_override={"RELIANCE": {"pdh": 1000.0, "pdl": 970.0}},
                now_dt=_ts(10, 10),
                hydrate_history=False,
            )
            eng.on_3m_bar_close("RELIANCE", _bar(9, 15, 990.0, 998.0, 980.0, 988.0, vol=10000.0), now_dt=_ts(9, 18))
            le = eng.level_engines["RELIANCE"]
            le.lock_opening_range("TEST")
            eng.phase = EnginePhase.HUNTING_SETUP

            for i in range(20):
                m_total = 9 * 60 + 15 + i * 3
                hh, mm = m_total // 60, m_total % 60
                eng.candles_by_sym["RELIANCE"].append(
                    {"timestamp": f"2026-12-03 {hh:02d}:{mm:02d}:00", "open": 996.0, "high": 998.0, "low": 992.0, "close": 995.0, "volume": 10000.0}
                )

            # SHORT RS inversion check + stale-index fallback
            ok_rs, _, _ = check_index_rs_gate(
                "SHORT",
                {"ltp": 995.0, "prev_close": 1000.0},
                {"ltp": 82900.0, "prev_close": 83000.0},
                index_live=True,
            )
            self.assertTrue(ok_rs)  # Stock -0.5% weaker than Index -0.12% -> SHORT allowed
            bad_rs, _, _ = check_index_rs_gate(
                "SHORT",
                {"ltp": 1005.0, "prev_close": 1000.0},
                {"ltp": 82500.0, "prev_close": 83000.0},
                index_live=True,
            )
            self.assertFalse(bad_rs)  # Stock +0.5% vs Index -0.6% -> SHORT rejected
            stale_ok, stale_reason, _ = check_index_rs_gate(
                "SHORT",
                {"ltp": 1005.0, "prev_close": 1000.0},
                None,
                index_live=False,
            )
            self.assertTrue(stale_ok)
            self.assertEqual(stale_reason, "INDEX_RS_STALE_FALLBACK")

            # Symmetrical SHORT max() target selection
            tgt = compute_structural_target("SHORT", 997.0, le.get_active_clustered_levels())
            self.assertEqual(tgt, 980.0)  # max(980.0 ORL, 970.0 PDL) < 997.0

            # Large reclaim bar triggers LIMIT at tick-clamped body midpoint (Open 1000 + Close 996)/2 = 998.0
            b.quotes["RELIANCE"] = {"ltp": 996.0, "prev_close": 1000.0, "bid": 995.9, "ask": 996.1, "spread": 0.2, "valid_depth": True}
            b.quotes["SENSEX"] = {"ltp": 82900.0, "prev_close": 83000.0, "bid": 82899.0, "ask": 82901.0, "spread": 2.0, "valid_depth": True}
            eng.on_live_tick("SENSEX", b.quotes["SENSEX"], _ts(10, 20), now_mono=100.0)
            eng.on_live_tick("RELIANCE", b.quotes["RELIANCE"], _ts(10, 20), now_mono=100.0)

            # Bar 0 sweeps PDH=1000.0 (high=1003.0 -> +0.30%), does NOT reclaim yet (close=1001.0) -> ARMED
            eng.on_3m_bar_close("RELIANCE", _bar(10, 21, 999.0, 1003.0, 998.5, 1001.0, vol=10000.0), now_dt=_ts(10, 21))
            self.assertEqual(eng.phase, EnginePhase.SETUP_ARMED)
            self.assertEqual(eng.substate, EngineSubstate.AWAITING_RECLAIM)

            # Bar 1 reclaims with big body (Open 1000, Close 996 -> mid=998.0 > LTP 996.0) -> PENDING_LIMIT
            eng.on_3m_bar_close("RELIANCE", _bar(10, 24, 1000.0, 1000.5, 995.5, 996.0, vol=15000.0), now_dt=_ts(10, 24))
            self.assertEqual(eng.phase, EnginePhase.SETUP_ARMED)
            self.assertEqual(eng.substate, EngineSubstate.PENDING_LIMIT)
            self.assertEqual(eng.pending_limit["limit_price"], 998.0)

            # Partial fill 5 shares, then 2-bar TTL expires -> promotes 5 shares to IN_POSITION
            b.orderbook_rows[0]["filled_quantity"] = 5
            b.orderbook_rows[0]["average_price"] = 998.0
            b.orderbook_rows[0]["order_status"] = "partial"
            eng.on_3m_bar_close("RELIANCE", _bar(10, 27, 996.0, 997.0, 994.0, 995.0, vol=10000.0), now_dt=_ts(10, 27))
            self.assertEqual(eng.pending_limit["bars_elapsed"], 1)
            eng.on_3m_bar_close("RELIANCE", _bar(10, 30, 995.0, 996.5, 993.5, 994.0, vol=10000.0), now_dt=_ts(10, 30))
            self.assertEqual(eng.phase, EnginePhase.IN_POSITION)
            self.assertEqual(eng.active_position["qty"], 5)
            self.assertEqual(len(b.cancelled_orders), 1)

            # 13:30 IST hard flatten triggers SESSION_HANDOVER
            b.quotes["RELIANCE"]["ltp"] = 992.0
            eng.last_quotes["RELIANCE"] = b.quotes["RELIANCE"]
            stopped = eng.check_session_handover(_ts(13, 30))
            self.assertTrue(stopped)
            self.assertEqual(eng.phase, EnginePhase.SESSION_HANDOVER)
            self.assertIsNone(eng.active_position)

    def test_1315_cancels_pending_limit_and_tighter_of_9ema_vs_swing_trailing(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            eq_engine, "LOG_FILE", os.path.join(tmpdir, "eq_trades.csv")
        ):
            b = _DummyOrderBroker()
            eng = self._make_engine(tmpdir, b)
            eng.initialize_session(
                pdh_pdl_override={"RELIANCE": {"pdh": 1050.0, "pdl": 1000.0}},
                now_dt=_ts(10, 10),
                hydrate_history=False,
            )
            eng.on_3m_bar_close("RELIANCE", _bar(9, 15, 1010.0, 1040.0, 1002.0, 1015.0, vol=10000.0), now_dt=_ts(9, 18))
            eng.level_engines["RELIANCE"].lock_opening_range("TEST")
            eng.phase = EnginePhase.HUNTING_SETUP

            for i in range(19):
                m_total = 9 * 60 + 21 + i * 3
                hh, mm = m_total // 60, m_total % 60
                eng.candles_by_sym["RELIANCE"].append(
                    {"timestamp": f"2026-12-03 {hh:02d}:{mm:02d}:00", "open": 1010.0, "high": 1012.0, "low": 1008.0, "close": 1010.0, "volume": 10000.0}
                )

            # Activate LONG position at 1004.0 with SL 1000.0 (risk=4.0 -> +1.5R = 1010.0)
            eng._activate_position_from_fill(
                symbol="RELIANCE",
                direction="LONG",
                qty=10,
                entry_price=1004.0,
                initial_sl=1000.0,
                target_price=1050.0,
                level_id="PDL",
                level_tier=1,
                orderid="ORD-TRAIL",
                ts=_ts(10, 20),
            )
            b.quotes["RELIANCE"] = {"ltp": 1012.0, "valid_depth": True, "spread": 0.2}
            eng.on_live_tick("RELIANCE", b.quotes["RELIANCE"], _ts(10, 22), now_mono=100.0)
            self.assertEqual(eng.substate, EngineSubstate.PROFIT_TRAIL)

            # Bar close at 1014 with low 1011.5 -> tighter of (9 EMA ~1010.8 vs prior 3m swing low 1008.0) tightens SL above BE
            eng.on_3m_bar_close("RELIANCE", _bar(10, 24, 1011.0, 1015.0, 1011.5, 1014.0, vol=12000.0), now_dt=_ts(10, 24))
            self.assertIsNotNone(eng.active_position)
            self.assertGreater(eng.active_position["stop_loss"], 1004.0)

            # Bar close breaking below 9 EMA / swing triggers PROFIT_TRAIL exit
            eng.on_3m_bar_close("RELIANCE", _bar(10, 27, 1013.0, 1013.5, 1005.0, 1006.0, vol=12000.0), now_dt=_ts(10, 27))
            self.assertIsNone(eng.active_position)

            # 13:15 IST cancels unfilled pending_limit and hands over cleanly
            resp = b.place_limit_order("RELIANCE", "NSE", "BUY", 5, 1001.0)
            eng.pending_limit = {
                "orderid": resp["orderid"],
                "symbol": "RELIANCE",
                "direction": "LONG",
                "qty": 5,
                "limit_price": 1001.0,
                "initial_sl": 996.0,
                "target_price": 1050.0,
                "level_id": "PDL",
                "level_tier": 1,
                "bars_elapsed": 0,
                "ttl_bars": 2,
            }
            eng.phase = EnginePhase.SETUP_ARMED
            eng.substate = EngineSubstate.PENDING_LIMIT
            stopped_1315 = eng.check_session_handover(_ts(13, 15))
            self.assertTrue(stopped_1315)
            self.assertEqual(eng.phase, EnginePhase.SESSION_HANDOVER)
            self.assertIsNone(eng.pending_limit)
            self.assertIn(resp["orderid"], b.cancelled_orders)

    def test_restart_reconciliation_and_live_mode_block_and_sizing_cap(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            eq_engine, "LOG_FILE", os.path.join(tmpdir, "eq_trades.csv")
        ):
            # 1. MODE == LIVE must raise
            with patch.object(config, "MODE", "LIVE"):
                with self.assertRaises(RuntimeError):
                    assert_paper_or_analyze_mode(_DummyOrderBroker(mode="LIVE"))

            # 2. Cost-adjusted sizing & positive P&L does not expand -₹800 daily cap
            sz_pos = compute_cost_adjusted_sizing(1000.0, 995.0, "LONG", daily_pnl=500.0)
            self.assertEqual(sz_pos["remaining_headroom"], 800.0)
            sz_neg = compute_cost_adjusted_sizing(1000.0, 990.0, "LONG", daily_pnl=-795.0)
            self.assertFalse(sz_neg["ok"])
            self.assertIn("RISK_HEADROOM_REJECT", sz_neg["reason"])

            # 3. Restart reconciliation from saved state + broker positions
            b = _DummyOrderBroker()
            eng1 = self._make_engine(tmpdir, b)
            eng1.initialize_session(now_dt=_ts(10, 20), hydrate_history=False)
            eng1._activate_position_from_fill(
                symbol="RELIANCE",
                direction="LONG",
                qty=10,
                entry_price=1000.0,
                initial_sl=995.0,
                target_price=1015.0,
                level_id="PDL",
                level_tier=1,
                orderid="ORD-99",
                ts=_ts(10, 22),
            )
            b.positions_rows = [{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 10, "average_price": 1000.0}]

            eng2 = self._make_engine(tmpdir, b)
            eng2.initialize_session(now_dt=_ts(10, 25), hydrate_history=False)
            self.assertEqual(eng2.phase, EnginePhase.IN_POSITION)
            self.assertEqual(eng2.active_position["symbol"], "RELIANCE")
            self.assertEqual(eng2.active_position["qty"], 10)
            # Passive streaming assertion: initialize_session + on_live_tick never sets allow_rest=True
            eng2.on_live_tick("RELIANCE", {"ltp": 1001.0, "valid_depth": True, "spread": 0.2}, _ts(10, 26), now_mono=200.0)
            self.assertEqual(b.allow_rest_calls, 0)

    def test_mss_invalidated_emits_once_per_level_and_equity_30s_feed_health(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            eq_engine, "LOG_FILE", os.path.join(tmpdir, "eq_trades.csv")
        ):
            # (a) MSS_INVALIDATED fires only once per level across consecutive bars
            b = _DummyOrderBroker()
            eng = self._make_engine(tmpdir, b, watchlist=["HCLTECH"])
            eng.initialize_session(
                pdh_pdl_override={"HCLTECH": {"pdh": 1000.0, "pdl": 980.0}},
                now_dt=_ts(10, 10),
                hydrate_history=False,
            )
            le = eng.level_engines["HCLTECH"]
            # Bar 1 above PDH (<= 0.60%) -> no MSS yet
            eng.on_3m_bar_close("HCLTECH", _bar(10, 15, 999.0, 1004.0, 998.0, 1003.0, vol=10000.0), now_dt=_ts(10, 15))
            self.assertEqual(len(le.mss_events), 0)
            # Bar 2 above PDH -> emits MSS_INVALIDATED once for PDH and marks level CONSUMED
            eng.on_3m_bar_close("HCLTECH", _bar(10, 18, 1003.0, 1006.0, 1002.0, 1005.0, vol=10000.0), now_dt=_ts(10, 18))
            self.assertEqual(len(le.mss_events), 1)
            self.assertTrue(le.levels["PDH"].mss_invalidated)
            self.assertEqual(le.levels["PDH"].status, "CONSUMED")
            # Bars 3..5 remain well beyond PDH (>0.60%) -> must NOT re-emit for PDH
            eng.on_3m_bar_close("HCLTECH", _bar(10, 21, 1005.0, 1012.0, 1004.0, 1010.0, vol=10000.0), now_dt=_ts(10, 21))
            eng.on_3m_bar_close("HCLTECH", _bar(10, 24, 1010.0, 1015.0, 1009.0, 1012.0, vol=10000.0), now_dt=_ts(10, 24))
            eng.on_3m_bar_close("HCLTECH", _bar(10, 27, 1012.0, 1016.0, 1011.0, 1014.0, vol=10000.0), now_dt=_ts(10, 27))
            self.assertEqual(len(le.mss_events), 1)

            with open(eng.telemetry_path, "r", encoding="utf-8") as f:
                mss_records = [json.loads(line) for line in f if '"MSS_INVALIDATED"' in line]
            self.assertEqual(len(mss_records), 1)
            self.assertEqual(mss_records[0]["level_id"], "PDH")

            # (b) Cash-equity feed health uses 30.0s stale / 60.0s dead and evaluates quote age directly when allow_rest=False
            class _AgeAwareBroker(_DummyOrderBroker):
                def __init__(self):
                    super().__init__()
                    self.ws_ages = {}

                def get_ws_tick_age(self, sym, exchange, now_mono=None):
                    return self.ws_ages.get(sym)

            ab = _AgeAwareBroker()
            eng_fh = self._make_engine(tmpdir, ab, watchlist=["TCS", "INFY"])
            self.assertEqual(eng_fh.feed_health.stale_threshold_sec, 30.0)
            self.assertEqual(eng_fh.feed_health.dead_timeout_sec, 60.0)

            t_base = _ts(11, 30)
            # Fresh WS tick at t=100.0
            ab.ws_ages["TCS"] = 0.0
            eng_fh.on_live_tick("TCS", {"ltp": 2540.0, "valid_depth": True, "spread": 0.2}, t_base, now_mono=100.0)
            self.assertEqual(eng_fh.feed_health.get_state("TCS"), FEED_LIVE)

            # 20.0s-old quote marked stale_cache=True by broker_adapter (15s cap) stays FEED_LIVE under 30.0s equity threshold
            ab.ws_ages["TCS"] = 20.0
            eng_fh.on_live_tick(
                "TCS",
                {"ltp": 2540.0, "stale_cache": True, "valid_depth": True, "spread": 0.2},
                t_base + datetime.timedelta(seconds=20),
                now_mono=120.0,
            )
            self.assertEqual(eng_fh.feed_health.get_state("TCS"), FEED_LIVE)
            self.assertTrue(eng_fh.feed_health.is_live("TCS"))
            self.assertEqual(ab.allow_rest_calls, 0)

            # 30.0s-old quote (>= 30.0s) transitions out of FEED_LIVE (to FEED_STALE / FEED_RECOVERING)
            ab.ws_ages["TCS"] = 30.0
            with patch.object(eng_fh.feed_health, "attempt_recovery", return_value=FEED_STALE) as mock_rec:
                eng_fh.on_live_tick(
                    "TCS",
                    {"ltp": 2540.0, "stale_cache": True, "valid_depth": True, "spread": 0.2},
                    t_base + datetime.timedelta(seconds=30),
                    now_mono=130.0,
                )
                mock_rec.assert_called_once()
            self.assertEqual(eng_fh.feed_health.get_state("TCS"), FEED_STALE)
            self.assertFalse(eng_fh.feed_health.is_live("TCS"))

            # Also verify exchange_ts age directly: 20.0s stays FEED_LIVE, 30.0s transitions to FEED_STALE
            t_ref = _ts(11, 36)
            eng_fh.on_live_tick(
                "INFY",
                {"ltp": 1180.0, "exchange_ts": "2026-12-03 11:35:40"},
                t_ref,
                now_mono=200.0,
            )
            self.assertEqual(eng_fh.feed_health.get_state("INFY"), FEED_LIVE)
            with patch.object(eng_fh.feed_health, "attempt_recovery", return_value=FEED_STALE):
                eng_fh.on_live_tick(
                    "INFY",
                    {"ltp": 1180.0, "exchange_ts": "2026-12-03 11:35:30"},
                    t_ref,
                    now_mono=210.0,
                )
            self.assertEqual(eng_fh.feed_health.get_state("INFY"), FEED_STALE)

    def test_initialize_session_returns_true_on_success_and_false_on_daily_guard(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            eq_engine, "LOG_FILE", os.path.join(tmpdir, "eq_trades.csv")
        ):
            b = _DummyOrderBroker()
            eng = self._make_engine(tmpdir, b)
            ok = eng.initialize_session(
                pdh_pdl_override={"RELIANCE": {"pdh": 1030.0, "pdl": 1000.0}},
                now_dt=_ts(9, 58),
                hydrate_history=False,
            )
            self.assertIs(ok, True)
            self.assertEqual(eng.phase, EnginePhase.STRUCTURE_OBSERVE)

            # Safety guard: max_trades reached returns False and transitions to DAILY_HALT
            eng.trades_today = eng.max_trades
            eng.save_state(now_dt=_ts(9, 59))
            eng_cap = self._make_engine(tmpdir, b)
            ok_cap = eng_cap.initialize_session(now_dt=_ts(10, 0), hydrate_history=False)
            self.assertIs(ok_cap, False)
            self.assertEqual(eng_cap.phase, EnginePhase.SESSION_HANDOVER)
            self.assertEqual(eng_cap.substate, EngineSubstate.DAILY_HALT)

            # Safety guard: daily_pnl <= max_daily_loss returns False and transitions to DAILY_HALT
            eng_loss = self._make_engine(tmpdir, b)
            eng_loss.trades_today = 0
            eng_loss.daily_pnl = eng.max_daily_loss
            ok_loss = eng_loss.initialize_session(now_dt=_ts(10, 2), hydrate_history=False)
            self.assertIs(ok_loss, False)
            self.assertEqual(eng_loss.phase, EnginePhase.SESSION_HANDOVER)
            self.assertEqual(eng_loss.substate, EngineSubstate.DAILY_HALT)


if __name__ == "__main__":
    unittest.main()
