import datetime
import os
import sys
import threading
import types
import unittest
from unittest import mock

import broker_adapter
from engines.liquidity_vwap.engine import LiquidityVWAPEngine, SharedBrokerBridge
from engines.liquidity_vwap.live_runner import FeedHealthWatchdog
from engines.liquidity_vwap.models import EngineConfig
from engines.equity_intraday.engine import EquitySweepEngine
from engines.options_momentum import engine as opts_engine


class _FakeOpenAlgoSDK:
    """Fake openalgo.api client capturing timeout kwargs and simulating SDK WS/REST failures."""

    last_init_kwargs = None

    def __init__(self, **kwargs):
        _FakeOpenAlgoSDK.last_init_kwargs = dict(kwargs)
        self.timeout = kwargs.get("timeout")
        self.connected = True
        self.authenticated = True
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.sub_calls = []
        self.placeorder_calls = 0
        self.modifyorder_calls = 0
        self.timeout_mode = False
        self.fail_auth_on_connect = False

    def connect(self):
        self.connect_calls += 1
        if self.fail_auth_on_connect:
            self.connected = True
            self.authenticated = False
            return False
        self.connected = True
        self.authenticated = True
        return True

    def disconnect(self):
        self.disconnect_calls += 1
        self.connected = False
        self.authenticated = False

    def subscribe_quote(self, payload):
        self.sub_calls.append(list(payload))
        return True

    def unsubscribe_quote(self, payload):
        return True

    def get_quotes(self, symbol, exchange):
        if self.timeout_mode:
            return None
        return {"quote": {exchange: {symbol: {"ltp": 25600.0, "timestamp": "10:30:00", "bid": 25599, "ask": 25601}}}}

    def positionbook(self):
        if self.timeout_mode:
            return {"status": "error", "message": "Request timed out.", "error_type": "timeout_error"}
        return {"status": "success", "data": []}

    def orderbook(self):
        if self.timeout_mode:
            return {"status": "error", "message": "Request timed out.", "error_type": "timeout_error"}
        return {"status": "success", "data": {"orders": []}}

    def multiquotes(self, symbols):
        if self.timeout_mode:
            return {"status": "error", "message": "Request timed out.", "error_type": "timeout_error"}
        return {"status": "success", "results": []}

    def history(self, **kwargs):
        if self.timeout_mode:
            return {"status": "error", "message": "Request timed out.", "error_type": "timeout_error"}
        return {"status": "success", "data": []}

    def placeorder(self, **kwargs):
        self.placeorder_calls += 1
        if self.timeout_mode:
            return {"status": "error", "message": "Request timed out.", "error_type": "timeout_error"}
        return {"status": "success", "orderid": f"SDK-{self.placeorder_calls}"}

    def modifyorder(self, **kwargs):
        self.modifyorder_calls += 1
        if self.timeout_mode:
            return {"status": "error", "message": "Request timed out.", "error_type": "timeout_error"}
        return {"status": "success", "orderid": kwargs.get("order_id", "")}

    def cancelorder(self, **kwargs):
        if self.timeout_mode:
            return {"status": "error", "message": "Request timed out.", "error_type": "timeout_error"}
        return {"status": "success"}

    def analyzerstatus(self):
        return {"status": "success", "data": {"analyze_mode": True, "mode": "analyze"}}


def _make_adapter_with_sdk(sdk_client):
    ba = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
    ba.mode = "OPENALGO"
    ba.client = sdk_client
    ba.ws_connected = True
    ba.subscribed = {("NIFTY", "NSE_INDEX")}
    ba._sub_lock = threading.Lock()
    ba._quote_lock = threading.Lock()
    ba._order_lock = threading.Lock()
    ba._reconnect_lock = threading.Lock()
    ba._quote_cache = {}
    ba._ws_quotes = {}
    ba._ws_last_valid_ts = {}
    ba._last_resub_ts = {}
    ba._last_rest_quote_ts = 0.0
    ba._rate_limit_until = 0.0
    ba._rate_limit_lock_path = None
    ba._ws_reconnect_attempts = 0
    ba._ws_next_reconnect_mono = 0.0
    ba._ws_conn_generation = 1
    ba._ws_replayed_generation = 1
    ba._last_ws_connect_err = None
    ba._rest_timeout_sec = 8.0
    ba._analyze_mode_cache = True
    ba._analyze_mode_checked_ts = 0.0
    return ba


class TestRound6AConnectivity(unittest.TestCase):
    def test_r6_01_broker_adapter_configures_bounded_8s_rest_timeout_and_handles_timeouts_safely(self):
        """Verifies openalgo.api is created with timeout=8.0 and all REST endpoints handle timeout_error safely."""
        fake_mod = types.SimpleNamespace(api=_FakeOpenAlgoSDK)
        with mock.patch.dict(sys.modules, {"openalgo": fake_mod}), mock.patch.object(
            broker_adapter.config, "MODE", "OPENALGO"
        ):
            ba = broker_adapter.BrokerAdapter()
            self.assertIsNotNone(_FakeOpenAlgoSDK.last_init_kwargs)
            self.assertEqual(_FakeOpenAlgoSDK.last_init_kwargs.get("timeout"), 8.0)
            self.assertTrue(ba.is_ws_healthy())

            # Inject REST timeouts across every broker endpoint
            ba.client.timeout_mode = True
            ba._rate_limit_lock_path = None
            self.assertIsNone(ba.get_positions())
            self.assertIsNone(ba.get_orderbook())
            self.assertEqual(ba.fetch_intraday_history("TCS", "NSE", "3m"), [])

            # Order placement, modification, cancellation timeout safely with zero duplicate submits
            self.assertIsNone(ba.place_market_order("TCS", "NSE", "BUY", 10, ltp=3500.0))
            self.assertEqual(ba.client.placeorder_calls, 1)
            self.assertIsNone(ba.place_limit_order("TCS", "NSE", "BUY", 10, 3495.0))
            self.assertEqual(ba.client.placeorder_calls, 2)
            mod_r = ba.modify_order("ORD-1", "TCS", "NSE", "BUY", 10, 3496.0)
            self.assertEqual(mod_r.get("status"), "error")
            self.assertEqual(ba.client.modifyorder_calls, 1)
            can_r = ba.cancel_order("ORD-1")
            self.assertEqual(can_r.get("status"), "error")
            self.assertIsNone(ba.get_quote("INFY", "NSE", allow_rest=True, for_order_entry=True))

    def test_r6_03_ws_desync_ping_pong_timeout_and_auth_failure_recovery(self):
        """Simulates ping/pong drop (connected=False) and auth failure (authenticated=False) while ws_connected was True."""
        sdk = _FakeOpenAlgoSDK()
        ba = _make_adapter_with_sdk(sdk)
        self.assertTrue(ba.is_ws_healthy())

        # 1. Ping/pong timeout on SDK while cached ws_connected is still True
        sdk.connected = False
        sdk.authenticated = False
        self.assertFalse(ba.is_ws_healthy())
        self.assertFalse(ba.ws_connected)
        self.assertIsNone(ba._try_ws_quote("NIFTY", "NSE_INDEX"))

        # 2. Authentication failure during reconnect keeps ws_connected=False and triggers no replay
        sdk.fail_auth_on_connect = True
        sub_count_before = len(sdk.sub_calls)
        self.assertFalse(ba.maybe_reconnect_ws(now_mono=100.0))
        self.assertFalse(ba.ws_connected)
        self.assertEqual(len(sdk.sub_calls), sub_count_before)

        # 3. Backoff active (< 102.0) blocks duplicate connect calls; when cleared & auth fixed, recovers cleanly once
        sdk.fail_auth_on_connect = False
        self.assertFalse(ba.maybe_reconnect_ws(now_mono=101.0))
        self.assertTrue(ba.resubscribe_quote("NIFTY", "NSE_INDEX", cooldown_sec=30.0, now_mono=103.0))
        self.assertTrue(ba.is_ws_healthy())
        self.assertEqual(len(sdk.sub_calls), sub_count_before + 1)
        self.assertEqual(sdk.sub_calls[-1], [{"symbol": "NIFTY", "exchange": "NSE_INDEX"}])

        # Calling _replay_subscriptions again on same connection generation does NOT duplicate subscriptions
        self.assertTrue(ba._replay_subscriptions())
        self.assertEqual(len(sdk.sub_calls), sub_count_before + 1)

    def test_r6_03_watchdog_detects_sdk_desync_and_recovers_once_without_duplicate_subs(self):
        """Verifies FeedHealthWatchdog uses is_ws_healthy() to detect stale ws_connected=True and replay once."""
        sdk = _FakeOpenAlgoSDK()
        ba = _make_adapter_with_sdk(sdk)
        cfg = EngineConfig(paper_mode=False, quote_cooldown_sec=0.0)
        bridge = SharedBrokerBridge(cfg=cfg, root_broker=ba, offline_sim=False)
        wd = FeedHealthWatchdog(stale_threshold_sec=30.0, resubscribe_cooldown_sec=30.0, rest_cooldown_sec=60.0)
        now_dt = datetime.datetime(2026, 12, 6, 10, 35, 0)
        wd.mark_initialized("NIFTY", "NSE_INDEX", now_mono=100.0)

        # Live WS works
        ltp, ok = wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, now_dt, now_mono=100.0)
        self.assertTrue(ok)
        self.assertEqual(ltp, 25600.0)

        # SDK drops socket silently (cached ws_connected was True)
        sdk.connected = False
        sdk.authenticated = False
        # maybe_reconnect_ws runs automatically when poll_fresh_ltp detects is_ws_healthy()==False
        ltp2, ok2 = wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, now_dt, now_mono=105.0)
        self.assertTrue(ok2)
        self.assertTrue(ba.ws_connected)
        self.assertEqual(sdk.connect_calls, 1)
        self.assertEqual(len(sdk.sub_calls), 1)

    def test_r6_01_lost_order_response_and_delayed_timeout_prevent_duplicate_buy_or_sell(self):
        """Verifies lost/timed-out BUY and SELL responses enter ambiguous reconciliation without duplicate orders."""
        from engines.liquidity_vwap.models import EngineState, LiquidityType, Position

        sdk = _FakeOpenAlgoSDK()
        ba = _make_adapter_with_sdk(sdk)
        cfg = EngineConfig(
            paper_mode=False,
            quote_cooldown_sec=0.0,
            state_path="logs/test_r6_01_state.json",
            telemetry_log_path="logs/test_r6_01_telemetry.jsonl",
        )
        bridge = SharedBrokerBridge(cfg=cfg, root_broker=ba, offline_sim=False)

        # 1. Lost BUY response (timeout_error from SDK): status becomes submission_unknown -> UNKNOWN, zero retries
        sdk.timeout_mode = True
        entry_resp = bridge.place_entry_order("NIFTY08DEC2625600CE", "NFO", 65, 140.0)
        self.assertEqual(entry_resp.get("status"), "submission_unknown")
        self.assertEqual(sdk.placeorder_calls, 1)
        status, fill_qty, _, _ = bridge.reconcile_entry_order(
            entry_resp, "NIFTY08DEC2625600CE", "NFO", 65, 140.0
        )
        self.assertEqual(status, "UNKNOWN")
        self.assertEqual(fill_qty, 0)
        self.assertEqual(sdk.placeorder_calls, 1)

        # 2. Lost SELL response on LIQ_VWAP engine: marks EXIT_SUBMISSION_UNKNOWN and second _exit_position call does NOT re-send SELL
        sdk.timeout_mode = False
        eng = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name="NIFTY", expiry_str="08DEC26")
        eng.state = EngineState.IN_POSITION
        eng.position = Position(
            trade_id="T-R6-01",
            index_name="NIFTY",
            option_symbol="NIFTY08DEC2625600CE",
            option_type="CE",
            qty=65,
            entry_time=datetime.datetime(2026, 12, 6, 10, 30, 0),
            option_entry=140.0,
            option_sl=120.0,
            option_target=180.0,
            index_stop_level=25560.0,
            risk_per_unit=20.0,
            liq_type=LiquidityType.PDL,
        )
        sdk.timeout_mode = True
        eng._exit_position(
            reason="TIME_STOP",
            pre_fetched_ltp=138.0,
            exit_ts=datetime.datetime(2026, 12, 6, 10, 45, 0),
        )
        self.assertEqual(eng.state, EngineState.EXIT_SUBMISSION_UNKNOWN)
        self.assertTrue(eng.position.exit_submission_unknown)
        self.assertEqual(sdk.placeorder_calls, 2)

        # Retry _exit_position while timeout persists: must reconcile instead of issuing another SELL
        eng._exit_position(
            reason="TIME_STOP",
            pre_fetched_ltp=138.0,
            exit_ts=datetime.datetime(2026, 12, 6, 10, 46, 0),
        )
        self.assertEqual(sdk.placeorder_calls, 2)

        # 3. Delayed HTTP response against a slow local HTTP server fails within bounded REST timeout (0.4s << 120s)
        import http.server
        import socketserver
        import time as _time
        import openalgo

        class _SlowHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                _time.sleep(1.2)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"success","data":[]}')

            def log_message(self, format, *args):
                return

        srv = socketserver.TCPServer(("127.0.0.1", 0), _SlowHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.handle_request, daemon=True)
        t.start()
        try:
            bounded_client = openalgo.api(api_key="test", host=f"http://127.0.0.1:{port}", timeout=0.4)
            ba_slow = _make_adapter_with_sdk(bounded_client)
            ba_slow._rest_timeout_sec = 0.4
            t0 = _time.monotonic()
            pos_res = ba_slow.get_positions()
            elapsed = _time.monotonic() - t0
            self.assertIsNone(pos_res)
            self.assertLess(elapsed, 1.0)
        finally:
            srv.server_close()
            for tmp_p in ("logs/test_r6_01_state.json", "logs/test_r6_01_telemetry.jsonl"):
                if os.path.exists(tmp_p):
                    os.remove(tmp_p)


if __name__ == "__main__":
    unittest.main()
