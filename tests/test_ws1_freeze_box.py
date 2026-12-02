import datetime
import io
import unittest
from contextlib import redirect_stdout
from zoneinfo import ZoneInfo

from engines.equity_intraday.engine import (
    FreezeBoxManager,
    _parse_candle_ts_ist,
    hydrate_symbol_history,
)

IST = ZoneInfo("Asia/Kolkata")


def _make_bar(ts_str, high, low, open_px=None, close_px=None, volume=10000.0):
    o = open_px if open_px is not None else round((high + low) / 2.0, 2)
    c = close_px if close_px is not None else round((high + low) / 2.0, 2)
    return {
        "timestamp": ts_str,
        "open": o,
        "high": high,
        "low": low,
        "close": c,
        "volume": volume,
    }


def _build_full_freeze_bars(day_str="2026-12-02", base_low=1000.0, base_high=1020.0):
    bars = []
    start = datetime.datetime.strptime(f"{day_str} 10:15:00", "%Y-%m-%d %H:%M:%S")
    for i in range(15):  # 10:15 .. 10:57
        ts = (start + datetime.timedelta(minutes=3 * i)).strftime("%Y-%m-%d %H:%M:%S")
        h = base_high if i == 14 else base_high - 5.0  # put extreme on final 10:57 bar
        l = base_low if i == 0 else base_low + 5.0     # put extreme on first 10:15 bar
        bars.append(_make_bar(ts, high=h, low=l))
    return bars


class TestWS1FreezeBox(unittest.TestCase):
    def test_ist_window_boundaries_and_timezone_normalization(self):
        fb = FreezeBoxManager("INFY")
        # 10:12 IST -> excluded (PRE_BOX)
        self.assertEqual(fb.process_candle(_make_bar("2026-12-02 10:12:00", 1500.0, 900.0)), "PRE_BOX")
        # 04:45:00Z == 10:15:00 IST -> included
        self.assertEqual(fb.process_candle(_make_bar("2026-12-02T04:45:00Z", 1012.0, 1001.0)), "ADDED_TO_BOX")
        # 10:57:00+05:30 -> included
        self.assertEqual(fb.process_candle(_make_bar("2026-12-02T10:57:00+05:30", 1025.0, 1004.0)), "ADDED_TO_BOX")
        # 11:00:00 IST -> excluded from box and triggers lock
        self.assertEqual(fb.process_candle(_make_bar("2026-12-02 11:00:00", 1200.0, 800.0)), "POST_LOCK")

        self.assertTrue(fb.locked)
        self.assertEqual(fb.base_high, 1025.0)
        self.assertEqual(fb.base_low, 1001.0)
        self.assertEqual(len(fb.freeze_candle_ts), 2)

    def test_lock_ignores_late_and_duplicate_candles(self):
        fb = FreezeBoxManager("TCS")
        bars = _build_full_freeze_bars(base_low=3500.0, base_high=3520.0)
        for b in bars:
            status = fb.process_candle(b, allow_auto_lock=False)
            self.assertEqual(status, "ADDED_TO_BOX")

        self.assertTrue(fb.lock("11:00:00_IST"))
        self.assertTrue(fb.can_trade())
        self.assertEqual(fb.base_high, 3520.0)
        self.assertEqual(fb.base_low, 3500.0)

        # Duplicate 10:57 candle with wider extreme must be ignored
        dup_status = fb.process_candle(_make_bar("2026-12-02 10:57:00", 3999.0, 3100.0))
        self.assertEqual(dup_status, "DUPLICATE")
        # Late unseen 10:31 candle arriving post-lock must not mutate bounds
        late_status = fb.process_candle(_make_bar("2026-12-02 10:31:00", 3999.0, 3100.0))
        self.assertEqual(late_status, "IGNORED_LOCKED")
        self.assertEqual(fb.base_high, 3520.0)
        self.assertEqual(fb.base_low, 3500.0)

    def test_post_1100_restart_reconstructs_full_history(self):
        hist = [
            _make_bar("2026-12-02 09:15:00", 2500.0, 2400.0),
            *_build_full_freeze_bars(base_low=2480.0, base_high=2505.0),
            _make_bar("2026-12-02 11:03:00", 2520.0, 2495.0),
        ]

        class MockBroker:
            def fetch_intraday_history(self, sym, exchange, interval="3m"):
                return hist

        now_ist = datetime.datetime(2026, 12, 2, 11, 12, 0, tzinfo=IST)
        bars, _, _, vwap, bh, bl, fb = hydrate_symbol_history(
            MockBroker(), "RELIANCE", "NSE", now_ist=now_ist
        )
        self.assertEqual(len(bars), 17)
        self.assertTrue(fb.locked)
        self.assertFalse(fb.blocked)
        self.assertTrue(fb.can_trade())
        self.assertEqual(bh, 2505.0)
        self.assertEqual(bl, 2480.0)
        self.assertGreater(vwap, 0.0)

    def test_post_1100_restart_blocks_on_insufficient_history(self):
        # Only 3 bars in [10:15, 11:00) on a post-11:00 restart -> must block entries
        hist = _build_full_freeze_bars()[:3]

        class MockBroker:
            def fetch_intraday_history(self, sym, exchange, interval="3m"):
                return hist

        now_ist = datetime.datetime(2026, 12, 2, 11, 15, 0, tzinfo=IST)
        buf = io.StringIO()
        with redirect_stdout(buf):
            _, _, _, _, _, _, fb = hydrate_symbol_history(
                MockBroker(), "INFY", "NSE", now_ist=now_ist
            )
        self.assertTrue(fb.locked)
        self.assertTrue(fb.blocked)
        self.assertFalse(fb.can_trade())
        self.assertIn("FREEZE BOX BLOCKED", buf.getvalue())

    def test_pre_1100_restart_stays_unlocked_and_locks_at_1100(self):
        bars = _build_full_freeze_bars(base_low=1850.0, base_high=1875.0)
        fb = FreezeBoxManager("INFY")
        # Restart at 10:36 IST with first 7 bars (10:15..10:33)
        now_ist = datetime.datetime(2026, 12, 2, 10, 36, 0, tzinfo=IST)
        fb.reconstruct_from_history(bars[:7], now_ist=now_ist)
        self.assertFalse(fb.locked)
        self.assertFalse(fb.can_trade())

        # Collect remaining bars up to 10:57
        for b in bars[7:]:
            self.assertEqual(fb.process_candle(b), "ADDED_TO_BOX")
        self.assertFalse(fb.locked)

        # 11:00:00 bar arrives -> locks immediately
        self.assertEqual(fb.process_candle(_make_bar("2026-12-02 11:00:00", 1880.0, 1870.0)), "POST_LOCK")
        self.assertTrue(fb.locked)
        self.assertTrue(fb.can_trade())
        self.assertEqual(fb.base_high, 1875.0)
        self.assertEqual(fb.base_low, 1850.0)

    def test_parse_candle_ts_ist_formats(self):
        dt = _parse_candle_ts_ist("2026-12-02 10:15:00")
        self.assertEqual(dt.tzinfo, IST)
        self.assertEqual(dt.hour, 10)
        self.assertEqual(dt.minute, 15)


if __name__ == "__main__":
    unittest.main()
