from contextlib import redirect_stdout
import datetime
import io
import os
import tempfile
import threading
import time
import unittest
from zoneinfo import ZoneInfo

import broker_adapter
from engines.common.feed_health import (
    FEED_DEAD,
    FEED_LIVE,
    FEED_RECOVERING,
    FEED_STALE,
    FeedHealthMachine,
)
from engines.equity_intraday.engine import Candle3m, EquitySweepEngine
from engines.liquidity_vwap.engine import LiquidityVWAPEngine, SharedBrokerBridge
from engines.liquidity_vwap.live_runner import FeedHealthWatchdog, _hydrate_today_1m_bars, _process_live_tick_step
from engines.liquidity_vwap.models import ActiveSweep, Candle, EngineConfig, EngineState, LiquidityLevel, LiquidityType, Position
from engines.options_momentum import engine as opts_engine

IST = ZoneInfo("Asia/Kolkata")


class _OutageAwareRootBroker:
    """Mock OpenAlgo-mode broker that can toggle full internet outage (WS + REST failure)."""

    def __init__(self):
        self.mode = "OPENALGO"
        self.ws_connected = True
        self.subscribed = set()
        self._sub_lock = threading.Lock()
        self.rate_limited = False
        self.internet_up = True

        self.ws_quotes = {}
        self.ws_tick_ts = {}
        self.rest_quotes = {}

        self.orderbook_rows = []
        self.positions_rows = []
        self.placed_orders = []
        self.hist_candles = []
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.drop_next_order_response = False
        self.drop_fills_position = False
        self.client = self  # satisfies client not None checks where needed

    def connect(self):
        self.connect_calls += 1
        return bool(self.internet_up)

    def disconnect(self):
        self.disconnect_calls += 1
        return True

    def fetch_intraday_history(self, symbol, exchange, interval="1m", start_date=None, end_date=None):
        if not self.internet_up or self.rate_limited:
            return []
        return list(self.hist_candles)

    def fetch_multi_day_history(self, symbol, exchange, interval="3m", lookback_days=4):
        if not self.internet_up or self.rate_limited:
            return []
        return list(self.hist_candles)

    def is_rate_limited(self):
        return self.rate_limited

    def is_analyze_or_paper_mode(self, strategy=""):
        return getattr(self, "_analyze_mode", False)

    def ensure_subscribed(self, symbol, exchange):
        self.subscribed.add((symbol, exchange))

    def subscribe_quote(self, instruments):
        for item in instruments:
            self.subscribed.add((item["symbol"], item["exchange"]))
        return True

    def unsubscribe_quote(self, instruments):
        return True

    def resubscribe_quote(self, symbol, exchange, cooldown_sec=30.0):
        if not self.ws_connected or not self.internet_up:
            return False
        self.subscribed.add((symbol, exchange))
        return True

    def get_ws_last_tick_ts(self, symbol, exchange):
        return self.ws_tick_ts.get((symbol, exchange))

    def get_ws_tick_age(self, symbol, exchange, now_mono=None):
        ts = self.ws_tick_ts.get((symbol, exchange))
        if ts is None:
            return None
        now_m = 0.0 if now_mono is None else float(now_mono)
        return max(0.0, now_m - ts)

    def _try_ws_quote(self, symbol, exchange, max_age_sec=15.0):
        if not self.ws_connected or not self.internet_up:
            return None
        return self.ws_quotes.get((symbol, exchange))

    def get_quote(self, symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=False):
        if not self.internet_up:
            return None
        q = self.ws_quotes.get((symbol, exchange))
        if q is not None:
            return dict(q)
        if allow_rest:
            rq = self.rest_quotes.get((symbol, exchange))
            return dict(rq) if rq is not None else None
        return None

    def get_quotes(self, symbol, exchange):
        if not self.internet_up:
            return None
        q = self.ws_quotes.get((symbol, exchange))
        return {"quote": {exchange: {symbol: q}}} if q is not None else None

    def get_orderbook(self):
        if not self.internet_up or self.rate_limited:
            return None
        return [dict(r) for r in self.orderbook_rows]

    def get_positions(self):
        if not self.internet_up or self.rate_limited:
            return None
        return [dict(r) for r in self.positions_rows]

    def orderbook(self):
        if not self.internet_up or self.rate_limited:
            return {"status": "error", "message": "Connection timeout"}
        return {"status": "success", "data": {"orders": [dict(r) for r in self.orderbook_rows]}}

    def positionbook(self):
        if not self.internet_up or self.rate_limited:
            return {"status": "error", "message": "Connection timeout"}
        return {"status": "success", "data": [dict(r) for r in self.positions_rows]}

    def cancel_order(self, orderid, strategy=""):
        if not self.internet_up or self.rate_limited:
            return {"status": "error", "message": "Connection timeout"}
        for o in self.orderbook_rows:
            if str(o.get("orderid")) == str(orderid):
                o["order_status"] = "cancelled"
                return {
                    "status": "success",
                    "orderid": orderid,
                    "order_status": "cancelled",
                    "filled_quantity": int(o.get("filled_quantity", 0)),
                    "average_price": float(o.get("average_price", 0.0)),
                }
        return {"status": "error", "message": "Order not found"}

    def place_market_order(self, symbol, exchange, action, qty, strategy="", ltp=None):
        if not self.internet_up or self.rate_limited:
            return None
        oid = f"ORD-{len(self.placed_orders) + 1}"
        px = float(ltp or 90.0)
        self.placed_orders.append({"orderid": oid, "symbol": symbol, "action": action, "qty": int(qty), "ltp": px})
        if self.drop_next_order_response:
            self.drop_next_order_response = False
            filled_flag = self.drop_fills_position
            self.drop_fills_position = False
            self.orderbook_rows.append(
                {
                    "orderid": oid,
                    "symbol": symbol,
                    "exchange": exchange,
                    "action": action,
                    "quantity": int(qty),
                    "filled_quantity": (int(qty) if filled_flag else 0),
                    "pending_quantity": (0 if filled_flag else int(qty)),
                    "average_price": (px if filled_flag else 0.0),
                    "order_status": ("complete" if filled_flag else "open"),
                }
            )
            if filled_flag and action == "BUY":
                self.positions_rows.append(
                    {"symbol": symbol, "exchange": exchange, "product": "MIS", "quantity": int(qty), "netqty": int(qty), "average_price": px}
                )
            elif filled_flag and action == "SELL":
                for p in self.positions_rows:
                    if p.get("symbol") == symbol:
                        p["quantity"] = int(p.get("quantity", 0)) - int(qty)
                        p["netqty"] = p["quantity"]
            return None
        self.orderbook_rows.append(
            {
                "orderid": oid,
                "symbol": symbol,
                "exchange": exchange,
                "action": action,
                "quantity": int(qty),
                "filled_quantity": int(qty),
                "pending_quantity": 0,
                "average_price": px,
                "order_status": "complete",
            }
        )
        if action == "SELL":
            for p in self.positions_rows:
                if p.get("symbol") == symbol:
                    p["quantity"] = int(p.get("quantity", 0)) - int(qty)
                    p["netqty"] = p["quantity"]
        return {"status": "success", "orderid": oid, "fill_price": px}

    def place_limit_order(self, symbol, exchange, action, qty, price, strategy="", product="MIS"):
        if not self.internet_up or self.rate_limited:
            return None
        oid = f"LMT-{len(self.placed_orders) + 1}"
        self.placed_orders.append({"orderid": oid, "symbol": symbol, "action": action, "qty": int(qty), "ltp": float(price)})
        self.orderbook_rows.append(
            {
                "orderid": oid,
                "symbol": symbol,
                "exchange": exchange,
                "action": action,
                "quantity": int(qty),
                "filled_quantity": 0,
                "pending_quantity": int(qty),
                "average_price": 0.0,
                "order_status": "open",
            }
        )
        return {
            "status": "success",
            "orderid": oid,
            "order_status": "open",
            "price": float(price),
            "fill_price": 0.0,
            "filled_quantity": 0,
            "quantity": int(qty),
        }


def _make_liq_engine(tmp_dir, root_broker):
    cfg = EngineConfig(
        paper_mode=False,
        telemetry_mode_tag="LIVE",
        quote_cooldown_sec=0.0,
        telemetry_log_path=os.path.join(tmp_dir, "liq_tel.jsonl"),
        state_path=os.path.join(tmp_dir, "liq_state.json"),
    )
    bridge = SharedBrokerBridge(cfg=cfg, root_broker=root_broker, offline_sim=False)
    eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
    eng.initialize_pre_market(pdh=25650.0, pdl=25450.0, ts=datetime.datetime(2026, 12, 6, 9, 15))
    eng.state = EngineState.SCANNING_LIQUIDITY
    return cfg, bridge, eng


def _make_equity_engine(tmp_dir, root_broker):
    return EquitySweepEngine(
        broker=root_broker,
        watchlist=["TCS"],
        exchange="NSE",
        index_symbol="SENSEX",
        index_exchange="BSE_INDEX",
        state_path=os.path.join(tmp_dir, "eq_state.json"),
        telemetry_path=os.path.join(tmp_dir, "eq_tel.jsonl"),
        pdh_pdl_cache_path=os.path.join(tmp_dir, "eq_pdh_pdl.json"),
        regime_path=os.path.join(tmp_dir, "eq_regime.json"),
    )


class TestInternetOutageRecovery(unittest.TestCase):
    def test_2min_outage_liq_vwap_with_open_position_and_pending_exit(self):
        """Simulates a 120s internet disconnect while a pending SELL exit order exists on an open position."""
        with tempfile.TemporaryDirectory() as tmp:
            rb = _OutageAwareRootBroker()
            cfg, bridge, eng = _make_liq_engine(tmp, rb)
            opt_sym = "NIFTY08DEC2625500CE"
            t0 = datetime.datetime(2026, 12, 6, 10, 30, 0, tzinfo=IST)

            eng.trade_counter = 1
            eng.position = Position(
                trade_id="T01",
                index_name="NIFTY",
                option_symbol=opt_sym,
                option_type="CE",
                qty=65,
                original_qty=65,
                option_entry=80.0,
                option_sl=65.0,
                option_target=125.0,
                index_stop_level=25440.0,
                risk_per_unit=15.0,
                entry_time=t0 - datetime.timedelta(minutes=5),
                liq_type=LiquidityType.PDL,
                orderid="ENTRY-1",
                exit_verification_pending=True,
                exit_orderid="SELL-PENDING-1",
                exit_reason="TARGET_3R_HIT",
            )
            eng.state = EngineState.IN_POSITION
            rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": 65, "netqty": 65, "average_price": 80.0}]
            rb.orderbook_rows = [
                {
                    "orderid": "SELL-PENDING-1",
                    "symbol": opt_sym,
                    "exchange": "NFO",
                    "action": "SELL",
                    "quantity": 65,
                    "filled_quantity": 0,
                    "pending_quantity": 65,
                    "average_price": 0.0,
                    "order_status": "open",
                }
            ]

            wd = FeedHealthWatchdog(stale_threshold_sec=30.0, resubscribe_cooldown_sec=30.0, rest_cooldown_sec=60.0)
            wd.mark_initialized("NIFTY", "NSE_INDEX", now_mono=100.0)
            wd.mark_initialized(opt_sym, "NFO", now_mono=100.0)

            # Outage starts at t0 (internet_up=False) and spans 120s (2 minutes)
            rb.internet_up = False
            bar = None
            buf = io.StringIO()
            with redirect_stdout(buf):
                for offset_s in (15, 45, 90, 120):
                    now_dt = t0 + datetime.timedelta(seconds=offset_s)
                    now_naive = now_dt.replace(tzinfo=None)
                    bar, should_break, _ = _process_live_tick_step(
                        engine=eng,
                        bridge=bridge,
                        watchdog=wd,
                        cfg=cfg,
                        idx="NIFTY",
                        spot_symbol="NIFTY",
                        spot_exchange="NSE_INDEX",
                        now=now_naive,
                        current_bar=bar,
                    )
                    self.assertFalse(should_break)
                    self.assertTrue(eng.has_unresolved_exposure)
                    self.assertEqual(len(rb.placed_orders), 0)

                # Reconnect at +125s: open SELL still resting -> must NOT submit duplicate SELL
                rb.internet_up = True
                t_reconn = t0 + datetime.timedelta(seconds=125)
                fresh_mono = time.monotonic() + 10.0
                rb.ws_tick_ts[("NIFTY", "NSE_INDEX")] = fresh_mono
                rb.ws_tick_ts[(opt_sym, "NFO")] = fresh_mono
                rb.ws_quotes[("NIFTY", "NSE_INDEX")] = {"ltp": 25600.0, "timestamp": t_reconn.isoformat()}
                rb.ws_quotes[(opt_sym, "NFO")] = {"ltp": 124.5, "timestamp": t_reconn.isoformat()}
                bar, should_break, _ = _process_live_tick_step(
                    engine=eng,
                    bridge=bridge,
                    watchdog=wd,
                    cfg=cfg,
                    idx="NIFTY",
                    spot_symbol="NIFTY",
                    spot_exchange="NSE_INDEX",
                    now=t_reconn.replace(tzinfo=None),
                    current_bar=bar,
                )
                self.assertFalse(should_break)
                self.assertEqual(len(rb.placed_orders), 0)
                self.assertTrue(eng.has_unresolved_exposure)

                # Pending SELL fills cleanly on broker at +130s
                rb.orderbook_rows[0]["order_status"] = "complete"
                rb.orderbook_rows[0]["filled_quantity"] = 65
                rb.orderbook_rows[0]["pending_quantity"] = 0
                rb.orderbook_rows[0]["average_price"] = 125.0
                rb.positions_rows[0]["quantity"] = 0
                rb.positions_rows[0]["netqty"] = 0
                t_fill = t0 + datetime.timedelta(seconds=130)
                rb.ws_quotes[("NIFTY", "NSE_INDEX")] = {"ltp": 25602.0, "timestamp": t_fill.isoformat()}
                rb.ws_quotes[(opt_sym, "NFO")] = {"ltp": 125.0, "timestamp": t_fill.isoformat()}
                bar, should_break, _ = _process_live_tick_step(
                    engine=eng,
                    bridge=bridge,
                    watchdog=wd,
                    cfg=cfg,
                    idx="NIFTY",
                    spot_symbol="NIFTY",
                    spot_exchange="NSE_INDEX",
                    now=t_fill.replace(tzinfo=None),
                    current_bar=bar,
                )

            self.assertFalse(should_break)
            self.assertIsNone(eng.position)
            self.assertFalse(eng.has_unresolved_exposure)
            self.assertEqual(len(rb.placed_orders), 0)
            self.assertEqual(len(eng.closed_positions), 1)
            self.assertEqual(eng.trade_counter, 1)

    def test_5min_outage_liq_vwap_open_position_lost_exit_response_and_recovery(self):
        """Simulates a 300s (5-minute) outage with an open position triggering spot outage exit + reconnect recovery."""
        with tempfile.TemporaryDirectory() as tmp:
            rb = _OutageAwareRootBroker()
            cfg, bridge, eng = _make_liq_engine(tmp, rb)
            opt_sym = "NIFTY08DEC2625500CE"
            t0 = datetime.datetime(2026, 12, 6, 14, 5, 0, tzinfo=IST)

            eng.trade_counter = 1
            eng.position = Position(
                trade_id="T01",
                index_name="NIFTY",
                option_symbol=opt_sym,
                option_type="CE",
                qty=65,
                original_qty=65,
                option_entry=90.0,
                option_sl=75.0,
                option_target=135.0,
                index_stop_level=25440.0,
                risk_per_unit=15.0,
                entry_time=t0 - datetime.timedelta(minutes=3),
                liq_type=LiquidityType.PDL,
                orderid="ENTRY-5M",
            )
            eng.state = EngineState.IN_POSITION
            rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": 65, "netqty": 65, "average_price": 90.0}]

            # Minute 0 -> 185s: outage hits 180s spot outage limit; exit call fails ambiguously -> EXIT_SUBMISSION_UNKNOWN
            rb.internet_up = False
            eng.check_open_position_tick(t0, spot_ltp=None)
            eng.check_open_position_tick(t0 + datetime.timedelta(seconds=185), spot_ltp=None)
            self.assertEqual(eng.state, EngineState.EXIT_SUBMISSION_UNKNOWN)
            self.assertTrue(eng.position.exit_submission_unknown)
            self.assertEqual(len(rb.placed_orders), 0)

            # Still offline through 300s (5 minutes): repeated reconciliation must stay halted and zero duplicate orders
            eng.check_open_position_tick(t0 + datetime.timedelta(seconds=300), spot_ltp=None)
            self.assertEqual(len(rb.placed_orders), 0)
            self.assertTrue(eng.has_unresolved_exposure)

            # Internet reconnects at +305s: broker confirms position still open (65) and zero open SELLs -> places 1 exit order
            rb.internet_up = True
            t_rec = t0 + datetime.timedelta(seconds=305)
            rb.ws_quotes[(opt_sym, "NFO")] = {"ltp": 92.0, "timestamp": t_rec.isoformat()}
            eng.check_open_position_tick(t_rec, spot_ltp=25580.0)

            self.assertEqual(len(rb.placed_orders), 1)
            self.assertEqual(rb.placed_orders[0]["action"], "SELL")
            self.assertEqual(rb.placed_orders[0]["qty"], 65)
            self.assertIsNone(eng.position)
            self.assertFalse(eng.has_unresolved_exposure)

    def test_15min_outage_liq_vwap_boundary_expiry_and_eod_runner_lock(self):
        """Simulates 900s (15-minute) outages: (A) morning boundary expiry while offline, (B) pending exit across 15:15 EOD."""
        with tempfile.TemporaryDirectory() as tmp:
            # Part A: 15-minute outage spanning 11:20 -> 11:35 IST while scanning with a morning FSH sweep
            rb = _OutageAwareRootBroker()
            cfg, bridge, eng = _make_liq_engine(tmp, rb)
            wd = FeedHealthWatchdog(stale_threshold_sec=30.0, resubscribe_cooldown_sec=30.0, rest_cooldown_sec=60.0)
            t_start = datetime.datetime(2026, 12, 6, 11, 20, 0)
            wd.mark_initialized("NIFTY", "NSE_INDEX", now_mono=100.0)
            fsh_lvl = LiquidityLevel(
                level_id="FSH_1",
                liq_type=LiquidityType.FRESH_SWING_HIGH,
                price=25620.0,
                created_at=datetime.datetime(2026, 12, 6, 11, 10, 0, tzinfo=IST),
                is_high=True,
            )
            eng.active_sweep = ActiveSweep(
                level=fsh_lvl,
                sweep_candle_time=datetime.datetime(2026, 12, 6, 11, 18, 0, tzinfo=IST),
                sweep_extreme=25635.0,
                session_window="MORNING",
            )
            eng.state = EngineState.SWEEP_DETECTED

            rb.internet_up = False
            bar = None
            buf = io.StringIO()
            with redirect_stdout(buf):
                for mins in (2, 5, 10, 15):
                    cur_dt = t_start + datetime.timedelta(minutes=mins)
                    bar, should_break, _ = _process_live_tick_step(
                        engine=eng,
                        bridge=bridge,
                        watchdog=wd,
                        cfg=cfg,
                        idx="NIFTY",
                        spot_symbol="NIFTY",
                        spot_exchange="NSE_INDEX",
                        now=cur_dt,
                        current_bar=bar,
                    )
                    self.assertFalse(should_break)
                    self.assertEqual(len(rb.placed_orders), 0)
                self.assertIsNone(eng.active_sweep)  # expired cleanly at >= 11:30 despite 15m offline

                # Reconnect at 11:35: fresh WS tick restores feed cleanly
                rb.internet_up = True
                t_resume = t_start + datetime.timedelta(minutes=15, seconds=5)
                rb.ws_tick_ts[("NIFTY", "NSE_INDEX")] = time.monotonic() + 10.0
                rb.ws_quotes[("NIFTY", "NSE_INDEX")] = {"ltp": 25590.0, "timestamp": t_resume.isoformat()}
                bar, should_break, _ = _process_live_tick_step(
                    engine=eng,
                    bridge=bridge,
                    watchdog=wd,
                    cfg=cfg,
                    idx="NIFTY",
                    spot_symbol="NIFTY",
                    spot_exchange="NSE_INDEX",
                    now=t_resume,
                    current_bar=bar,
                )
            self.assertFalse(should_break)
            self.assertFalse(wd.get_record("NIFTY", "NSE_INDEX")["stale"])

            # Part B: 15-minute outage across 15:15 EOD with open position & lost/pending SELL response
            opt_sym = "NIFTY08DEC2625500PE"
            eng.trade_counter = 1
            eng.position = Position(
                trade_id="T02",
                index_name="NIFTY",
                option_symbol=opt_sym,
                option_type="PE",
                qty=65,
                original_qty=65,
                option_entry=85.0,
                option_sl=70.0,
                option_target=130.0,
                index_stop_level=25640.0,
                risk_per_unit=15.0,
                entry_time=datetime.datetime(2026, 12, 6, 14, 40, 0, tzinfo=IST),
                liq_type=LiquidityType.PDH,
                orderid="ENTRY-15M",
            )
            eng.state = EngineState.IN_POSITION
            rb.positions_rows = [{"symbol": opt_sym, "exchange": "NFO", "quantity": 65, "netqty": 65, "average_price": 85.0}]
            rb.internet_up = True
            rb.drop_next_order_response = True
            rb.ws_quotes[(opt_sym, "NFO")] = {"ltp": 95.0, "timestamp": "2026-12-06T15:05:00+05:30"}

            # Exit order reaches broker at 15:05, response is dropped just as 15m internet outage begins
            eng.force_squareoff_eod(datetime.datetime(2026, 12, 6, 15, 5, 0, tzinfo=IST), exit_reason="EOD_EXIT")
            self.assertEqual(eng.state, EngineState.EXIT_SUBMISSION_UNKNOWN)
            self.assertEqual(len(rb.placed_orders), 1)

            rb.internet_up = False
            with redirect_stdout(buf):
                # Remain offline across 15:15 EOD up to 15:20 (15m total outage) -> runner must NOT break!
                for t_eod in (
                    datetime.datetime(2026, 12, 6, 15, 15, 0),
                    datetime.datetime(2026, 12, 6, 15, 18, 0),
                    datetime.datetime(2026, 12, 6, 15, 20, 0),
                ):
                    _, should_break, _ = _process_live_tick_step(
                        engine=eng,
                        bridge=bridge,
                        watchdog=wd,
                        cfg=cfg,
                        idx="NIFTY",
                        spot_symbol="NIFTY",
                        spot_exchange="NSE_INDEX",
                        now=t_eod,
                        current_bar=None,
                    )
                    self.assertFalse(should_break)
                    self.assertEqual(len(rb.placed_orders), 1)

                # Internet reconnects at 15:20:30, broker confirms earlier SELL filled -> clean halt
                rb.internet_up = True
                rb.orderbook_rows[0]["order_status"] = "complete"
                rb.orderbook_rows[0]["filled_quantity"] = 65
                rb.orderbook_rows[0]["pending_quantity"] = 0
                rb.orderbook_rows[0]["average_price"] = 94.0
                rb.positions_rows[0]["quantity"] = 0
                rb.positions_rows[0]["netqty"] = 0
                _, should_break, _ = _process_live_tick_step(
                    engine=eng,
                    bridge=bridge,
                    watchdog=wd,
                    cfg=cfg,
                    idx="NIFTY",
                    spot_symbol="NIFTY",
                    spot_exchange="NSE_INDEX",
                    now=datetime.datetime(2026, 12, 6, 15, 20, 30),
                    current_bar=None,
                )
            self.assertTrue(should_break)
            self.assertEqual(eng.state, EngineState.DAILY_HALT)
            self.assertFalse(eng.has_unresolved_exposure)
            self.assertEqual(len(rb.placed_orders), 1)

    def test_equity_intraday_2m_5m_15m_outage_blocks_entries_and_retains_unresolved_exit(self):
        """Simulates 2m/5m/15m disconnect in EquitySweepEngine with open position and verifies gap in attempt_recovery."""
        with tempfile.TemporaryDirectory() as tmp:
            rb = _OutageAwareRootBroker()
            rb._analyze_mode = True
            eq = _make_equity_engine(tmp, rb)
            eq.level_engines["TCS"].set_pdh_pdl(3520.0, 3490.0)
            eq.level_engines["TCS"].lock_opening_range("11:00:00_IST")
            eq.phase = eq.phase.HUNTING_SETUP

            t0 = datetime.datetime(2026, 12, 6, 11, 10, 0, tzinfo=IST)
            # Prime live feed
            eq.on_live_tick("TCS", {"ltp": 3505.0, "bid": 3504.9, "ask": 3505.1, "spread": 0.2, "valid_depth": True}, t0, now_mono=100.0)
            self.assertEqual(eq.feed_health.get_state("TCS"), FEED_LIVE)

            # Drop internet -> hits FEED_DEAD after 60s and stays disconnected through 900s (15m)
            rb.internet_up = False
            eq.on_live_tick("TCS", None, t0 + datetime.timedelta(seconds=5), now_mono=105.0)
            self.assertIn(eq.feed_health.get_state("TCS"), (FEED_STALE, FEED_RECOVERING))

            for sec in (30, 65, 120, 300, 900):
                eq.on_live_tick("TCS", None, t0 + datetime.timedelta(seconds=sec), now_mono=100.0 + sec)
            self.assertEqual(eq.feed_health.get_state("TCS"), FEED_DEAD)

            # Entries strictly blocked while disconnected/FEED_DEAD
            bar = Candle3m(timestamp=t0 + datetime.timedelta(minutes=5), open=3500.0, high=3515.0, low=3488.0, close=3495.0, volume=50000.0)
            ok_gate, _, reason = eq._plan_execution_and_gates("TCS", "LONG", eq.level_engines["TCS"].levels["PDL"], 3488.0, bar, t0 + datetime.timedelta(minutes=5))
            self.assertFalse(ok_gate)
            self.assertEqual(reason, "FEED_NOT_LIVE")

            # Post-FEED_DEAD slow recovery: attempt_recovery stays halted during 60s dead cooldown,
            # then retries WS/REST once dead_probe_cooldown_sec elapses. Immediate WS tick also restores FEED_LIVE.
            rb.internet_up = True
            rb.rest_quotes[("TCS", "NSE")] = {"ltp": 3506.0, "exchange_ts": (t0 + datetime.timedelta(seconds=958)).isoformat()}
            self.assertEqual(
                eq.feed_health.attempt_recovery("TCS", rb, "NSE", now_ist=t0 + datetime.timedelta(seconds=905), now_mono=1005.0),
                FEED_DEAD,
            )
            # Once dead_probe_cooldown (60s from last dead probe @ 995s -> >= 1055s) passes, FEED_DEAD recovers to FEED_LIVE!
            self.assertEqual(
                eq.feed_health.attempt_recovery(
                    "TCS",
                    rb,
                    "NSE",
                    now_ist=t0 + datetime.timedelta(seconds=960),
                    now_mono=1060.0,
                ),
                FEED_LIVE,
            )
            self.assertEqual(eq.feed_health.get_state("TCS"), FEED_LIVE)

            # Open position during outage across 13:30 handover must keep active_position & return False until verified flat
            eq._activate_position_from_fill(
                symbol="TCS",
                direction="LONG",
                qty=10,
                entry_price=3506.0,
                initial_sl=3496.0,
                target_price=3526.0,
                level_id="PDL",
                level_tier=1,
                orderid="EQ-1",
                ts=t0 + datetime.timedelta(minutes=20),
            )
            rb.positions_rows = [{"symbol": "TCS", "exchange": "NSE", "quantity": 10, "netqty": 10, "average_price": 3506.0}]
            rb.internet_up = False
            handover_done = eq.check_session_handover(datetime.datetime(2026, 12, 6, 13, 30, 5, tzinfo=IST))
            self.assertFalse(handover_done)
            self.assertIsNotNone(eq.active_position)

            # Once internet returns at 13:32 (2m later), handover verifies exit & flattens cleanly
            rb.internet_up = True
            handover_done = eq.check_session_handover(datetime.datetime(2026, 12, 6, 13, 32, 0, tzinfo=IST))
            self.assertTrue(handover_done)
            self.assertIsNone(eq.active_position)

    def test_options_momentum_outage_blocks_entries_and_retains_trade_on_exit_verify_failure(self):
        """Simulates outage across Options Momentum entry guard and _execute_exit verification failure."""
        rb = _OutageAwareRootBroker()
        sym = "NIFTY08DEC2625500CE"
        guard = opts_engine.OptionsRiskHeadroomGuard(daily_loss_cap=1200.0)

        # Outage active -> resolve_latest_valid_ltp rejects stale_cache/None and blocks entries cleanly
        rb.internet_up = False
        stale_cached = {"ltp": 80.0, "stale_cache": True}
        resp, ltp_out = opts_engine.execute_validated_entry(
            rb, sym, "NFO", 65, cached_quote=stale_cached, risk_guard=guard, daily_pnl=0.0
        )
        self.assertIsNone(resp)
        self.assertIsNone(ltp_out)
        self.assertEqual(len(rb.placed_orders), 0)
        self.assertEqual(len(guard.pending_risk_by_token), 0)

        # Open position with outage during _execute_exit -> returns False so caller keeps in_trade=True
        now_dt = datetime.datetime(2026, 12, 6, 14, 0, 0)
        ok_exit, pnl_after, trades_after = opts_engine._execute_exit(
            rb, sym, "NFO", 65, 80.0, 95.0, "INITIAL_SL", "FEED_FAILURE_FAILSAFE", 85.0, 55.0, 0.0, 0, now_dt
        )
        self.assertFalse(ok_exit)
        self.assertEqual(pnl_after, 0.0)
        self.assertEqual(trades_after, 0)

        # Pending exit response accepted at broker, verification fails while orderbook returns open/unavailable -> False
        rb.internet_up = True
        rb.positions_rows = [{"symbol": sym, "exchange": "NFO", "quantity": 65, "netqty": 65, "average_price": 80.0}]
        # Simulate broker returning orderid while order still 'open'
        orig_place = rb.place_market_order

        def _open_exit(symbol, exchange, action, qty, strategy="", ltp=None):
            res = orig_place(symbol, exchange, action, qty, strategy=strategy, ltp=ltp)
            rb.orderbook_rows[-1]["order_status"] = "open"
            rb.orderbook_rows[-1]["filled_quantity"] = 0
            rb.positions_rows[0]["quantity"] = 65
            rb.positions_rows[0]["netqty"] = 65
            return res

        rb.place_market_order = _open_exit
        ok_exit2, _, _ = opts_engine._execute_exit(
            rb, sym, "NFO", 65, 80.0, 95.0, "INITIAL_SL", "STOP_LOSS", 82.0, 55.0, 0.0, 0, now_dt
        )
        self.assertFalse(ok_exit2)

    def test_broker_adapter_api_failure_returns_none_and_respects_resubscribe_rules(self):
        """Verifies BrokerAdapter returns None (never flat []) when offline and auto-reconnects when internet returns."""
        ba = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
        ba.mode = "OPENALGO"
        ba.ws_connected = False
        ba.subscribed = {("NIFTY", "NSE_INDEX")}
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
        ba._ws_reconnect_attempts = 0
        ba._ws_next_reconnect_mono = 0.0
        ba._last_ws_connect_err = None
        ba.client = _OutageAwareRootBroker()
        ba.client.internet_up = False

        self.assertIsNone(ba.get_positions())
        self.assertIsNone(ba.get_orderbook())
        self.assertFalse(ba.resubscribe_quote("NIFTY", "NSE_INDEX", cooldown_sec=30.0, now_mono=100.0))
        self.assertFalse(ba.ws_connected)

        # Backoff still active until +2s (102.0): immediate call at 101.0 throttles cleanly
        ba.client.internet_up = True
        self.assertFalse(ba.maybe_reconnect_ws(now_mono=101.0))
        self.assertFalse(ba.ws_connected)

        # Once backoff clears (>= 102.0) and internet is up, reconnect succeeds and replays subscriptions
        self.assertTrue(ba.resubscribe_quote("NIFTY", "NSE_INDEX", cooldown_sec=30.0, now_mono=103.0))
        self.assertTrue(ba.ws_connected)
        self.assertEqual(ba.client.connect_calls, 2)
        self.assertIn(("NIFTY", "NSE_INDEX"), ba.client.subscribed)

    def test_ws_reconnect_bounded_backoff_and_repeated_failures(self):
        """Tests BrokerAdapter.reconnect_ws bounded retries, backoff schedule, and repeated failure resilience."""
        ba = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
        ba.mode = "OPENALGO"
        ba.ws_connected = False
        ba.subscribed = {("NIFTY", "NSE_INDEX"), ("NIFTY08DEC2625500CE", "NFO")}
        ba._sub_lock = threading.Lock()
        ba._quote_lock = threading.Lock()
        ba._order_lock = threading.Lock()
        ba._ws_reconnect_attempts = 0
        ba._ws_next_reconnect_mono = 0.0
        ba._last_ws_connect_err = None
        ba.client = _OutageAwareRootBroker()
        ba.client.internet_up = False

        sleeps = []
        ok = ba.reconnect_ws(max_attempts=3, backoff_delays=(2.0, 5.0, 15.0), sleep_fn=sleeps.append)
        self.assertFalse(ok)
        self.assertFalse(ba.ws_connected)
        self.assertEqual(sleeps, [2.0, 5.0])
        self.assertEqual(ba.client.connect_calls, 3)

        # Restore internet -> bounded reconnect succeeds on attempt 1 with 0 sleeps and replays all symbols
        ba.client.internet_up = True
        sleeps.clear()
        ok2 = ba.reconnect_ws(max_attempts=3, backoff_delays=(2.0, 5.0, 15.0), sleep_fn=sleeps.append)
        self.assertTrue(ok2)
        self.assertTrue(ba.ws_connected)
        self.assertEqual(sleeps, [])
        self.assertTrue({("NIFTY", "NSE_INDEX"), ("NIFTY08DEC2625500CE", "NFO")}.issubset(ba.client.subscribed))

    def test_startup_offline_blocks_entries_and_preserves_open_positions(self):
        """Verifies startup API failures block new entries and never abandon persisted open exposure across all 3 engines."""
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Equity Intraday offline startup
            rb_eq = _OutageAwareRootBroker()
            rb_eq._analyze_mode = True
            eq = _make_equity_engine(tmp, rb_eq)
            t0 = datetime.datetime(2026, 12, 6, 11, 15, 0, tzinfo=IST)
            eq.active_position = {
                "symbol": "TCS", "direction": "LONG", "qty": 10, "entry_price": 3500.0,
                "initial_sl": 3480.0, "stop_loss": 3480.0, "risk_per_share": 20.0,
                "target_price": 3540.0, "level_id": "PDL", "level_tier": 1,
                "substate": "INITIAL_SL", "mfe_r": 0.0, "mae_r": 0.0, "orderid": "EQ-OLD",
            }
            eq.save_state(now_dt=t0)

            rb_eq.internet_up = False
            eq2 = _make_equity_engine(tmp, rb_eq)
            eq2.load_and_reconcile_state(now_dt=t0)
            self.assertTrue(eq2.entry_blocked_unreconciled)
            self.assertIsNotNone(eq2.active_position)
            eq2.trades_today = 0
            eq2.daily_pnl = 0.0
            eq2.level_engines["TCS"].set_pdh_pdl(3520.0, 3490.0)
            eq2.level_engines["TCS"].lock_opening_range("11:00:00_IST")
            eq2.feed_health.process_quote("TCS", {"ltp": 3505.0, "exchange_ts": t0.isoformat()}, now_ist=t0, now_mono=100.0)
            bar = Candle3m(timestamp=t0, open=3495.0, high=3506.0, low=3488.0, close=3502.0, volume=50000.0)
            ok_g, _, rsn = eq2._plan_execution_and_gates("TCS", "LONG", eq2.level_engines["TCS"].levels["PDL"], 3488.0, bar, t0)
            self.assertFalse(ok_g)
            self.assertEqual(rsn, "RECONCILIATION_REQUIRED")

            # 2. Options Momentum offline startup reconciliation
            rb_opt = _OutageAwareRootBroker()
            rb_opt.internet_up = False
            rec_opt = opts_engine.reconcile_options_broker_state(
                rb_opt, ["NIFTY08DEC2625500CE"], "NFO", in_trade=False, active_sym="NIFTY08DEC2625500CE",
                saved_state={"in_trade": True, "active_sym": "NIFTY08DEC2625500CE", "qty": 65},
            )
            self.assertEqual(rec_opt["status"], "API_ERROR")
            self.assertTrue(rec_opt["entry_blocked"])
            self.assertTrue(rec_opt["in_trade"])

            # 3. LIQ_VWAP offline startup preserves persisted open position
            rb_liq = _OutageAwareRootBroker()
            cfg, bridge, eng = _make_liq_engine(tmp, rb_liq)
            eng.position = Position(
                trade_id="T01", index_name="NIFTY", option_symbol="NIFTY08DEC2625500CE", option_type="CE",
                qty=65, original_qty=65, entry_time=t0, option_entry=80.0, option_sl=65.0,
                option_target=125.0, index_stop_level=25440.0, risk_per_unit=15.0, liq_type=LiquidityType.PDL,
            )
            eng.state = EngineState.IN_POSITION
            eng.save_state(t0)

            rb_liq.internet_up = False
            eng2 = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
            eng2.reconcile_on_startup(t0)
            self.assertIsNotNone(eng2.position)
            self.assertTrue(eng2.has_unresolved_exposure)
            self.assertEqual(eng2.state, EngineState.IN_POSITION)

            # And when no local position was saved and API is unavailable, reconcile_on_startup enters DAILY_HALT
            os.remove(cfg.state_path)
            eng3 = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
            eng3.reconcile_on_startup(t0)
            self.assertEqual(eng3.state, EngineState.DAILY_HALT)

    def test_lost_buy_and_sell_responses_zero_duplicates_across_all_three_engines(self):
        """Tests lost BUY/SELL responses accepted at broker across Options, Equity Intraday, and LIQ_VWAP."""
        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime.datetime(2026, 12, 6, 11, 15, 0, tzinfo=IST)
            # A. Options Momentum: lost BUY response actually filled at broker -> commits without duplicate
            rb_opt = _OutageAwareRootBroker()
            sym = "NIFTY08DEC2625500CE"
            rb_opt.ws_quotes[(sym, "NFO")] = {"ltp": 75.0, "bid": 74.9, "ask": 75.1, "spread": 0.2, "valid_depth": True, "timestamp": t0.isoformat()}
            rb_opt.drop_next_order_response = True
            rb_opt.drop_fills_position = True
            guard = opts_engine.OptionsRiskHeadroomGuard(daily_loss_cap=1500.0)
            resp_buy, _ = opts_engine.execute_validated_entry(
                rb_opt, sym, "NFO", 65, cached_quote=rb_opt.ws_quotes[(sym, "NFO")], risk_guard=guard, daily_pnl=0.0
            )
            self.assertIsNotNone(resp_buy)
            self.assertEqual(resp_buy["status"], "success")
            self.assertTrue(resp_buy.get("reconciled"))
            self.assertEqual(len(rb_opt.placed_orders), 1)
            # Duplicate BUY attempt must be blocked cleanly
            resp_buy2, _ = opts_engine.execute_validated_entry(
                rb_opt, sym, "NFO", 65, cached_quote=rb_opt.ws_quotes[(sym, "NFO")], risk_guard=guard, daily_pnl=0.0
            )
            self.assertIsNone(resp_buy2)
            self.assertEqual(len(rb_opt.placed_orders), 1)

            # Options Momentum: lost SELL response still open at broker -> subsequent retry sees open SELL & submits ZERO duplicate SELLs
            rb_opt.drop_next_order_response = True
            rb_opt.drop_fills_position = False
            ok1, _, _ = opts_engine._execute_exit(rb_opt, sym, "NFO", 65, 75.0, 90.0, "INITIAL_SL", "STOP_LOSS", 70.0, 55.0, 0.0, 0, t0)
            self.assertFalse(ok1)
            ok2, _, _ = opts_engine._execute_exit(rb_opt, sym, "NFO", 65, 75.0, 90.0, "INITIAL_SL", "STOP_LOSS", 70.0, 55.0, 0.0, 0, t0)
            self.assertFalse(ok2)
            sell_orders = [o for o in rb_opt.placed_orders if o["action"] == "SELL"]
            self.assertEqual(len(sell_orders), 1)

            # B. Equity Intraday: lost market BUY accepted at broker -> adopts active_position cleanly; lost SELL -> zero duplicates
            rb_eq = _OutageAwareRootBroker()
            rb_eq._analyze_mode = True
            eq = _make_equity_engine(tmp, rb_eq)
            rb_eq.drop_next_order_response = True
            rb_eq.drop_fills_position = True
            plan = {
                "symbol": "TCS", "direction": "LONG", "order_type": "MARKET",
                "planned_entry": 3500.0, "limit_price": None, "initial_sl": 3480.0,
                "target_price": 3540.0, "qty": 10, "risk_per_share": 20.0,
                "level_id": "PDL", "level_tier": 1,
            }
            self.assertTrue(eq._execute_entry_plan(plan, t0))
            self.assertIsNotNone(eq.active_position)
            self.assertEqual(len(rb_eq.placed_orders), 1)

            rb_eq.drop_next_order_response = True
            rb_eq.drop_fills_position = False
            self.assertFalse(eq._close_active_position("FAILSAFE_DEAD_FEED", 3495.0, t0))
            self.assertFalse(eq._close_active_position("FAILSAFE_DEAD_FEED", 3495.0, t0))
            eq_sells = [o for o in rb_eq.placed_orders if o["action"] == "SELL"]
            self.assertEqual(len(eq_sells), 1)

            # C. LIQ_VWAP: lost BUY response accepted at broker -> reconcile_entry_order adopts fill cleanly
            rb_liq = _OutageAwareRootBroker()
            _, bridge_liq, _ = _make_liq_engine(tmp, rb_liq)
            rb_liq.drop_next_order_response = True
            rb_liq.drop_fills_position = True
            ord_resp = bridge_liq.place_entry_order(sym, "NFO", 65, 75.0)
            f_state, f_qty, f_px, _ = bridge_liq.reconcile_entry_order(ord_resp, sym, "NFO", 65, 75.0)
            self.assertEqual(f_state, "FILLED")
            self.assertEqual(f_qty, 65)
            self.assertEqual(f_px, 75.0)

    def test_equity_pending_limit_failed_cancel_and_partial_fill_recovery(self):
        """Ensures Equity pending LIMIT is preserved on failed cancellation/outage and adopts partial fill on reconnect."""
        with tempfile.TemporaryDirectory() as tmp:
            rb = _OutageAwareRootBroker()
            rb._analyze_mode = True
            eq = _make_equity_engine(tmp, rb)
            t0 = datetime.datetime(2026, 12, 6, 13, 14, 0, tzinfo=IST)
            eq.pending_limit = {
                "orderid": "LMT-PENDING-1", "symbol": "TCS", "direction": "LONG", "qty": 10,
                "limit_price": 3500.0, "initial_sl": 3480.0, "target_price": 3540.0,
                "level_id": "PDL", "level_tier": 1, "bars_elapsed": 1, "ttl_bars": 2,
                "created_ts": t0.isoformat(),
            }
            rb.orderbook_rows = [{
                "orderid": "LMT-PENDING-1", "symbol": "TCS", "exchange": "NSE", "action": "BUY",
                "quantity": 10, "filled_quantity": 0, "pending_quantity": 10, "average_price": 0.0, "order_status": "open",
            }]

            # Outage happens right as TTL expires at 13:15+ -> cancel_order & get_orderbook fail
            rb.internet_up = False
            eq.check_pending_limit_order(t0 + datetime.timedelta(minutes=2), bar_closed=True)
            self.assertIsNotNone(eq.pending_limit)
            self.assertTrue(eq.pending_limit.get("cancel_requested"))
            self.assertTrue(eq.has_unresolved_exposure)
            # Even past 13:30 handover while pending_limit unresolved -> runner does NOT exit
            self.assertFalse(eq.check_session_handover(datetime.datetime(2026, 12, 6, 13, 31, 0, tzinfo=IST)))

            # Internet reconnects: broker shows 4 shares filled before cancel took effect -> adopts qty=4 position
            rb.internet_up = True
            rb.orderbook_rows[0]["order_status"] = "cancelled"
            rb.orderbook_rows[0]["filled_quantity"] = 4
            rb.orderbook_rows[0]["pending_quantity"] = 0
            rb.orderbook_rows[0]["average_price"] = 3500.0
            eq.check_pending_limit_order(datetime.datetime(2026, 12, 6, 13, 32, 0, tzinfo=IST), bar_closed=False)
            self.assertIsNone(eq.pending_limit)
            self.assertIsNotNone(eq.active_position)
            self.assertEqual(eq.active_position["qty"], 4)

    def test_feed_resumed_reconciliation_and_candle_backfill_across_engines(self):
        """Tests post-outage broker reconciliation and missed 1m/3m candle rehydration after >60s outages."""
        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime.datetime(2026, 12, 6, 11, 20, 0, tzinfo=IST)
            # A. Equity: FEED_DEAD -> FEED_LIVE sets reconcile_pending, triggers reconcile_after_outage + 3m backfill
            rb_eq = _OutageAwareRootBroker()
            rb_eq._analyze_mode = True
            eq = _make_equity_engine(tmp, rb_eq)
            rb_eq.hist_candles = [
                {"timestamp": "2026-12-06 11:21:00", "open": 3500, "high": 3505, "low": 3498, "close": 3504, "volume": 12000},
                {"timestamp": "2026-12-06 11:24:00", "open": 3504, "high": 3508, "low": 3501, "close": 3507, "volume": 15000},
            ]
            eq.reconcile_after_outage(t0 + datetime.timedelta(minutes=6), outage_sec=300.0)
            self.assertEqual(len(eq.candles_by_sym["TCS"]), 2)
            self.assertFalse(eq.entry_blocked_unreconciled)

            # B. Options Momentum: force_rehydrate refreshes candles & session_vwap after outage
            rb_opt = _OutageAwareRootBroker()
            rb_opt.hist_candles = [
                {"timestamp": "2026-12-06 11:21:00", "open": 80, "high": 85, "low": 79, "close": 84, "volume": 1000},
                {"timestamp": "2026-12-06 11:24:00", "open": 84, "high": 88, "low": 82, "close": 87, "volume": 2000},
            ]
            opt_state = {"SYM": {"ticks": [], "candles": [], "sum_pv": 0.0, "sum_vol": 0.0, "session_vwap": 0.0, "hydrated": True, "last_quote": None}}
            opts_engine.sync_strike_indicators(rb_opt, opt_state, "SYM", "NFO", force_rehydrate=True)
            self.assertEqual(len(opt_state["SYM"]["candles"]), 2)
            self.assertGreater(opt_state["SYM"]["session_vwap"], 0.0)

            # C. LIQ_VWAP: missed 1m bars hydrate cleanly and unexpected orphan broker position moves to RECOVERY_REQUIRED
            rb_liq = _OutageAwareRootBroker()
            _, bridge_liq, eng_liq = _make_liq_engine(tmp, rb_liq)
            rb_liq.hist_candles = [
                {"timestamp": "2026-12-06 11:21:00", "open": 25580, "high": 25590, "low": 25575, "close": 25585, "volume": 0},
                {"timestamp": "2026-12-06 11:22:00", "open": 25585, "high": 25595, "low": 25580, "close": 25592, "volume": 0},
            ]
            hyd = _hydrate_today_1m_bars(eng_liq, bridge_liq, "NIFTY", "NSE_INDEX", t0.date(), retry_delays=())
            self.assertGreaterEqual(hyd, 1)
            rb_liq.positions_rows = [{"symbol": "NIFTY08DEC2625500CE", "exchange": "NFO", "quantity": 65, "netqty": 65, "average_price": 80.0}]
            ok_rec = eng_liq.reconcile_after_outage(t0 + datetime.timedelta(minutes=5))
            self.assertFalse(ok_rec)
            self.assertEqual(eng_liq.state, EngineState.RECOVERY_REQUIRED)
            self.assertTrue(eng_liq._entry_blocked_unreconciled)
            self.assertEqual(len(eng_liq.recovered_positions), 1)

    def test_place_stoploss_order_modes(self):
        """Tests protective SL/SL-M helper across SIMULATION, Analyze/Paper mode, and Live OpenAlgo mode."""
        ba = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
        ba._order_lock = threading.Lock()
        ba._sim_orders = {}
        ba._sim_order_seq = 0
        ba._rate_limit_until = 0.0
        ba._rate_limit_lock_path = None
        ba._quote_lock = threading.Lock()
        ba._analyze_mode_cache = None
        ba._analyze_mode_checked_ts = 0.0

        # Simulation mode
        ba.mode = "SIMULATION"
        sim_res = ba.place_stoploss_order("NIFTY08DEC2625500CE", "NFO", "SELL", 65, 65.0)
        self.assertEqual(sim_res["status"], "success")
        self.assertEqual(sim_res["order_status"], "trigger pending")

        # Analyze/Paper mode -> explicit software-SL note
        ba.mode = "OPENALGO"
        ba.client = _OutageAwareRootBroker()
        ba._is_analyze_or_paper_mode = lambda strategy="": True
        an_res = ba.place_stoploss_order("NIFTY08DEC2625500CE", "NFO", "SELL", 65, 65.0)
        self.assertEqual(an_res["status"], "analyze_software_sl")

        # Live OpenAlgo mode -> sends price_type="SL" with trigger_price
        sent = []
        class _LiveClient:
            def placeorder(self, **kwargs):
                sent.append(kwargs)
                return {"status": "success", "orderid": "SL-LIVE-1"}
        ba.client = _LiveClient()
        ba._is_analyze_or_paper_mode = lambda strategy="": False
        live_res = ba.place_stoploss_order("NIFTY08DEC2625500CE", "NFO", "SELL", 65, 65.0)
        self.assertEqual(live_res["status"], "success")
        self.assertEqual(sent[0]["price_type"], "SL")
        self.assertEqual(sent[0]["trigger_price"], "65.00")

    def test_equity_5_symbol_coalesced_reconcile_429_retry_partial_backfill_and_concurrency(self):
        """Verifies 5-symbol outage recovery coalesces to 1 reconcile, handles mid-backfill 429 retry cleanly, and stays fail-closed."""
        with tempfile.TemporaryDirectory() as tmp:
            rb = _OutageAwareRootBroker()
            rb._analyze_mode = True
            rb.pos_calls = 0
            rb.ob_calls = 0
            rb.history_calls = []
            rb.fail_history_on_sym = None

            orig_pos = rb.get_positions
            orig_ob = rb.get_orderbook

            def _counted_pos():
                rb.pos_calls += 1
                return orig_pos()

            def _counted_ob():
                rb.ob_calls += 1
                return orig_ob()

            def _counted_hist(sym, exch, interval="3m", start_date=None, end_date=None):
                rb.history_calls.append(sym)
                if rb.fail_history_on_sym == sym:
                    rb.rate_limited = True
                    return []
                if not rb.internet_up or rb.rate_limited:
                    return []
                return list(rb.hist_candles)

            rb.get_positions = _counted_pos
            rb.get_orderbook = _counted_ob
            rb.fetch_intraday_history = _counted_hist

            t0 = datetime.datetime(2026, 12, 7, 10, 45, 0, tzinfo=IST)
            eq = EquitySweepEngine(
                broker=rb,
                watchlist=["TECHM", "TCS", "INFY", "HCLTECH"],
                exchange="NSE",
                index_symbol="SENSEX",
                index_exchange="BSE_INDEX",
                state_path=os.path.join(tmp, "eq_state.json"),
                regime_path=os.path.join(tmp, "eq_regime.json"),
                telemetry_path=os.path.join(tmp, "eq_tel.jsonl"),
                pdh_pdl_cache_path=os.path.join(tmp, "eq_pdh_pdl.json"),
            )
            eq._history_pace_sec = 0.0
            self.assertTrue(
                eq.initialize_session(
                    pdh_pdl_override={
                        s: {"pdh": 1500.0, "pdl": 1450.0}
                        for s in ("TECHM", "TCS", "INFY", "HCLTECH")
                    },
                    now_dt=t0,
                    hydrate_history=False,
                )
            )
            for s in eq.watchlist:
                eq.level_engines[s].lock_opening_range("10:15_TEST")
            eq.phase = eq.phase.HUNTING_SETUP
            rb.pos_calls = 0
            rb.ob_calls = 0
            rb.history_calls = []

            all_syms = ["SENSEX", "TECHM", "TCS", "INFY", "HCLTECH"]
            for s in all_syms:
                q_ok = {"ltp": 1460.0 if s != "SENSEX" else 83800.0, "valid_depth": True, "spread": 0.2, "exchange_ts": t0.isoformat()}
                eq.on_live_tick(s, q_ok, t0, now_mono=100.0, defer_reconcile=True)
                self.assertEqual(eq.feed_health.get_state(s), FEED_LIVE)

            # Blackout past 60s dead timeout across all 5 instruments
            rb.internet_up = False
            for sec in (35, 65, 95, 125):
                t_out = t0 + datetime.timedelta(seconds=sec)
                for s in all_syms:
                    eq.on_live_tick(s, None, t_out, now_mono=100.0 + sec, defer_reconcile=True)
            for s in all_syms:
                self.assertEqual(eq.feed_health.get_state(s), FEED_DEAD)

            # Restore feed on all 5 simultaneously, but inject HTTP 429 on 2nd watchlist symbol ("TCS")
            rb.internet_up = True
            rb.fail_history_on_sym = "TCS"
            rb.hist_candles = [{"timestamp": "2026-12-07 10:42:00", "open": 1458.0, "high": 1462.0, "low": 1455.0, "close": 1460.0, "volume": 20000.0}]
            t_rec = t0 + datetime.timedelta(seconds=140)
            for s in all_syms:
                q_rec = {"ltp": 1460.0 if s != "SENSEX" else 83820.0, "valid_depth": True, "spread": 0.2, "exchange_ts": t_rec.isoformat()}
                eq.on_live_tick(s, q_rec, t_rec, now_mono=240.0, defer_reconcile=True)
            self.assertFalse(eq.process_pending_reconciliation(t_rec, now_mono=240.0))

            # Verify fail-closed state & partial backfill preserved without wiping needs_reconciliation
            self.assertEqual(rb.pos_calls, 1)
            self.assertEqual(rb.ob_calls, 1)
            self.assertEqual(rb.history_calls, ["TECHM", "TCS"])
            self.assertTrue(eq.entry_blocked_unreconciled)
            self.assertTrue(eq.reconcile_required_after_outage)
            self.assertTrue(eq.feed_health.needs_reconciliation())
            self.assertEqual(eq._backfilled_outage_syms, {"TECHM"})

            # During 429 cooldown: subsequent ticks make zero REST calls and entries remain strictly blocked
            t_cool = t0 + datetime.timedelta(seconds=150)
            for s in all_syms:
                q_rec = {"ltp": 1460.0 if s != "SENSEX" else 83820.0, "valid_depth": True, "spread": 0.2, "exchange_ts": t_cool.isoformat()}
                eq.on_live_tick(s, q_rec, t_cool, now_mono=250.0, defer_reconcile=True)
            self.assertFalse(eq.process_pending_reconciliation(t_cool, now_mono=250.0))
            self.assertEqual(rb.pos_calls, 1)
            self.assertEqual(rb.history_calls, ["TECHM", "TCS"])
            bar = Candle3m(timestamp=t_cool, open=1451.0, high=1456.0, low=1448.0, close=1453.0, volume=30000.0)
            ok_gate, _, rej = eq._plan_execution_and_gates("INFY", "LONG", eq.level_engines["INFY"].levels["PDL"], 1448.0, bar, t_cool)
            self.assertFalse(ok_gate)
            self.assertEqual(rej, "RECONCILIATION_REQUIRED")

            # Cooldown expires (still blocked BEFORE retry runs!), then automatic retry succeeds once for remaining symbols only
            rb.rate_limited = False
            rb.fail_history_on_sym = None
            t_ok = t0 + datetime.timedelta(seconds=165)
            # Even before retry executes, gate stays blocked
            ok_before, _, rej_before = eq._plan_execution_and_gates("INFY", "LONG", eq.level_engines["INFY"].levels["PDL"], 1448.0, bar, t_ok)
            self.assertFalse(ok_before)
            self.assertEqual(rej_before, "RECONCILIATION_REQUIRED")

            # Concurrency check: simulate concurrent process_pending_reconciliation calls during slow broker check -> only 1 runs
            gate_entered = threading.Event()
            release_gate = threading.Event()
            orig_pos2 = rb.get_positions

            def _slow_pos():
                gate_entered.set()
                release_gate.wait(timeout=2.0)
                return orig_pos2()

            rb.get_positions = _slow_pos
            results = []
            t_thread = threading.Thread(
                target=lambda: results.append(eq.process_pending_reconciliation(t_ok, now_mono=265.0))
            )
            t_thread.start()
            self.assertTrue(gate_entered.wait(timeout=1.0))
            self.assertFalse(eq.process_pending_reconciliation(t_ok, now_mono=265.0))
            release_gate.set()
            t_thread.join(timeout=3.0)
            self.assertEqual(results, [True])

            self.assertEqual(rb.pos_calls, 2)
            self.assertEqual(rb.ob_calls, 2)
            self.assertEqual(rb.history_calls, ["TECHM", "TCS", "TCS", "INFY", "HCLTECH"])
            self.assertFalse(eq.entry_blocked_unreconciled)
            self.assertFalse(eq.reconcile_required_after_outage)
            self.assertFalse(eq.feed_health.needs_reconciliation())
            self.assertEqual(eq._backfilled_outage_syms, set())
            self.assertEqual(len(rb.placed_orders), 0)

            # Subsequent live ticks make zero extra history or positionbook bursts
            t_next = t0 + datetime.timedelta(seconds=170)
            for s in all_syms:
                q_next = {"ltp": 1460.5 if s != "SENSEX" else 83825.0, "valid_depth": True, "spread": 0.2, "exchange_ts": t_next.isoformat()}
                eq.on_live_tick(s, q_next, t_next, now_mono=270.0)
            self.assertEqual(rb.pos_calls, 2)
            self.assertEqual(rb.history_calls, ["TECHM", "TCS", "TCS", "INFY", "HCLTECH"])

    def test_equity_restart_preserves_incomplete_outage_reconcile_until_completed(self):
        """Verifies pending outage reconciliation & partial backfill survive restart and stay fail-closed until completed."""
        with tempfile.TemporaryDirectory() as tmp:
            rb = _OutageAwareRootBroker()
            rb._analyze_mode = True
            t0 = datetime.datetime(2026, 12, 7, 10, 50, 0, tzinfo=IST)
            rb.hist_candles = [
                {"timestamp": "2026-12-07 09:15:00", "open": 1460.0, "high": 1472.0, "low": 1455.0, "close": 1468.0, "volume": 12000},
                {"timestamp": "2026-12-07 09:18:00", "open": 1468.0, "high": 1475.0, "low": 1462.0, "close": 1470.0, "volume": 11000},
            ]
            eq1 = EquitySweepEngine(
                broker=rb,
                watchlist=["TECHM", "TCS", "INFY", "HCLTECH"],
                exchange="NSE",
                state_path=os.path.join(tmp, "eq_state.json"),
                regime_path=os.path.join(tmp, "eq_regime.json"),
                telemetry_path=os.path.join(tmp, "eq_tel.jsonl"),
                pdh_pdl_cache_path=os.path.join(tmp, "eq_pdh_pdl.json"),
            )
            eq1._history_pace_sec = 0.0
            eq1.entry_blocked_unreconciled = True
            eq1.reconcile_required_after_outage = True
            eq1._pending_outage_sec = 95.0
            eq1._backfilled_outage_syms = {"TECHM"}
            eq1.save_state(now_dt=t0)

            # Restart while 429 cooldown is still active -> must preserve blocked + partial backfill state
            rb.rate_limited = True
            eq2 = EquitySweepEngine(
                broker=rb,
                watchlist=["TECHM", "TCS", "INFY", "HCLTECH"],
                exchange="NSE",
                state_path=os.path.join(tmp, "eq_state.json"),
                regime_path=os.path.join(tmp, "eq_regime.json"),
                telemetry_path=os.path.join(tmp, "eq_tel.jsonl"),
                pdh_pdl_cache_path=os.path.join(tmp, "eq_pdh_pdl.json"),
            )
            eq2._history_pace_sec = 0.0
            self.assertTrue(eq2.initialize_session(now_dt=t0 + datetime.timedelta(seconds=5), hydrate_history=True))
            self.assertTrue(eq2.entry_blocked_unreconciled)
            self.assertTrue(eq2.reconcile_required_after_outage)
            self.assertEqual(eq2._backfilled_outage_syms, {"TECHM"})
            bar = Candle3m(timestamp=t0 + datetime.timedelta(minutes=1), open=1451.0, high=1456.0, low=1448.0, close=1453.0, volume=30000.0)
            eq2.level_engines["INFY"].set_pdh_pdl(1500.0, 1450.0)
            eq2.level_engines["INFY"].lock_opening_range("TEST")
            ok_gate, _, rej = eq2._plan_execution_and_gates("INFY", "LONG", eq2.level_engines["INFY"].levels["PDL"], 1448.0, bar, t0)
            self.assertFalse(ok_gate)
            self.assertEqual(rej, "RECONCILIATION_REQUIRED")

            # Once cooldown clears, pending reconciliation finishes cleanly and clears blocked state
            rb.rate_limited = False
            self.assertTrue(eq2.process_pending_reconciliation(t0 + datetime.timedelta(seconds=70), now_mono=500.0))
            self.assertFalse(eq2.entry_blocked_unreconciled)
            self.assertFalse(eq2.reconcile_required_after_outage)
            self.assertFalse(eq2.startup_history_pending)
            self.assertEqual(eq2._backfilled_outage_syms, set())
            for s in ["TECHM", "TCS", "INFY", "HCLTECH"]:
                self.assertEqual(eq2.level_engines[s].orh, 1475.0)
                self.assertEqual(eq2.level_engines[s].orl, 1455.0)
                self.assertTrue(eq2.level_engines[s].or_locked)

    def test_equity_startup_429_deferred_hydration_auto_recovers_after_cooldown(self):
        """Verifies startup during active 429 defers history hydration, blocks entries, survives empty retries, and recovers ORH/ORL chronologically."""
        with tempfile.TemporaryDirectory() as tmp:
            rb = _OutageAwareRootBroker()
            rb._analyze_mode = True
            rb.rate_limited = True
            hist_calls = []
            morning_bars = [
                {"timestamp": "2026-12-07 09:15:00", "open": 1460.0, "high": 1480.0, "low": 1450.0, "close": 1472.0, "volume": 20000},
                {"timestamp": "2026-12-07 09:18:00", "open": 1472.0, "high": 1485.0, "low": 1465.0, "close": 1478.0, "volume": 18000},
                {"timestamp": "2026-12-07 11:12:00", "open": 1466.0, "high": 1471.0, "low": 1460.0, "close": 1469.0, "volume": 16000},
            ]
            orig_fetch = rb.fetch_intraday_history
            def _tracked_hist(sym, exch, interval="3m", start_date=None, end_date=None):
                hist_calls.append(sym)
                return orig_fetch(sym, exch, interval=interval, start_date=start_date, end_date=end_date)
            rb.fetch_intraday_history = _tracked_hist

            t_boot = datetime.datetime(2026, 12, 7, 11, 12, 36, tzinfo=IST)
            syms = ["TECHM", "TCS", "INFY", "HCLTECH"]
            eq = EquitySweepEngine(
                broker=rb,
                watchlist=syms,
                exchange="NSE",
                state_path=os.path.join(tmp, "eq_state.json"),
                regime_path=os.path.join(tmp, "eq_regime.json"),
                telemetry_path=os.path.join(tmp, "eq_tel.jsonl"),
                pdh_pdl_cache_path=os.path.join(tmp, "eq_pdh_pdl.json"),
            )
            eq._history_pace_sec = 0.0
            eq.max_spread_pct = 1.0
            self.assertTrue(
                eq.initialize_session(
                    pdh_pdl_override={s: {"pdh": 1500.0, "pdl": 1452.0} for s in syms},
                    now_dt=t_boot,
                    hydrate_history=True,
                )
            )
            self.assertTrue(eq.startup_history_pending)
            self.assertTrue(eq.reconcile_required_after_outage)
            self.assertTrue(eq.entry_blocked_unreconciled)
            self.assertEqual(hist_calls, [])
            for s in syms:
                self.assertFalse(eq.level_engines[s].or_locked)
                self.assertIsNone(eq.level_engines[s].orh)
                self.assertIsNone(eq.level_engines[s].orl)
                self.assertEqual(eq.level_engines[s].or_bar_count, 0)

            # Live ticks arrive with a short 1.5s quote recovery + a 3m bar closes at 11:15 while still pending
            t_tick = datetime.datetime(2026, 12, 7, 11, 15, 0, tzinfo=IST)
            for s in syms + ["SENSEX"]:
                exch = "BSE" if s == "SENSEX" else "NSE"
                rb.ws_quotes[(s, exch)] = {
                    "ltp": 83820.0 if s == "SENSEX" else 1468.0,
                    "valid_depth": True,
                    "spread": 0.2,
                    "exchange_ts": t_tick.isoformat(),
                }
                eq.on_live_tick(s, rb.ws_quotes[(s, exch)], t_tick, now_mono=100.0)
            eq.on_3m_bar_close(
                "TECHM",
                Candle3m(
                    timestamp=t_tick,
                    open=1468.0,
                    high=1473.0,
                    low=1464.0,
                    close=1470.0,
                    volume=15000.0,
                ),
                t_tick,
            )
            # OR must remain unlocked & entry blocked while startup history hydration is still pending
            self.assertFalse(eq.level_engines["TECHM"].or_locked)
            eq.level_engines["TECHM"].mark_level_used("PDH")

            # Cooldown expires, but OpenAlgo temporarily returns [] -> retry fails closed and stays pending
            rb.rate_limited = False
            rb.hist_candles = []
            self.assertFalse(eq.process_pending_reconciliation(t_tick + datetime.timedelta(seconds=2), now_mono=102.0))
            self.assertTrue(eq.startup_history_pending)
            self.assertTrue(eq.reconcile_required_after_outage)
            self.assertTrue(eq.entry_blocked_unreconciled)

            # Backoff elapses and OpenAlgo returns today's 3m bars -> recovers despite outage_sec < 60s
            rb.hist_candles = list(morning_bars)
            hist_calls.clear()
            t_ok = t_tick + datetime.timedelta(seconds=10)
            eq.feed_health._symbols["TECHM"]["reconcile_pending"] = True
            eq.feed_health._symbols["TECHM"]["last_outage_sec"] = 1.5
            self.assertTrue(eq.process_pending_reconciliation(t_ok, now_mono=110.0))
            self.assertFalse(eq.startup_history_pending)
            self.assertFalse(eq.reconcile_required_after_outage)
            self.assertFalse(eq.entry_blocked_unreconciled)
            self.assertFalse(eq.feed_health.needs_reconciliation())
            self.assertEqual(hist_calls, syms)
            for s in syms:
                le = eq.level_engines[s]
                self.assertEqual(le.orh, 1485.0)
                self.assertEqual(le.orl, 1450.0)
                self.assertEqual(le.or_bar_count, 2)
                self.assertTrue(le.or_locked)
                self.assertIsNotNone(le.levels.get("ORH"))
                self.assertIsNotNone(le.levels.get("ORL"))
            # TECHM preserved chronological candles (09:15..11:15) AND preserved used PDH flag
            self.assertEqual(
                [c.timestamp.strftime("%H:%M") for c in eq.level_engines["TECHM"].candles],
                ["09:15", "09:18", "11:12", "11:15"],
            )
            self.assertTrue(eq.level_engines["TECHM"].levels["PDH"].used)

            # Entry gate now permits valid setups
            q_ok_techm = {"ltp": 1468.0, "valid_depth": True, "spread": 0.1, "exchange_ts": t_ok.isoformat()}
            q_ok_sensex = {"ltp": 83820.0, "exchange_ts": t_ok.isoformat()}
            eq.on_live_tick("TECHM", q_ok_techm, t_ok, now_mono=110.5)
            eq.on_live_tick("SENSEX", q_ok_sensex, t_ok, now_mono=110.5)
            test_bar = Candle3m(timestamp=t_ok, open=1451.0, high=1456.0, low=1449.0, close=1455.0, volume=30000.0)
            ok_gate, _, rej = eq._plan_execution_and_gates("TECHM", "LONG", eq.level_engines["TECHM"].levels["PDL"], 1449.0, test_bar, t_ok)
            self.assertTrue(ok_gate, f"Expected entry gate allowed after full recovery, got {rej}")

    def test_equity_startup_history_pending_survives_restart_and_blocks_incomplete_or(self):
        """Verifies startup_history_pending persists across restart and incomplete ORH/ORL cannot pass entry gates."""
        with tempfile.TemporaryDirectory() as tmp:
            rb = _OutageAwareRootBroker()
            rb._analyze_mode = True
            rb.rate_limited = True
            t0 = datetime.datetime(2026, 12, 7, 10, 45, 0, tzinfo=IST)
            syms = ["TECHM", "TCS"]
            eq1 = EquitySweepEngine(
                broker=rb,
                watchlist=syms,
                exchange="NSE",
                state_path=os.path.join(tmp, "eq_state.json"),
                regime_path=os.path.join(tmp, "eq_regime.json"),
                telemetry_path=os.path.join(tmp, "eq_tel.jsonl"),
                pdh_pdl_cache_path=os.path.join(tmp, "eq_pdh_pdl.json"),
            )
            eq1._history_pace_sec = 0.0
            eq1.initialize_session(now_dt=t0, hydrate_history=True)
            self.assertTrue(eq1.startup_history_pending)

            # Second restart loads startup_history_pending from eq_state.json even before retry succeeds
            eq2 = EquitySweepEngine(
                broker=rb,
                watchlist=syms,
                exchange="NSE",
                state_path=os.path.join(tmp, "eq_state.json"),
                regime_path=os.path.join(tmp, "eq_regime.json"),
                telemetry_path=os.path.join(tmp, "eq_tel.jsonl"),
                pdh_pdl_cache_path=os.path.join(tmp, "eq_pdh_pdl.json"),
            )
            eq2._history_pace_sec = 0.0
            eq2.initialize_session(now_dt=t0 + datetime.timedelta(seconds=10), hydrate_history=True)
            self.assertTrue(eq2.startup_history_pending)
            self.assertTrue(eq2.reconcile_required_after_outage)
            self.assertTrue(eq2.entry_blocked_unreconciled)

            # Action #4 guard: even if reconciliation flags were cleared unexpectedly while OR is locked empty,
            # _plan_execution_and_gates must reject fail-closed with INCOMPLETE_OPENING_RANGE
            rb.rate_limited = False
            eq2.startup_history_pending = False
            eq2.reconcile_required_after_outage = False
            eq2.entry_blocked_unreconciled = False
            eq2.feed_health.mark_reconciled()
            eq2.level_engines["TECHM"].set_pdh_pdl(1500.0, 1450.0, ts=t0)
            eq2.level_engines["TECHM"].lock_opening_range("BROKEN_EMPTY_LOCK")
            q_live = {"ltp": 1453.0, "valid_depth": True, "spread": 0.1, "exchange_ts": t0.isoformat()}
            eq2.on_live_tick("TECHM", q_live, t0, now_mono=200.0)
            bar = Candle3m(timestamp=t0, open=1451.0, high=1455.0, low=1448.0, close=1453.0, volume=30000.0)
            ok_gate, _, rej = eq2._plan_execution_and_gates("TECHM", "LONG", eq2.level_engines["TECHM"].levels["PDL"], 1448.0, bar, t0)
            self.assertFalse(ok_gate)
            self.assertEqual(rej, "INCOMPLETE_OPENING_RANGE")
            self.assertTrue(eq2.startup_history_pending)
            self.assertTrue(eq2.entry_blocked_unreconciled)


if __name__ == "__main__":
    unittest.main()
