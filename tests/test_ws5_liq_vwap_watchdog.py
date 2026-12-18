from contextlib import redirect_stdout
from datetime import datetime
import io
import threading
import unittest

import broker_adapter
from engines.liquidity_vwap.live_runner import FeedHealthWatchdog


class _MockWSClient:
    def __init__(self, payload=None):
        self.payload = payload
        self.subs = []
        self.unsubs = []
        self.multiquote_calls = 0

    def get_quotes(self, symbol, exchange):
        return self.payload

    def subscribe_quote(self, instruments):
        self.subs.append(instruments)
        return True

    def unsubscribe_quote(self, instruments):
        self.unsubs.append(instruments)
        return True

    def multiquotes(self, symbols):
        self.multiquote_calls += 1
        return {"status": "error", "message": "429 Too Many Requests"}


class _MockRootBroker:
    def __init__(self):
        self.mode = "OPENALGO"
        self.ws_connected = True
        self.ws_ltp = 25600.0
        self.ws_tick_ts = 100.0
        self.ws_age = 0.0
        self.rate_limited = False
        self.resub_calls = 0
        self.rest_calls = 0

    def is_rate_limited(self):
        return self.rate_limited

    def get_ws_last_tick_ts(self, symbol, exchange):
        return self.ws_tick_ts

    def get_ws_tick_age(self, symbol, exchange, now_mono=None):
        return self.ws_age

    def resubscribe_quote(self, symbol, exchange, cooldown_sec=30.0):
        self.resub_calls += 1
        return True

    def get_quote(self, symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=False):
        if allow_rest and not self.rate_limited:
            self.rest_calls += 1
        return None


class _MockBridge:
    def __init__(self, root_broker):
        self.offline_sim = False
        self.root_broker = root_broker
        self.ws_return = None

    def is_rate_limited(self):
        return self.root_broker.is_rate_limited()

    def fetch_ws_ltp(self, symbol, exchange):
        return self.ws_return


class TestWS5LiqVWAPWatchdog(unittest.TestCase):
    def test_broker_adapter_ws_tick_age_and_resubscribe_cooldown(self):
        ba = broker_adapter.BrokerAdapter.__new__(broker_adapter.BrokerAdapter)
        ba.mode = "OPENALGO"
        ba.ws_connected = True
        ba.subscribed = {("NIFTY", "NSE_INDEX")}
        ba._sub_lock = threading.Lock()
        ba._quote_lock = threading.Lock()
        ba._quote_cache = {}
        ba._ws_quotes = {}
        ba._ws_last_valid_ts = {}
        ba._last_resub_ts = {}
        ba._last_rest_quote_ts = 0.0
        ba._rate_limit_until = 0.0
        ba.client = _MockWSClient(
            payload={"quote": {"NSE_INDEX": {"NIFTY": {"ltp": 25610.0, "timestamp": "10:15:01", "bid": 25609, "ask": 25611}}}}
        )

        q = ba._try_ws_quote("NIFTY", "NSE_INDEX", max_age_sec=15.0)
        self.assertIsNotNone(q)
        self.assertEqual(q["ltp"], 25610.0)
        age = ba.get_ws_tick_age("NIFTY", "NSE_INDEX")
        self.assertIsNotNone(age)
        self.assertLess(age, 2.0)

        # Controlled resubscription respects 30s cooldown
        self.assertTrue(ba.resubscribe_quote("NIFTY", "NSE_INDEX", cooldown_sec=30.0))
        self.assertFalse(ba.resubscribe_quote("NIFTY", "NSE_INDEX", cooldown_sec=30.0))
        self.assertEqual(len(ba.client.unsubs), 1)
        self.assertEqual(len(ba.client.subs), 1)

    def test_watchdog_logs_feed_stale_blocks_stale_cache_and_respects_60s_rest_cooldown(self):
        rb = _MockRootBroker()
        bridge = _MockBridge(rb)
        wd = FeedHealthWatchdog(stale_threshold_sec=30.0, resubscribe_cooldown_sec=30.0, rest_cooldown_sec=60.0)
        mkt_dt = datetime(2026, 12, 2, 10, 30, 0)

        # 1. Fresh tick arrives at t=100
        bridge.ws_return = 25610.0
        rb.ws_tick_ts = 100.0
        ltp, ok = wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, mkt_dt, now_mono=100.0)
        self.assertTrue(ok)
        self.assertEqual(ltp, 25610.0)

        # 2. Between 15s and 30s (e.g., age=20s): WS returns None -> blocked without false STALE log
        bridge.ws_return = None
        rb.ws_age = 20.0
        ltp, ok = wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, mkt_dt, now_mono=120.0)
        self.assertFalse(ok)
        self.assertIsNone(ltp)
        self.assertFalse(wd.get_record("NIFTY", "NSE_INDEX")["stale"])

        # 3. At age=31s (>=30s): logs [FEED STALE], blocks updates, resubscribes, does 1 REST probe
        rb.ws_age = 31.0
        buf = io.StringIO()
        with redirect_stdout(buf):
            ltp, ok = wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, mkt_dt, now_mono=131.0)
        self.assertFalse(ok)
        self.assertIsNone(ltp)
        self.assertTrue(wd.get_record("NIFTY", "NSE_INDEX")["stale"])
        self.assertIn("[FEED STALE]", buf.getvalue())
        self.assertIn("NIFTY", buf.getvalue())
        self.assertIn("31.0s", buf.getvalue())
        self.assertEqual(rb.resub_calls, 1)
        self.assertEqual(rb.rest_calls, 1)

        # 4. At +15s (now=146s) and +30s (now=161s): MUST NOT do a 15s REST poll bypass (< 60s cooldown)
        rb.ws_age = 46.0
        wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, mkt_dt, now_mono=146.0)
        rb.ws_age = 61.0
        wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, mkt_dt, now_mono=161.0)
        self.assertEqual(rb.rest_calls, 1)

        # 5. If global 429 cooldown is active at >= 60s, STILL skips REST
        rb.rate_limited = True
        rb.ws_age = 95.0
        wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, mkt_dt, now_mono=195.0)
        self.assertEqual(rb.rest_calls, 1)

        # 6. Old WS tick timestamp <= stale_since must NOT resume; new WS tick > stale_since DOES resume
        bridge.ws_return = 25620.0
        rb.ws_tick_ts = 100.0  # older than stale_since (131.0)
        ltp, ok = wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, mkt_dt, now_mono=200.0)
        self.assertFalse(ok)

        rb.ws_tick_ts = 205.0  # fresh WS tick confirmed after stale_since
        ltp, ok = wd.poll_fresh_ltp("NIFTY", "NSE_INDEX", bridge, mkt_dt, now_mono=205.0)
        self.assertTrue(ok)
        self.assertEqual(ltp, 25620.0)
        self.assertFalse(wd.get_record("NIFTY", "NSE_INDEX")["stale"])


if __name__ == "__main__":
    unittest.main()
