from datetime import date, datetime, timedelta
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import broker_adapter
from engines.common.lifecycle import EnginePhase, EngineSubstate
from engines.liquidity_vwap.engine import LiquidityVWAPEngine, SharedBrokerBridge
from engines.liquidity_vwap.live_runner import (
    FeedHealthWatchdog,
    _process_live_tick_step,
)
from engines.liquidity_vwap.models import ActiveSweep, Candle, EngineConfig, EngineState, LiquidityLevel, LiquidityType


class _MockLiqLiveRootBroker:
    def __init__(self, *, mode="OPENALGO", ws_connected=True):
        self.mode = mode
        self.ws_connected = ws_connected
        self.rate_limited = False
        self.ws_quotes = {}
        self.ws_tick_ts = {}
        self.ws_ages = {}
        self.rest_quotes = {}
        self.orderbook_rows = []
        self.positions_rows = []
        self.placed_orders = []
        self.cancelled_orders = []
        self.resub_calls = 0
        self.client = self  # satisfies client presence check for exit verification

    def is_rate_limited(self):
        return self.rate_limited

    def ensure_subscribed(self, symbol, exchange):
        return True

    def resubscribe_quote(self, symbol, exchange, cooldown_sec=30.0):
        self.resub_calls += 1
        return True

    def _try_ws_quote(self, symbol, exchange):
        q = self.ws_quotes.get((symbol, exchange))
        return dict(q) if isinstance(q, dict) else None

    def get_ws_last_tick_ts(self, symbol, exchange):
        return self.ws_tick_ts.get((symbol, exchange))

    def get_ws_tick_age(self, symbol, exchange, now_mono=None):
        return self.ws_ages.get((symbol, exchange), 0.0)

    def get_quote(self, symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=False):
        q = self.rest_quotes.get((symbol, exchange)) or self.ws_quotes.get((symbol, exchange))
        if isinstance(q, dict):
            if for_order_entry and q.get("stale_cache"):
                return None
            return dict(q)
        return None

    def get_multiquotes(self, symbols, exchange):
        return {
            s: self.rest_quotes.get((s, exchange), {})
            for s in symbols
            if (s, exchange) in self.rest_quotes
        }

    def fetch_intraday_history(self, symbol, exchange, interval, start_date, end_date):
        return []

    def place_market_order(self, symbol, exchange, action, qty, strategy="", ltp=None):
        oid = f"ORD-{len(self.placed_orders) + 1}"
        self.placed_orders.append(
            {
                "orderid": oid,
                "symbol": symbol,
                "exchange": exchange,
                "action": action,
                "qty": qty,
                "ltp": ltp,
            }
        )
        if getattr(self, "auto_partial_next_entry", None):
            spec = self.auto_partial_next_entry
            self.auto_partial_next_entry = None
            filled_q = int(spec.get("filled_quantity", qty))
            avg_p = float(spec.get("average_price", float(ltp or 0.0)))
            self.orderbook_rows.append(
                {
                    "orderid": oid,
                    "symbol": symbol,
                    "exchange": exchange,
                    "action": action,
                    "order_status": spec.get("order_status", "partial"),
                    "filled_quantity": filled_q,
                    "average_price": avg_p,
                }
            )
            if action == "BUY" and filled_q > 0 and isinstance(self.positions_rows, list):
                self.positions_rows = [r for r in self.positions_rows if r.get("symbol") != symbol]
                self.positions_rows.append(
                    {"symbol": symbol, "exchange": exchange, "quantity": filled_q, "average_price": avg_p}
                )
        elif action == "BUY" and isinstance(self.positions_rows, list):
            self.positions_rows = [r for r in self.positions_rows if r.get("symbol") != symbol]
            self.positions_rows.append(
                {"symbol": symbol, "exchange": exchange, "quantity": qty, "average_price": float(ltp or 0.0)}
            )
        return {"status": "success", "orderid": oid, "fill_price": float(ltp or 0.0)}

    def cancel_order(self, orderid, strategy=""):
        self.cancelled_orders.append(orderid)
        return {"status": "success", "orderid": orderid}

    def get_orderbook(self):
        return list(self.orderbook_rows) if self.orderbook_rows is not None else None

    def get_positions(self):
        return list(self.positions_rows) if self.positions_rows is not None else None

    def orderbook(self):
        return {"status": "success", "data": list(self.orderbook_rows)}

    def positionbook(self):
        return {"status": "success", "data": list(self.positions_rows)}

    def shutdown(self):
        return None


def _build_offline_engine(log_path, state_path, sim_option_vwap=65.0):
    cfg = EngineConfig(
        paper_mode=True,
        telemetry_mode_tag="PAPER",
        telemetry_log_path=log_path,
        state_path=state_path,
    )
    broker = SharedBrokerBridge(cfg, offline_sim=True)
    broker.sim_option_vwap = sim_option_vwap
    eng = LiquidityVWAPEngine(cfg=cfg, broker=broker, index_name="NIFTY", expiry_str="08DEC26")
    eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
    eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
    return eng, broker


class TestLiqVwapPhase2Acceptance(unittest.TestCase):
    def setUp(self):
        self._tmp_log = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        self._tmp_log.close()
        self._tmp_state = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self._tmp_state.close()

    def tearDown(self):
        for p in (self._tmp_log.name, self._tmp_state.name):
            if os.path.isfile(p):
                os.remove(p)

    def _read_events(self):
        with open(self._tmp_log.name, "r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_canonical_9_to_7_mapping_ist_and_provisional_55_charges(self):
        eng, _ = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        eng.state = EngineState.IDLE
        self.assertEqual(eng._to_canonical_lifecycle(), (EnginePhase.PRE_MARKET_INIT, None))
        eng.state = EngineState.PRE_MARKET_LEVELS_SET
        self.assertEqual(eng._to_canonical_lifecycle(), (EnginePhase.PRE_MARKET_INIT, None))
        eng.state = EngineState.OPENING_COOLDOWN
        self.assertEqual(eng._to_canonical_lifecycle(), (EnginePhase.STRUCTURE_OBSERVE, None))
        eng.state = EngineState.SCANNING_LIQUIDITY
        self.assertEqual(
            eng._to_canonical_lifecycle(ts=datetime(2026, 12, 2, 12, 0)),
            (EnginePhase.STRUCTURE_OBSERVE, None),
        )
        self.assertEqual(
            eng._to_canonical_lifecycle(ts=datetime(2026, 12, 2, 10, 0)),
            (EnginePhase.HUNTING_SETUP, None),
        )
        eng.state = EngineState.SWEEP_DETECTED
        self.assertEqual(
            eng._to_canonical_lifecycle(), (EnginePhase.SETUP_ARMED, EngineSubstate.AWAITING_RECLAIM)
        )
        eng.state = EngineState.AWAITING_1M_CONFIRMATION
        self.assertEqual(
            eng._to_canonical_lifecycle(), (EnginePhase.SETUP_ARMED, EngineSubstate.AWAITING_RECLAIM)
        )
        eng.state = EngineState.IN_POSITION
        self.assertEqual(
            eng._to_canonical_lifecycle(), (EnginePhase.IN_POSITION, EngineSubstate.INITIAL_SL)
        )
        eng.state = EngineState.BREAKEVEN_ARMED
        self.assertEqual(
            eng._to_canonical_lifecycle(), (EnginePhase.IN_POSITION, EngineSubstate.BREAKEVEN)
        )
        eng.state = EngineState.DAILY_HALT
        eng._daily_halt_reason = "CIRCUIT_BREAKER"
        self.assertEqual(
            eng._to_canonical_lifecycle(), (EnginePhase.SESSION_HANDOVER, EngineSubstate.DAILY_HALT)
        )
        eng._daily_halt_reason = "SESSION_END"
        self.assertEqual(eng._to_canonical_lifecycle(), (EnginePhase.SESSION_HANDOVER, None))

        # Trigger PDL sweep -> reclaim -> CE entry -> +3R target hit and verify provisional Rs 55 charges + IST
        eng.state = EngineState.SCANNING_LIQUIDITY
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0), sim_option_ltp=75.0)
        self.assertIsNotNone(eng.position)
        # Entry=75, idx_risk=(25484 - (25470-3))=17, opt_risk=8.5 -> Target=75 + 25.5 = 100.5
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 33), 25484, 25540, 25483, 25535, 0.0), sim_option_ltp=105.0)
        self.assertIsNone(eng.position)
        self.assertEqual(len(eng.closed_positions), 1)
        pos = eng.closed_positions[0]
        self.assertEqual(pos.gross_pnl, 1950.0)
        self.assertEqual(pos.charges, 55.0)
        self.assertEqual(pos.realized_pnl, 1895.0)
        events = self._read_events()
        self.assertTrue(all("+05:30" in e["ts"] and e["engine"] == "liquidity_vwap" for e in events))
        closed_evt = [e for e in events if e["event"] == "POSITION_CLOSED"][-1]
        self.assertEqual(closed_evt["pnl_net"], 1895.0)

    def test_1515_hard_squareoff_never_skipped_when_bar_unfinalized_or_spot_zero(self):
        eng, broker = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0), sim_option_ltp=75.0)
        self.assertIsNotNone(eng.position)
        broker.sim_strike_quotes[eng.position.option_symbol] = 79.0

        wd = FeedHealthWatchdog()
        unfinalized_1514 = Candle(datetime(2026, 12, 2, 15, 14), 25500, 25505, 25495, 25502, 0.0)
        _, should_break, _ = _process_live_tick_step(
            engine=eng,
            bridge=broker,
            watchdog=wd,
            cfg=eng.cfg,
            idx="NIFTY",
            spot_symbol="NIFTY",
            spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 15, 15, 2),
            current_bar=unfinalized_1514,
        )
        self.assertTrue(should_break)
        self.assertIsNone(eng.position)
        self.assertEqual(eng.state, EngineState.DAILY_HALT)
        self.assertEqual(eng.closed_positions[-1].exit_reason, "HARD_SQUAREOFF_1515")

    def test_spot_feed_drop_keeps_option_sl_active_and_emergency_exit_avoids_entry_fallback(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=True)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))

        opt_sym = "NIFTY08DEC2625500CE"
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "valid_depth": True}
        rb.ws_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "valid_depth": True}
        bridge.sim_option_candles[opt_sym] = [
            {"timestamp": "2026-12-02 09:30:00", "open": 62, "high": 66, "low": 61, "close": 65, "volume": 10000},
            {"timestamp": "2026-12-02 09:31:00", "open": 65, "high": 76, "low": 64, "close": 75, "volume": 20000},
        ]
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        rb.orderbook_rows = [{"orderid": "ORD-1", "symbol": opt_sym, "order_status": "complete", "filled_quantity": 65, "average_price": 75.0}]
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0))
        self.assertIsNotNone(eng.position)
        sl_px = eng.position.option_sl

        # Spot feed drops (ws_quotes missing), but option feed drops to SL -> MUST still exit on SL!
        wd = FeedHealthWatchdog()
        wd.mark_initialized("NIFTY", "NSE_INDEX", now_mono=100.0)
        rb.ws_quotes[(opt_sym, "NFO")] = {"ltp": sl_px - 1.0, "valid_depth": True}
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": sl_px - 1.0, "valid_depth": True}
        rb.positions_rows = []  # flat after exit order completes
        rb.orderbook_rows = [
            {"orderid": "ORD-1", "symbol": opt_sym, "order_status": "complete", "filled_quantity": 65, "average_price": 75.0},
            {"orderid": "ORD-2", "symbol": opt_sym, "order_status": "complete", "filled_quantity": 65, "average_price": sl_px - 1.0},
        ]
        _process_live_tick_step(
            engine=eng,
            bridge=bridge,
            watchdog=wd,
            cfg=cfg,
            idx="NIFTY",
            spot_symbol="NIFTY",
            spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 9, 33, 5),
            current_bar=None,
        )
        self.assertIsNone(eng.position)
        self.assertEqual(eng.closed_positions[-1].exit_reason, "FULL_STOP_LOSS")

        # Test emergency exit when option quote is stale_cache -> uses recent (<=3s) LTP, never stale (>3s) or entry
        eng.position = eng.closed_positions.pop()
        eng.position.exit_time = None
        eng.position.option_exit = None
        eng.position.exit_reason = None
        eng.state = EngineState.IN_POSITION
        rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": 65, "average_price": 75.0}]
        eng._record_valid_option_quote(69.0, datetime(2026, 12, 2, 9, 33, 58))
        rb.ws_quotes[(opt_sym, "NFO")] = {"ltp": 999.0, "stale_cache": True}
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 999.0, "stale_cache": True}
        orig_place = rb.place_market_order
        def complete_sell_and_flatten(sym, exch, act, q_val, strategy="", ltp=None):
            res = orig_place(sym, exch, act, q_val, strategy=strategy, ltp=ltp)
            if act == "SELL":
                rb.positions_rows = []
                rb.orderbook_rows.append({"orderid": res["orderid"], "symbol": sym, "exchange": exch, "action": "SELL", "order_status": "complete", "filled_quantity": q_val, "average_price": float(ltp or 68.0)})
            return res
        rb.place_market_order = complete_sell_and_flatten
        eng._exit_position(reason="FORCED_STALE_EXIT", exit_ts=datetime(2026, 12, 2, 9, 34))
        self.assertIsNone(eng.position)
        self.assertEqual(rb.placed_orders[-1]["ltp"], 69.0)  # used fresh <=3s LTP, never option_entry (75.0)
        events = self._read_events()
        self.assertTrue(any(e["event"] == "EMERGENCY_EXIT_FALLBACK_LTP" for e in events))

        # Now test >3.0s old quote timestamp -> rejects stale fallback and sends unpriced EMERGENCY_MARKET_EXIT
        eng.position = eng.closed_positions.pop()
        eng.position.exit_time = None
        eng.position.option_exit = None
        eng.position.exit_reason = None
        eng.position.exited_qty_accrued = 0
        eng.position.realized_gross_accrued = 0.0
        eng.position.accounted_exit_fills = {}
        eng.state = EngineState.IN_POSITION
        rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": 65, "average_price": 75.0}]
        eng._record_valid_option_quote(69.0, datetime(2026, 12, 2, 9, 33, 50))
        eng._exit_position(reason="FORCED_OLD_QUOTE_EXIT", exit_ts=datetime(2026, 12, 2, 9, 34))
        rb.place_market_order = orig_place
        self.assertIsNone(eng.position)
        self.assertIsNone(rb.placed_orders[-1]["ltp"])
        events = self._read_events()
        self.assertTrue(any(e["event"] == "EMERGENCY_MARKET_EXIT" for e in events))

    def test_protective_exit_verification_pending_partial_fill_and_duplicate_guard(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))

        opt_sym = "NIFTY08DEC2625500CE"
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "valid_depth": True}
        bridge.sim_option_candles[opt_sym] = [
            {"timestamp": "2026-12-02 09:30:00", "open": 62, "high": 66, "low": 61, "close": 65, "volume": 10000},
            {"timestamp": "2026-12-02 09:31:00", "open": 65, "high": 76, "low": 64, "close": 75, "volume": 20000},
        ]

        # Partial fill (30 of 65 filled while still open -> cancels remainder and opens qty=30)
        rb.auto_partial_next_entry = {"order_status": "partial", "filled_quantity": 30, "average_price": 75.5}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0))
        self.assertIsNotNone(eng.position)
        self.assertEqual(eng.position.qty, 30)
        self.assertEqual(rb.cancelled_orders, ["ORD-1"])

        # Protective exit fails verification initially (broker positionbook still has netqty=30) -> EXIT_VERIFICATION_PENDING
        rb.orderbook_rows.append({"orderid": "ORD-2", "symbol": opt_sym, "order_status": "complete", "filled_quantity": 30, "average_price": 62.0})
        rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": 30}]
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 62.0, "valid_depth": True}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 33), 25484, 25485, 25478, 25479, 0.0))
        self.assertIsNotNone(eng.position)
        self.assertTrue(eng.position.exit_verification_pending)

        # Broker clears to netqty=0 on retry bar -> finalizes closed position
        rb.positions_rows = []
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 34), 25479, 25485, 25478, 25482, 0.0))
        self.assertIsNone(eng.position)
        self.assertEqual(len(eng.closed_positions), 1)

        # Duplicate order guard: existing open BUY blocks second order
        rb.orderbook_rows = [{"orderid": "ORD-OPEN", "symbol": opt_sym, "exchange": "NFO", "action": "BUY", "order_status": "open"}]
        orders_before = len(rb.placed_orders)
        resp_dup = bridge.place_entry_order(opt_sym, "NFO", 65, 75.0)
        self.assertEqual(resp_dup["status"], "duplicate_blocked")
        self.assertEqual(len(rb.placed_orders), orders_before)

    def test_restart_recovery_trade_counter_limit_and_orphan_adoption(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng1 = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng1.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng1.trade_counter = 3  # max_daily_trades reached in earlier process
        eng1.save_state(datetime(2026, 12, 2, 10, 0))

        # New process boots up cleanly -> reconcile_on_startup recovers trade_counter=3 and halts on next bar
        eng2 = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng2.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng2.reconcile_on_startup(datetime(2026, 12, 2, 10, 5))
        self.assertEqual(eng2.trade_counter, 3)
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 10, 6), 25490, 25492, 25470, 25474, 0.0))
        self.assertEqual(eng2.state, EngineState.DAILY_HALT)

        # Orphan broker position adoption when state has active_position=None
        os.remove(self._tmp_state.name)
        rb.positions_rows = [{"symbol": "NIFTY08DEC2625500PE", "exchange": "NFO", "quantity": 65, "average_price": 80.0}]
        eng3 = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng3.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng3.reconcile_on_startup(datetime(2026, 12, 2, 10, 10))
        self.assertIsNotNone(eng3.position)
        self.assertEqual(eng3.position.option_symbol, "NIFTY08DEC2625500PE")
        self.assertEqual(eng3.state, EngineState.IN_POSITION)

    def test_window_boundary_cleanup_max_sweep_guard_and_bars_count(self):
        eng, _ = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        # Sweep PDL at 11:29 -> expires cleanly at 11:30 boundary
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 11, 29), 25490, 25492, 25470, 25474, 0.0))
        self.assertEqual(eng.state, EngineState.AWAITING_1M_CONFIRMATION)
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 11, 31), 25474, 25478, 25472, 25475, 0.0))
        self.assertIsNone(eng.active_sweep)
        self.assertEqual(eng.state, EngineState.SCANNING_LIQUIDITY)
        evts = self._read_events()
        self.assertEqual(evts[-1]["event"], "SWEEP_EXPIRED")
        self.assertEqual(evts[-1]["reason"], "SESSION_WINDOW_CUTOFF")

        # Max sweep breach inside confirmation window invalidates setup
        eng2, _ = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25475, 25420, 25425, 0.0))  # 60 pts > 45 max_sweep
        self.assertIsNone(eng2.active_sweep)
        self.assertTrue(eng2.tracker.levels["PDL"].used)

        # Expiry logs exact bars=5 (no off-by-one 6)
        eng3, _ = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        eng3.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        for i in range(1, 7):
            eng3.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30 + i), 25474, 25478, 25472, 25475, 0.0))
        exp_evts = [e for e in self._read_events() if e["event"] == "SWEEP_EXPIRED"]
        self.assertEqual(exp_evts[-1]["bars"], 5)

    def test_t18_opposing_sweep_conflict_and_1330_mss_pruning(self):
        eng, _ = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        # Wide outside bar sweeping BOTH PDH (25620 -> 25632) and PDL (25480 -> 25468)
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 35), 25550, 25632, 25468, 25560, 0.0))
        self.assertIsNone(eng.active_sweep)
        self.assertIsNone(eng.position)
        self.assertTrue(eng.tracker.levels["PDH"].used)
        self.assertTrue(eng.tracker.levels["PDL"].used)
        conflict_evts = [e for e in self._read_events() if e["event"] == "CONFLICTING_SIGNALS_REJECT"]
        self.assertEqual(len(conflict_evts), 1)
        self.assertEqual(conflict_evts[0]["reject_reason"], "AMBIGUOUS_OPPOSING_SWEEPS")

        # 13:30 MSS pruning: Bullish displacement breaks FSH -> prunes pre-MSS FSH, preserves post-MSS FSL
        eng_bull, _ = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        eng_bull.tracker.levels["FSH_1100"] = eng_bull.tracker.levels["PDH"].__class__(
            level_id="FSH_1100", liq_type=LiquidityType.FRESH_SWING_HIGH, price=25540.0,
            created_at=datetime(2026, 12, 2, 11, 0), is_high=True
        )
        eng_bull.tracker.levels["FSL_1315"] = eng_bull.tracker.levels["PDL"].__class__(
            level_id="FSL_1315", liq_type=LiquidityType.FRESH_SWING_LOW, price=25530.0,
            created_at=datetime(2026, 12, 2, 13, 15), is_high=False
        )
        # At 12:30 close=25560 (>= 25540 * 1.0005 = 25552.77) confirms BULLISH MSS
        eng_bull.on_1m_bar(Candle(datetime(2026, 12, 2, 12, 30), 25535, 25562, 25534, 25560, 0.0))
        self.assertEqual(eng_bull.tracker.mss_direction, "BULLISH")
        eng_bull.on_1m_bar(Candle(datetime(2026, 12, 2, 13, 30), 25555, 25558, 25545, 25548, 0.0))
        self.assertTrue(eng_bull.tracker.levels["FSH_1100"].used)
        self.assertTrue(eng_bull.tracker.levels["FSH_1100"].mss_invalidated)
        self.assertFalse(eng_bull.tracker.levels["FSL_1315"].used)

        # Range rotation (no MSS) keeps all unconsumed levels active at 13:30
        eng_rng, _ = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        eng_rng.tracker.levels["FSH_1100"] = eng_rng.tracker.levels["PDH"].__class__(
            level_id="FSH_1100", liq_type=LiquidityType.FRESH_SWING_HIGH, price=25600.0,
            created_at=datetime(2026, 12, 2, 11, 0), is_high=True
        )
        eng_rng.tracker.levels["FSL_1110"] = eng_rng.tracker.levels["PDL"].__class__(
            level_id="FSL_1110", liq_type=LiquidityType.FRESH_SWING_LOW, price=25490.0,
            created_at=datetime(2026, 12, 2, 11, 10), is_high=False
        )
        eng_rng.on_1m_bar(Candle(datetime(2026, 12, 2, 13, 30), 25540, 25545, 25535, 25542, 0.0))
        self.assertIsNone(eng_rng.tracker.mss_direction)
        self.assertFalse(eng_rng.tracker.levels["FSH_1100"].used)
        self.assertFalse(eng_rng.tracker.levels["FSL_1110"].used)

    def test_calendar_rollover_on_explicit_expiry_map(self):
        cfg = EngineConfig(paper_mode=True, telemetry_log_path=self._tmp_log.name, state_path=self._tmp_state.name)
        bridge = SharedBrokerBridge(cfg, offline_sim=True)
        idx, exp, dte = bridge.select_active_index_and_expiry(
            expiry_map={"SENSEX": date(2027, 1, 7), "NIFTY": date(2027, 1, 5)},
            today=date(2027, 1, 2),
        )
        self.assertEqual(idx, "SENSEX")
        self.assertEqual(dte, 5)
        self.assertEqual(cfg.lot_sizes["SENSEX"], 25)

    def test_p0_1_1515_runner_lock_when_exit_fails_until_flat(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        opt_sym = "NIFTY08DEC2625500CE"
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "valid_depth": True}
        bridge.sim_option_candles[opt_sym] = [
            {"timestamp": "2026-12-02 09:30:00", "open": 62, "high": 66, "low": 61, "close": 65, "volume": 10000},
            {"timestamp": "2026-12-02 09:31:00", "open": 65, "high": 76, "low": 64, "close": 75, "volume": 20000},
        ]
        rb.auto_partial_next_entry = {"order_status": "complete", "filled_quantity": 65, "average_price": 75.0}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0))
        self.assertIsNotNone(eng.position)

        # Simulate broker failure on 15:15 exit order: runner must NOT break!
        orig_place = rb.place_market_order
        def fail_sell(sym, exch, action, qty, strategy="", ltp=None):
            if action == "SELL":
                return {"status": "error", "message": "broker down"}
            return orig_place(sym, exch, action, qty, strategy=strategy, ltp=ltp)

        wd = FeedHealthWatchdog()
        rb.place_market_order = fail_sell
        _, should_break_1, _ = _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 15, 15, 5), current_bar=None,
        )
        self.assertFalse(should_break_1)
        self.assertIsNotNone(eng.position)

        # Restore broker and flatten cleanly -> runner breaks only once flat
        rb.place_market_order = orig_place
        rb.positions_rows = []
        rb.orderbook_rows.append({"orderid": "ORD-2", "symbol": opt_sym, "order_status": "complete", "filled_quantity": 65, "average_price": 75.0})
        _, should_break_2, _ = _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 15, 15, 10), current_bar=None,
        )
        self.assertTrue(should_break_2)
        self.assertIsNone(eng.position)
        self.assertEqual(eng.state, EngineState.DAILY_HALT)

    def test_p0_2_verify_protective_exit_exception_handled_gracefully(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        opt_sym = "NIFTY08DEC2625500CE"
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "valid_depth": True}
        bridge.sim_option_candles[opt_sym] = [
            {"timestamp": "2026-12-02 09:30:00", "open": 62, "high": 66, "low": 61, "close": 65, "volume": 10000},
            {"timestamp": "2026-12-02 09:31:00", "open": 65, "high": 76, "low": 64, "close": 75, "volume": 20000},
        ]
        rb.auto_partial_next_entry = {"order_status": "complete", "filled_quantity": 65, "average_price": 75.0}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0))

        with patch("engines.liquidity_vwap.engine._verify_protective_exit", side_effect=RuntimeError("verify boom")):
            eng._exit_position(reason="MANUAL_EXIT", exit_ts=datetime(2026, 12, 2, 9, 35))
        self.assertIsNotNone(eng.position)
        self.assertTrue(eng.position.exit_verification_pending)
        evts = [e for e in self._read_events() if e["event"] == "EXIT_VERIFICATION_PENDING"]
        self.assertEqual(len(evts), 1)
        self.assertIn("verify_exception", evts[0]["reject_reason"])

    def test_p0_3_partial_exit_residual_qty_and_duplicate_sell_blocked(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        opt_sym = "NIFTY08DEC2625500CE"
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "valid_depth": True}
        bridge.sim_option_candles[opt_sym] = [
            {"timestamp": "2026-12-02 09:30:00", "open": 62, "high": 66, "low": 61, "close": 65, "volume": 10000},
            {"timestamp": "2026-12-02 09:31:00", "open": 65, "high": 76, "low": 64, "close": 75, "volume": 20000},
        ]
        rb.auto_partial_next_entry = {"order_status": "complete", "filled_quantity": 65, "average_price": 75.0}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0))

        # Partial exit: 40 sold, 25 remaining with open residual SELL order -> updates pos.qty=25 and skips duplicate SELL
        rb.orderbook_rows.append({"orderid": "ORD-2", "symbol": opt_sym, "exchange": "NFO", "action": "SELL", "order_status": "partial", "filled_quantity": 40, "average_price": 62.0})
        rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": 25}]
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 62.0, "valid_depth": True}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 33), 25484, 25485, 25478, 25479, 0.0))
        self.assertIsNotNone(eng.position)
        self.assertEqual(eng.position.qty, 25)
        self.assertTrue(eng.position.exit_verification_pending)

        sell_count_before = sum(1 for o in rb.placed_orders if o["action"] == "SELL")
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 34), 25479, 25485, 25478, 25480, 0.0))
        sell_count_after = sum(1 for o in rb.placed_orders if o["action"] == "SELL")
        self.assertEqual(sell_count_before, sell_count_after)

        # Residual order fills -> flat -> closes cleanly
        rb.positions_rows = []
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 35), 25480, 25485, 25478, 25481, 0.0))
        self.assertIsNone(eng.position)

    def test_p0_4_and_p1_3_multiple_orphan_positions_and_persisted_halt_restore(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        rb.positions_rows = [
            {"symbol": "NIFTY08DEC2625500PE", "exchange": "NFO", "quantity": 65, "average_price": 80.0},
            {"symbol": "NIFTY08DEC2625600CE", "exchange": "NFO", "quantity": 65, "average_price": 75.0},
        ]
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng.reconcile_on_startup(datetime(2026, 12, 2, 10, 0))
        self.assertIsNotNone(eng.position)
        self.assertEqual(eng.state, EngineState.RECOVERY_REQUIRED)
        self.assertEqual(len(eng.recovered_positions), 2)
        self.assertEqual(eng._daily_halt_reason, "MULTIPLE_ORPHAN_POSITIONS")
        self.assertTrue(any(e["event"] == "RESTART_MULTIPLE_POSITIONS" for e in self._read_events()))

        # Persisted DAILY_HALT state (when flat on subsequent restart) is restored cleanly
        eng.recovered_positions.clear()
        eng.position = None
        eng.state = EngineState.DAILY_HALT
        eng.save_state(datetime(2026, 12, 2, 10, 2))
        rb.positions_rows = []
        eng2 = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng2.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng2.reconcile_on_startup(datetime(2026, 12, 2, 10, 5))
        self.assertEqual(eng2.state, EngineState.DAILY_HALT)
        self.assertEqual(eng2._daily_halt_reason, "MULTIPLE_ORPHAN_POSITIONS")

    def test_p0_5_unknown_orderbook_triggers_entry_reconciliation_failed_halt(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        opt_sym = "NIFTY08DEC2625500CE"
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "valid_depth": True}
        bridge.sim_option_candles[opt_sym] = [
            {"timestamp": "2026-12-02 09:30:00", "open": 62, "high": 66, "low": 61, "close": 65, "volume": 10000},
            {"timestamp": "2026-12-02 09:31:00", "open": 65, "high": 76, "low": 64, "close": 75, "volume": 20000},
        ]
        # Broker returns orderbook=None (e.g. 429) -> UNKNOWN -> never assume filled, halt safely
        rb.orderbook_rows = None
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0))
        self.assertIsNone(eng.position)
        self.assertEqual(eng.state, EngineState.DAILY_HALT)
        self.assertEqual(eng._daily_halt_reason, "ENTRY_RECONCILIATION_FAILED")
        self.assertTrue(any(e["event"] == "ENTRY_RECONCILIATION_FAILED" for e in self._read_events()))

    def test_p1_2_spot_outage_unavailable_warning_and_180s_emergency_exit(self):
        eng, broker = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0), sim_option_ltp=75.0)
        self.assertIsNotNone(eng.position)
        broker.sim_strike_quotes[eng.position.option_symbol] = 76.0

        # Spot missing at 09:33:00 -> emits INDEX_PROTECTION_UNAVAILABLE, stays open
        eng.check_open_position_tick(datetime(2026, 12, 2, 9, 33, 0), spot_ltp=None, sim_option_ltp=76.0)
        self.assertIsNotNone(eng.position)
        self.assertTrue(any(e["event"] == "INDEX_PROTECTION_UNAVAILABLE" for e in self._read_events()))

        # Spot outage exceeds 180s at 09:36:05 -> triggers SPOT_OUTAGE_EMERGENCY_EXIT
        eng.check_open_position_tick(datetime(2026, 12, 2, 9, 36, 5), spot_ltp=None, sim_option_ltp=76.0)
        self.assertIsNone(eng.position)
        self.assertEqual(eng.closed_positions[-1].exit_reason, "SPOT_OUTAGE_EMERGENCY_EXIT")

    def test_p1_4_wall_clock_sweep_expiry_at_1130_without_candles(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=True)
        cfg = EngineConfig(
            paper_mode=True,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 11, 29), 25490, 25492, 25470, 25474, 0.0))
        self.assertIsNotNone(eng.active_sweep)

        wd = FeedHealthWatchdog()
        wd.mark_initialized("NIFTY", "NSE_INDEX", now_mono=100.0)
        # No new 11:30 candle AND spot feed paused -> wall-clock 11:30:00 immediately expires sweep!
        _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=eng.cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 11, 30, 0), current_bar=None,
        )
        self.assertIsNone(eng.active_sweep)
        self.assertEqual(eng.state, EngineState.SCANNING_LIQUIDITY)
        self.assertEqual(self._read_events()[-1]["event"], "SWEEP_EXPIRED")

    def test_p2_1_candles_1m_history_and_auxiliary_sets_bounded_at_500(self):
        eng, _ = _build_offline_engine(self._tmp_log.name, self._tmp_state.name)
        base = datetime(2026, 12, 2, 9, 30)
        for i in range(620):
            ts_i = base + timedelta(minutes=i)
            eng.tracker.levels[f"FSH_{i}"] = LiquidityLevel(
                level_id=f"FSH_{i}",
                liq_type=LiquidityType.FRESH_SWING_HIGH,
                price=25600.0 + i,
                created_at=ts_i,
                is_high=True,
                used=(i < 550),
            )
            eng.tracker._fsh_consec_above[f"FSH_{i}"] = 1
            eng.tracker._mss_broken_levels.add(f"FSH_{i}")
            eng.tracker.on_1m_candle(
                Candle(ts_i, 25500, 25505, 25495, 25502, 0.0),
                allow_fresh_marking=False,
            )
        self.assertLessEqual(len(eng.tracker.candles_1m), 500)
        self.assertLessEqual(len(eng.tracker.levels), 500)
        self.assertLessEqual(len(eng.tracker._fsh_consec_above), 500)
        self.assertLessEqual(len(eng.tracker._mss_broken_levels), 500)

    def _setup_live_open_position(self, rb, qty=65, entry_px=75.0):
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        opt_sym = "NIFTY08DEC2625500CE"
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": entry_px, "valid_depth": True}
        bridge.sim_option_candles[opt_sym] = [
            {"timestamp": "2026-12-02 09:30:00", "open": 62, "high": 66, "low": 61, "close": 65, "volume": 10000},
            {"timestamp": "2026-12-02 09:31:00", "open": 65, "high": 76, "low": 64, "close": entry_px, "volume": 20000},
        ]
        rb.auto_partial_next_entry = {"order_status": "complete", "filled_quantity": qty, "average_price": entry_px}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 29), 25500, 25510, 25490, 25500, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 30), 25490, 25492, 25470, 25474, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 31), 25474, 25478, 25471, 25473, 0.0))
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 32), 25473, 25486, 25472, 25484, 0.0))
        return eng, bridge, cfg, opt_sym

    def test_fi_1_lost_sell_network_response_accepted_by_broker_zero_duplicate_sells(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        eng, bridge, cfg, opt_sym = self._setup_live_open_position(rb, qty=65, entry_px=75.0)
        self.assertIsNotNone(eng.position)

        # Broker accepts & fills SELL @ 68.0, then network response raises TimeoutError
        def drop_net_after_accept(sym, exch, act, qty, strategy="", ltp=None):
            if act == "SELL":
                rb.placed_orders.append({"orderid": "ORD-SELL-LOST", "symbol": sym, "exchange": exch, "action": "SELL", "qty": qty, "ltp": ltp})
                rb.orderbook_rows.append({"orderid": "ORD-SELL-LOST", "symbol": sym, "exchange": exch, "action": "SELL", "order_status": "complete", "filled_quantity": qty, "average_price": 68.0})
                rb.positions_rows = []
                raise TimeoutError("HTTP response timed out after broker accepted order")
            return {"status": "success", "orderid": "X", "fill_price": float(ltp or 0.0)}

        rb.place_market_order = drop_net_after_accept
        eng._exit_position(reason="FULL_STOP_LOSS", exit_ts=datetime(2026, 12, 2, 9, 33))
        self.assertEqual(eng.state, EngineState.EXIT_SUBMISSION_UNKNOWN)
        self.assertIsNotNone(eng.position)
        self.assertTrue(eng.position.exit_submission_unknown)

        # Next tick/bar reconciles against broker orderbook + positions without placing ANY second SELL!
        sell_attempts_before = sum(1 for o in rb.placed_orders if o["action"] == "SELL")
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 34), 25480, 25485, 25475, 25478, 0.0))
        sell_attempts_after = sum(1 for o in rb.placed_orders if o["action"] == "SELL")
        self.assertEqual(sell_attempts_before, sell_attempts_after)
        self.assertIsNone(eng.position)
        self.assertEqual(eng.closed_positions[-1].option_exit, 68.0)
        self.assertEqual(eng.closed_positions[-1].realized_pnl, round((68.0 - 75.0) * 65 - 55.0, 2))

    def test_fi_2_repeated_eod_polling_after_ambiguous_sell_with_open_broker_sell(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        eng, bridge, cfg, opt_sym = self._setup_live_open_position(rb, qty=65, entry_px=75.0)
        wd = FeedHealthWatchdog()

        # Ambiguous EOD SELL: broker accepted SELL as 'open' working order, network response dropped
        def drop_with_open_sell(sym, exch, act, qty, strategy="", ltp=None):
            if act == "SELL":
                rb.placed_orders.append({"orderid": "ORD-EOD-OPEN", "symbol": sym, "exchange": exch, "action": "SELL", "qty": qty, "ltp": ltp})
                rb.orderbook_rows.append({"orderid": "ORD-EOD-OPEN", "symbol": sym, "exchange": exch, "action": "SELL", "order_status": "open", "filled_quantity": 0, "average_price": 0.0})
                raise ConnectionError("connection reset by peer")
            return {"status": "success", "orderid": "X", "fill_price": float(ltp or 0.0)}

        rb.place_market_order = drop_with_open_sell
        _, b1, _ = _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 15, 15, 0), current_bar=None,
        )
        self.assertFalse(b1)
        self.assertEqual(eng.state, EngineState.EXIT_SUBMISSION_UNKNOWN)

        # Second EOD poll while SELL is still open -> ZERO duplicate SELLs, runner remains locked
        _, b2, _ = _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 15, 15, 5), current_bar=None,
        )
        self.assertFalse(b2)
        self.assertEqual(sum(1 for o in rb.placed_orders if o["action"] == "SELL"), 1)

        # Broker fills the resting SELL order -> third EOD poll confirms flat and terminates cleanly
        rb.orderbook_rows[-1]["order_status"] = "complete"
        rb.orderbook_rows[-1]["filled_quantity"] = 65
        rb.orderbook_rows[-1]["average_price"] = 79.0
        rb.positions_rows = []
        _, b3, _ = _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 15, 15, 10), current_bar=None,
        )
        self.assertTrue(b3)
        self.assertFalse(eng.has_unresolved_exposure)
        self.assertEqual(eng.state, EngineState.DAILY_HALT)
        self.assertEqual(eng.closed_positions[-1].realized_pnl, round((79.0 - 75.0) * 65 - 55.0, 2))

    def test_fi_3_multiple_orphan_positions_recovery_required_with_runner_continuation(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        rb.positions_rows = [
            {"symbol": "NIFTY08DEC2625500PE", "exchange": "NFO", "quantity": 65, "average_price": 80.0},
            {"symbol": "NIFTY08DEC2625600CE", "exchange": "NFO", "quantity": 65, "average_price": 75.0},
        ]
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng.reconcile_on_startup(datetime(2026, 12, 2, 10, 0))
        self.assertEqual(eng.state, EngineState.RECOVERY_REQUIRED)
        self.assertEqual(len(eng.recovered_positions), 2)
        self.assertTrue(eng.has_unresolved_exposure)

        # New PDL sweep bar must NEVER trigger a new entry while in RECOVERY_REQUIRED
        rb.rest_quotes[("NIFTY08DEC2625500PE", "NFO")] = {"ltp": 81.0, "valid_depth": True}
        rb.rest_quotes[("NIFTY08DEC2625600CE", "NFO")] = {"ltp": 76.0, "valid_depth": True}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 10, 1), 25490, 25492, 25470, 25474, 0.0))
        self.assertIsNone(eng.active_sweep)
        self.assertEqual(len(rb.placed_orders), 0)

        # At 15:15: first position flattens, second stays open -> runner stays alive; then second flattens -> DAILY_HALT
        wd = FeedHealthWatchdog()
        orig_place = rb.place_market_order
        def selective_exit(sym, exch, act, q_val, strategy="", ltp=None):
            res = orig_place(sym, exch, act, q_val, strategy=strategy, ltp=ltp)
            if sym == "NIFTY08DEC2625500PE":
                rb.positions_rows = [r for r in rb.positions_rows if r["symbol"] != sym]
                rb.orderbook_rows.append({"orderid": res["orderid"], "symbol": sym, "exchange": exch, "action": act, "order_status": "complete", "filled_quantity": q_val, "average_price": 81.0})
            else:
                rb.orderbook_rows.append({"orderid": res["orderid"], "symbol": sym, "exchange": exch, "action": act, "order_status": "open", "filled_quantity": 0, "average_price": 0.0})
            return res

        rb.place_market_order = selective_exit
        _, should_break_1, _ = _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 15, 15, 0), current_bar=None,
        )
        self.assertFalse(should_break_1)
        self.assertEqual(len(eng.recovered_positions), 1)
        self.assertEqual(eng.state, EngineState.RECOVERY_REQUIRED)

        # Second position fills -> runner breaks cleanly into DAILY_HALT
        rb.orderbook_rows[-1]["order_status"] = "complete"
        rb.orderbook_rows[-1]["filled_quantity"] = 65
        rb.orderbook_rows[-1]["average_price"] = 76.0
        rb.positions_rows = []
        _, should_break_2, _ = _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 15, 15, 5), current_bar=None,
        )
        self.assertTrue(should_break_2)
        self.assertFalse(eng.has_unresolved_exposure)
        self.assertEqual(eng.state, EngineState.DAILY_HALT)

    def test_fi_4_negative_signed_broker_net_quantity_detected_and_covered_with_buy(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg = EngineConfig(
            paper_mode=False,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        opt_sym = "NIFTY08DEC2625500CE"
        rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": -65, "average_price": 80.0}]
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng.reconcile_on_startup(datetime(2026, 12, 2, 10, 0))
        self.assertEqual(eng.state, EngineState.RECOVERY_REQUIRED)
        self.assertIsNotNone(eng.position)
        self.assertEqual(eng.position.side, "SHORT")
        self.assertEqual(eng.position.qty, 65)
        self.assertTrue(any(e["event"] == "RESTART_NEGATIVE_QTY_DETECTED" for e in self._read_events()))

        # Covering short position at EOD MUST send action="BUY", NEVER "SELL"
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 70.0, "valid_depth": True}
        orig_place = rb.place_market_order
        def cover_short(sym, exch, act, q_val, strategy="", ltp=None):
            res = orig_place(sym, exch, act, q_val, strategy=strategy, ltp=ltp)
            rb.positions_rows = []
            rb.orderbook_rows.append({"orderid": res["orderid"], "symbol": sym, "exchange": exch, "action": act, "order_status": "complete", "filled_quantity": q_val, "average_price": 70.0})
            return res
        rb.place_market_order = cover_short
        eng.force_squareoff_eod(datetime(2026, 12, 2, 15, 15))
        self.assertEqual(rb.placed_orders[-1]["action"], "BUY")
        self.assertEqual(eng.closed_positions[-1].realized_pnl, round((80.0 - 70.0) * 65 - 55.0, 2))

    def test_fi_5_position_api_failure_never_treated_as_flat(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        eng, _, _, opt_sym = self._setup_live_open_position(rb, qty=65, entry_px=75.0)
        eng.position.exit_verification_pending = True
        rb.positions_rows = None  # API failure!
        eng._reconcile_exit_state(eng.position, None, now_dt=datetime(2026, 12, 2, 9, 34))
        self.assertIsNotNone(eng.position)
        self.assertEqual(len(eng.closed_positions), 0)
        self.assertTrue(any(e["event"] == "EXIT_RECONCILE_DEFERRED" for e in self._read_events()))

    def test_fi_6_fsh_fsl_morning_sweep_expires_at_1130_and_afternoon_preserved_until_1445(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=True)
        cfg = EngineConfig(
            paper_mode=True,
            telemetry_mode_tag="PAPER",
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
        )
        bridge = SharedBrokerBridge(cfg, root_broker=rb, offline_sim=False)
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng.active_sweep = ActiveSweep(
            level=LiquidityLevel("FSL_1115", LiquidityType.FRESH_SWING_LOW, 25510.0, datetime(2026, 12, 2, 11, 15), is_high=False),
            sweep_candle_time=datetime(2026, 12, 2, 11, 28),
            sweep_extreme=25500.0,
            session_window="MORNING",
        )
        wd = FeedHealthWatchdog()
        wd.mark_initialized("NIFTY", "NSE_INDEX", now_mono=100.0)
        _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 11, 30, 0), current_bar=None,
        )
        self.assertIsNone(eng.active_sweep)

        # Afternoon sweep stays alive at 14:40 and expires at 14:45
        eng.active_sweep = ActiveSweep(
            level=LiquidityLevel("FSL_1350", LiquidityType.FRESH_SWING_LOW, 25520.0, datetime(2026, 12, 2, 13, 50), is_high=False),
            sweep_candle_time=datetime(2026, 12, 2, 14, 38),
            sweep_extreme=25510.0,
            session_window="AFTERNOON",
        )
        _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 14, 40, 0), current_bar=None,
        )
        self.assertIsNotNone(eng.active_sweep)
        _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 14, 45, 0), current_bar=None,
        )
        self.assertIsNone(eng.active_sweep)

    def test_fi_7_quote_freshness_rejects_stale_missing_future_and_frozen_ws(self):
        # 1. Stale option quote with healthy spot feed logs QUOTE_WARN without corrupting spot/position
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=True)
        eng, bridge, cfg, opt_sym = self._setup_live_open_position(rb, qty=65, entry_px=75.0)
        rb.ws_quotes[("NIFTY", "NSE_INDEX")] = {"ltp": 25500.0, "valid_depth": True}
        rb.ws_quotes[(opt_sym, "NFO")] = {"ltp": 76.0, "stale_cache": True}
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 76.0, "stale_cache": True}
        wd = FeedHealthWatchdog()
        _process_live_tick_step(
            engine=eng, bridge=bridge, watchdog=wd, cfg=cfg,
            idx="NIFTY", spot_symbol="NIFTY", spot_exchange="NSE_INDEX",
            now=datetime(2026, 12, 2, 9, 35, 0), current_bar=None,
        )
        self.assertIsNotNone(eng.position)
        self.assertTrue(any(e["event"] == "QUOTE_WARN" for e in self._read_events()))

        # 2. Direct fetch_live_ltp(for_order_entry=True) timestamp freshness checks
        now_ref = datetime(2026, 12, 2, 10, 0, 0)
        rb_ts = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        cfg_strict = EngineConfig(
            paper_mode=False,
            telemetry_log_path=self._tmp_log.name,
            state_path=self._tmp_state.name,
            quote_cooldown_sec=0.0,
            require_quote_timestamp_for_entry=True,
        )
        bridge_strict = SharedBrokerBridge(cfg_strict, root_broker=rb_ts, offline_sim=False)
        # Stale timestamp (30s old)
        rb_ts.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "timestamp": "2026-12-02 09:59:30"}
        with self.assertRaises(ValueError):
            bridge_strict.fetch_live_ltp(opt_sym, "NFO", for_order_entry=True, now_dt=now_ref)
        # Future timestamp (20s ahead)
        rb_ts.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "timestamp": "2026-12-02 10:00:20"}
        with self.assertRaises(ValueError):
            bridge_strict.fetch_live_ltp(opt_sym, "NFO", for_order_entry=True, now_dt=now_ref)
        # Missing timestamp rejected when require_quote_timestamp_for_entry=True
        rb_ts.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0}
        with self.assertRaises(ValueError):
            bridge_strict.fetch_live_ltp(opt_sym, "NFO", for_order_entry=True, now_dt=now_ref)
        # Fresh timestamp (2s old) succeeds
        rb_ts.rest_quotes[(opt_sym, "NFO")] = {"ltp": 75.0, "timestamp": "2026-12-02 09:59:58"}
        self.assertEqual(bridge_strict.fetch_live_ltp(opt_sym, "NFO", for_order_entry=True, now_dt=now_ref), 75.0)

        # 3. Real BrokerAdapter frozen WebSocket feed rejected when for_order_entry=True
        ba = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
        ba.mode = "OPENALGO"
        ba.ws_connected = True
        ba.subscribed = {(opt_sym, "NFO")}
        ba._sub_lock = __import__("threading").Lock()
        ba._quote_lock = __import__("threading").Lock()
        ba._quote_cache = {}
        sig = ("10:00:00", None, 75.0, 1000.0)
        stale_mono = __import__("time").monotonic() - 25.0  # frozen for 25s (> 15s fresh threshold)
        ba._ws_quotes = {(opt_sym, "NFO"): (stale_mono, sig, {"ltp": 75.0, "timestamp": "10:00:00"})}
        ba._ws_last_valid_ts = {(opt_sym, "NFO"): stale_mono}
        class _FrozenWSClient:
            def get_quotes(self, symbol, exchange):
                return {"quote": {"NFO": {opt_sym: {"ltp": 75.0, "timestamp": "10:00:00", "volume": 1000.0}}}}
        ba.client = _FrozenWSClient()
        self.assertIsNone(ba.get_quote(opt_sym, "NFO", advance_sim=False, allow_rest=False, for_order_entry=True))

    def test_fi_8_and_fi_9_restart_with_partial_sell_pnl_and_custom_sl_target(self):
        rb = _MockLiqLiveRootBroker(mode="OPENALGO", ws_connected=False)
        eng, bridge, cfg, opt_sym = self._setup_live_open_position(rb, qty=65, entry_px=75.0)
        # Custom trailed SL & target different from default calculated levels
        eng.position.option_sl = 82.50
        eng.position.option_target = 119.00
        eng.position.breakeven_armed = True

        # Partial SELL: 40 sold @ 62.0 via ORD-SELL-1, 25 remaining open + resting ORD-SELL-2
        rb.orderbook_rows.append({"orderid": "ORD-SELL-1", "symbol": opt_sym, "exchange": "NFO", "action": "SELL", "order_status": "partial", "filled_quantity": 40, "average_price": 62.0})
        rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": 25, "average_price": 75.0}]
        rb.rest_quotes[(opt_sym, "NFO")] = {"ltp": 62.0, "valid_depth": True}
        eng.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 33), 25484, 25485, 25478, 25479, 0.0))
        self.assertEqual(eng.position.qty, 25)
        self.assertEqual(eng.position.realized_gross_accrued, -520.0)  # (62 - 75) * 40 = -520

        # Restart process cleanly from saved state -> verifies custom SL/target + partial fill P&L restored!
        eng2 = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng2.initialize_pre_market(pdh=25620.0, pdl=25480.0, ts=datetime(2026, 12, 2, 9, 5))
        eng2.reconcile_on_startup(datetime(2026, 12, 2, 9, 34))
        self.assertIsNotNone(eng2.position)
        self.assertEqual(eng2.position.option_sl, 82.50)
        self.assertEqual(eng2.position.option_target, 119.00)
        self.assertEqual(eng2.position.original_qty, 65)
        self.assertEqual(eng2.position.qty, 25)
        self.assertEqual(eng2.position.realized_gross_accrued, -520.0)

        # Residual 25 fills @ 60.0 -> total gross = -520 + (60-75)*25 = -895.0, net = -950.0
        rb.orderbook_rows.append({"orderid": "ORD-SELL-2", "symbol": opt_sym, "exchange": "NFO", "action": "SELL", "order_status": "complete", "filled_quantity": 25, "average_price": 60.0})
        rb.positions_rows = []
        eng2.on_1m_bar(Candle(datetime(2026, 12, 2, 9, 35), 25479, 25485, 25478, 25481, 0.0))
        self.assertIsNone(eng2.position)
        closed = eng2.closed_positions[-1]
        self.assertEqual(closed.gross_pnl, -895.0)
        self.assertEqual(closed.charges, 55.0)
        self.assertEqual(closed.realized_pnl, -950.0)
        self.assertEqual(eng2.daily_realized_pnl, -950.0)


if __name__ == "__main__":
    unittest.main()
