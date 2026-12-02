import datetime
import unittest

from engines.options_momentum.engine import (
    evaluate_confluence_conditions,
    get_required_volume_multiplier,
)


class TestCommit6OptionsMiddayVolume(unittest.TestCase):
    def test_volume_multiplier_by_session_window(self):
        self.assertEqual(get_required_volume_multiplier(datetime.time(9, 30)), 1.3)
        self.assertEqual(get_required_volume_multiplier(datetime.time(10, 59)), 1.3)
        self.assertEqual(get_required_volume_multiplier(datetime.time(11, 0)), 0.95)
        self.assertEqual(get_required_volume_multiplier(datetime.time(12, 15)), 0.95)
        self.assertEqual(get_required_volume_multiplier(datetime.time(13, 30)), 0.95)

    def test_morning_requires_1_3x_and_midday_relaxes_to_0_95x(self):
        # 1.0x SMA20 fails in Morning (10:30)
        morn = evaluate_confluence_conditions(
            c_open=72.0,
            c_close=75.0,
            session_vwap=70.0,
            ema9=73.0,
            ema21=71.0,
            closes_count=25,
            c_volume=10000.0,
            vol_sma20=10000.0,
            now_t=datetime.time(10, 30),
        )
        self.assertFalse(morn["cond_vol"])
        self.assertFalse(morn["cond_non_depth"])

        # 1.30x SMA20 passes in Morning (10:30)
        morn_ok = evaluate_confluence_conditions(
            c_open=72.0,
            c_close=75.0,
            session_vwap=70.0,
            ema9=73.0,
            ema21=71.0,
            closes_count=25,
            c_volume=13000.0,
            vol_sma20=10000.0,
            now_t=datetime.time(10, 30),
        )
        self.assertTrue(morn_ok["cond_non_depth"])

        # 0.95x SMA20 passes in Midday (11:30)
        mid_ok = evaluate_confluence_conditions(
            c_open=72.0,
            c_close=75.0,
            session_vwap=70.0,
            ema9=73.0,
            ema21=71.0,
            closes_count=25,
            c_volume=9500.0,
            vol_sma20=10000.0,
            now_t=datetime.time(11, 30),
        )
        self.assertTrue(mid_ok["cond_vol"])
        self.assertTrue(mid_ok["cond_non_depth"])

        # 0.94x SMA20 fails in Midday (11:30)
        mid_low = evaluate_confluence_conditions(
            c_open=72.0,
            c_close=75.0,
            session_vwap=70.0,
            ema9=73.0,
            ema21=71.0,
            closes_count=25,
            c_volume=9400.0,
            vol_sma20=10000.0,
            now_t=datetime.time(11, 30),
        )
        self.assertFalse(mid_low["cond_vol"])
        self.assertFalse(mid_low["cond_non_depth"])

    def test_requires_bullish_candle_close_gt_open_vwap_and_ema(self):
        # Red candle (close < open) rejected even when above VWAP/EMAs and high volume
        red = evaluate_confluence_conditions(
            c_open=76.0,
            c_close=75.0,
            session_vwap=70.0,
            ema9=73.0,
            ema21=71.0,
            closes_count=25,
            c_volume=15000.0,
            vol_sma20=10000.0,
            now_t=datetime.time(11, 30),
        )
        self.assertFalse(red["cond_bullish"])
        self.assertFalse(red["cond_non_depth"])

        # Below Option VWAP rejected
        below_vwap = evaluate_confluence_conditions(
            c_open=72.0,
            c_close=75.0,
            session_vwap=76.0,
            ema9=73.0,
            ema21=71.0,
            closes_count=25,
            c_volume=15000.0,
            vol_sma20=10000.0,
            now_t=datetime.time(11, 30),
        )
        self.assertFalse(below_vwap["cond_vwap"])
        self.assertFalse(below_vwap["cond_non_depth"])

        # 9 EMA <= 21 EMA rejected
        bad_ema = evaluate_confluence_conditions(
            c_open=72.0,
            c_close=75.0,
            session_vwap=70.0,
            ema9=71.0,
            ema21=73.0,
            closes_count=25,
            c_volume=15000.0,
            vol_sma20=10000.0,
            now_t=datetime.time(11, 30),
        )
        self.assertFalse(bad_ema["cond_ema"])
        self.assertFalse(bad_ema["cond_non_depth"])


if __name__ == "__main__":
    unittest.main()
