import datetime
import math
import unittest
from zoneinfo import ZoneInfo

from engines.equity_intraday.engine import (
    FEED_DEAD,
    FEED_LIVE,
    FEED_RECOVERING,
    FEED_STALE,
    EquityFeedHealthMachine,
    _verify_protective_exit,
)

IST = ZoneInfo("Asia/Kolkata")


class _DummyLock:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _MockClient:
    def __init__(self, order_status="complete", net_qty=0):
        self.order_status = order_status
        self.net_qty = net_qty

    def orderstatus(self, order_id, strategy="V1_Equity_Intraday_Engine"):
        return {"status": "success", "data": {"orderid": order_id, "order_status": self.order_status}}

    def openposition(self, strategy, symbol, exchange, product):
        return {"status": "success", "data": {"symbol": symbol, "netqty": self.net_qty}}


class _MockBroker:
    def __init__(self, mode="OPENALGO", rate_limited=False, probe_quote=None, client=None):
        self.mode = mode
        self.ws_connected = True
        self._sub_lock = _DummyLock()
        self.subscribed = {("INFY", "NSE")}
        self.ensured = []
        self.rest_calls = 0
        self._rate_limited = rate_limited
        self._probe_quote = probe_quote
        self.client = client

    def is_rate_limited(self):
        return self._rate_limited

    def ensure_subscribed(self, sym, exchange):
        self.subscribed.add((sym, exchange))
        self.ensured.append((sym, exchange))

    def get_quote(self, sym, exchange, advance_sim=False, allow_rest=False, for_order_entry=False):
        if allow_rest:
            self.rest_calls += 1
            return self._probe_quote
        return None


class TestWS2EquityFeedHealth(unittest.TestCase):
    def test_rejects_invalid_and_stale_ticks_and_tracks_timestamps(self):
        fm = EquityFeedHealthMachine(["INFY"], stale_threshold_sec=15.0)
        t0 = datetime.datetime(2026, 11, 30, 11, 36, 0, tzinfo=IST)

        # Valid live tick with exchange_ts
        st = fm.process_quote(
            "INFY",
            {"ltp": 1179.7, "exchange_ts": "2026-11-30 11:35:58"},
            now_ist=t0,
            now_mono=100.0,
        )
        self.assertEqual(st, FEED_LIVE)
        self.assertTrue(fm.is_live("INFY"))
        rec = fm.get_record("INFY")
        self.assertEqual(rec["last_local_recv_ts"], t0)
        self.assertEqual(rec["last_exchange_ts"], datetime.datetime(2026, 11, 30, 11, 35, 58, tzinfo=IST))

        # Invalid ticks must flip LIVE -> STALE and block is_live()
        for bad_q in (
            None,
            {"ltp": 0.0},
            {"ltp": -10.5},
            {"ltp": float("nan")},
            {"ltp": math.inf},
            {"ltp": 1180.0, "stale_cache": True},
            {"ltp": 1180.0, "exchange_ts": "2026-11-30 11:35:00"},  # > 15s stale exchange ts
        ):
            st = fm.process_quote("INFY", bad_q, now_ist=t0, now_mono=102.0)
            self.assertEqual(st, FEED_STALE)
            self.assertFalse(fm.is_live("INFY"))

    def test_recovery_via_approved_path_and_rate_limit_respect(self):
        fm = EquityFeedHealthMachine(
            ["INFY"],
            stale_threshold_sec=15.0,
            dead_timeout_sec=35.0,
            recovery_cooldown_sec=5.0,
            max_recovery_attempts=3,
        )
        t0 = datetime.datetime(2026, 11, 30, 11, 36, 0, tzinfo=IST)
        fm.process_quote("INFY", {"ltp": 1179.7}, now_ist=t0, now_mono=100.0)

        # Drop tick -> STALE
        self.assertEqual(fm.process_quote("INFY", None, now_ist=t0, now_mono=105.0), FEED_STALE)

        # Rate-limited broker: must enter RECOVERING via WS resubscribe but skip REST probe
        rl_broker = _MockBroker(rate_limited=True, client=_MockClient())
        st = fm.attempt_recovery("INFY", rl_broker, "NSE", now_ist=t0, now_mono=106.0)
        self.assertEqual(st, FEED_RECOVERING)
        self.assertEqual(rl_broker.rest_calls, 0)
        self.assertEqual(len(rl_broker.ensured), 1)

        # Non-rate-limited broker returns fresh quote -> recovers to FEED_LIVE
        ok_broker = _MockBroker(
            rate_limited=False,
            probe_quote={"ltp": 1180.2, "exchange_ts": "2026-11-30 11:36:12"},
            client=_MockClient(),
        )
        t1 = datetime.datetime(2026, 11, 30, 11, 36, 15, tzinfo=IST)
        st = fm.attempt_recovery("INFY", ok_broker, "NSE", now_ist=t1, now_mono=112.0)
        self.assertEqual(st, FEED_LIVE)
        self.assertEqual(ok_broker.rest_calls, 1)
        self.assertTrue(fm.is_live("INFY"))

    def test_persistent_dead_feed_transitions_to_feed_dead(self):
        fm = EquityFeedHealthMachine(
            ["INFY"],
            stale_threshold_sec=15.0,
            dead_timeout_sec=30.0,
            recovery_cooldown_sec=5.0,
            max_recovery_attempts=3,
        )
        t0 = datetime.datetime(2026, 11, 30, 11, 36, 0, tzinfo=IST)
        fm.process_quote("INFY", {"ltp": 1179.7}, now_ist=t0, now_mono=100.0)
        broker = _MockBroker(rate_limited=False, probe_quote=None)

        self.assertEqual(fm.process_quote("INFY", None, now_ist=t0, now_mono=101.0), FEED_STALE)
        self.assertEqual(fm.attempt_recovery("INFY", broker, "NSE", now_ist=t0, now_mono=102.0), FEED_RECOVERING)
        self.assertEqual(fm.attempt_recovery("INFY", broker, "NSE", now_ist=t0, now_mono=110.0), FEED_RECOVERING)
        # 3rd attempt past 30s stale threshold -> FEED_DEAD
        self.assertEqual(fm.attempt_recovery("INFY", broker, "NSE", now_ist=t0, now_mono=135.0), FEED_DEAD)
        self.assertFalse(fm.is_live("INFY"))

    def test_verify_protective_exit_requires_order_and_broker_position_flat(self):
        # 1. Rejected order response
        b_ok = _MockBroker(client=_MockClient(order_status="complete", net_qty=0))
        ok, _ = _verify_protective_exit(b_ok, "INFY", "NSE", None)
        self.assertFalse(ok)

        # 2. Order status still open/rejected
        b_open = _MockBroker(client=_MockClient(order_status="rejected", net_qty=0))
        ok, msg = _verify_protective_exit(b_open, "INFY", "NSE", {"status": "success", "orderid": "ORD1"})
        self.assertFalse(ok)
        self.assertIn("rejected", msg)

        # 3. Position still open at broker (netqty != 0)
        b_pos = _MockBroker(client=_MockClient(order_status="complete", net_qty=21))
        ok, msg = _verify_protective_exit(b_pos, "INFY", "NSE", {"status": "success", "orderid": "ORD2"})
        self.assertFalse(ok)
        self.assertIn("netqty=21", msg)

        # 4. Complete + netqty == 0 -> verified!
        ok, msg = _verify_protective_exit(b_ok, "INFY", "NSE", {"status": "success", "orderid": "ORD3"})
        self.assertTrue(ok)
        self.assertIn("VERIFIED:ORD3", msg)

        # 5. Simulation mode passes cleanly
        b_sim = _MockBroker(mode="SIMULATION")
        ok, _ = _verify_protective_exit(b_sim, "INFY", "NSE", {"status": "success", "orderid": "SIM-123"})
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
