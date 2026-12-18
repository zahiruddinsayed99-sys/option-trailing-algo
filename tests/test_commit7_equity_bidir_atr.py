import datetime
import io
import unittest
from contextlib import redirect_stdout
from zoneinfo import ZoneInfo

import config
from engines.equity_intraday.engine import check_volume_surge, evaluate_breakout_signal
from engines.equity_intraday.screener import (
    compute_atr,
    is_atr_exhausted,
    select_trending_sensex_stocks,
)

IST = ZoneInfo("Asia/Kolkata")


class _MockScreenerBroker:
    def __init__(self, quotes_map, daily_map, intraday_map=None):
        self.mode = "OPENALGO"
        self.quotes_map = quotes_map
        self.daily_map = daily_map
        self.intraday_map = intraday_map or {}

    def is_rate_limited(self):
        return False

    def get_multiquotes(self, symbols, exchange="NSE"):
        return self.quotes_map

    def fetch_intraday_history(self, sym, exchange="NSE", interval="3m", start_date=None, end_date=None):
        if interval == "D":
            return self.daily_map.get(sym, [])
        return self.intraday_map.get(sym, [])


class TestCommit7EquityBiDirATR(unittest.TestCase):
    def test_20_bar_vol_sma_1_2x_requirement(self):
        # First 10 bars have high volume (20000), last 10 bars have low volume (10000) -> 20-bar SMA = 15000 (10-bar SMA would be 10000)
        candles = [{"volume": 20000.0} for _ in range(10)] + [{"volume": 10000.0} for _ in range(10)]
        # 1.2 * 15000 = 18000 (17900 must fail even though 17900 >= 1.2 * 10000)
        self.assertFalse(check_volume_surge(candles, 17900.0))
        self.assertTrue(check_volume_surge(candles, 18000.0))
        self.assertFalse(check_volume_surge([], 50000.0))

    def test_bidirectional_breakout_evaluation(self):
        prior = [{"volume": 10000.0} for _ in range(20)]
        # LONG: Close > Base High (1020) and Close > VWAP (1015) and Vol >= 1.2x (12000)
        self.assertEqual(
            evaluate_breakout_signal(1024.0, 1020.0, 1000.0, 1015.0, 12000.0, prior),
            "LONG",
        )
        # SHORT: Close < Base Low (1000) and Close < VWAP (1005) and Vol >= 1.2x
        self.assertEqual(
            evaluate_breakout_signal(996.0, 1020.0, 1000.0, 1005.0, 12000.0, prior),
            "SHORT",
        )
        # Fails VWAP alignment
        self.assertIsNone(
            evaluate_breakout_signal(1024.0, 1020.0, 1000.0, 1026.0, 12000.0, prior)
        )
        self.assertIsNone(
            evaluate_breakout_signal(996.0, 1020.0, 1000.0, 994.0, 12000.0, prior)
        )
        # Fails volume threshold (1.19x)
        self.assertIsNone(
            evaluate_breakout_signal(1024.0, 1020.0, 1000.0, 1015.0, 11900.0, prior)
        )

    def test_atr_exhaustion_filter_in_screener(self):
        # 16 daily bars with steady H-L = 20.0 -> 14-day ATR = 20.0 -> 1.5x ATR = 30.0
        daily_bars = []
        base_d = datetime.date(2026, 11, 10)
        for i in range(16):
            daily_bars.append({
                "timestamp": (base_d + datetime.timedelta(days=i)).strftime("%Y-%m-%d"),
                "open": 1000.0,
                "high": 1010.0,
                "low": 990.0,
                "close": 1000.0,
            })
        self.assertAlmostEqual(compute_atr(daily_bars, period=14), 20.0)

        now_1010 = datetime.datetime(2026, 12, 2, 10, 10, 0, tzinfo=IST)
        # Stock A moved 35 pts (> 1.5 * 20 = 30) -> exhausted!
        b_mock = _MockScreenerBroker({}, {"EXHAUST": daily_bars, "FRESH": daily_bars})
        exh, mv, atr14 = is_atr_exhausted(
            b_mock,
            "EXHAUST",
            "NSE",
            {"ltp": 1035.0, "high": 1036.0, "low": 1001.0},
            prev_close=1000.0,
            now_ist=now_1010,
        )
        self.assertTrue(exh)
        self.assertEqual(atr14, 20.0)
        self.assertGreater(mv, 30.0)

        # Stock B moved 25 pts (<= 30) -> NOT exhausted!
        exh2, mv2, _ = is_atr_exhausted(
            b_mock,
            "FRESH",
            "NSE",
            {"ltp": 1020.0, "high": 1022.0, "low": 998.0},
            prev_close=1000.0,
            now_ist=now_1010,
        )
        self.assertFalse(exh2)
        self.assertLessEqual(mv2, 30.0)

        # End-to-end select_trending_sensex_stocks excludes EXHAUST and keeps FRESH
        syms = config.SENSEX_30_SYMBOLS
        quotes = {}
        daily_map = {}
        for s in syms:
            daily_map[s] = daily_bars
            quotes[s] = {
                "ltp": 1012.0,
                "prev_close": 1000.0,
                "high": 1014.0,
                "low": 998.0,
                "bid": 1011.9,
                "ask": 1012.1,
                "volume": 5000000,
            }
        # Give INFY huge pre-10:15 move (45 pts > 1.5 * 20 = 30) and TCS normal move (18 pts <= 30)
        quotes["INFY"].update({"ltp": 1045.0, "high": 1046.0, "low": 1001.0})
        quotes["TCS"].update({"ltp": 1018.0, "high": 1019.0, "low": 1001.0})
        # Lower others below STOCK_MIN_MOVE_PCT (0.80%) so only INFY and TCS qualify on % change
        for s in syms:
            if s not in ("INFY", "TCS"):
                quotes[s].update({"ltp": 1004.0, "high": 1005.0, "low": 999.0})

        broker = _MockScreenerBroker(quotes, daily_map)
        buf = io.StringIO()
        with redirect_stdout(buf):
            regime, direction, selected = select_trending_sensex_stocks(broker)
        self.assertEqual(regime, "BULLISH")
        self.assertEqual(direction, "LONG")
        self.assertNotIn("INFY", selected)
        self.assertIn("TCS", selected)
        self.assertIn("ATR EXHAUSTION FILTER | INFY", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
