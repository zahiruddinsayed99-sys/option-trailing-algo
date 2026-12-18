import io
import unittest
from contextlib import redirect_stdout

from engines.options_momentum.engine import (
    execute_validated_entry,
    validate_order_capital_band,
)


class _MockOptionsBroker:
    def __init__(self, fresh_quote=None):
        self.fresh_quote = fresh_quote
        self.orders = []

    def get_quote(self, sym, exchange, advance_sim=False, for_order_entry=False):
        return self.fresh_quote

    def place_market_order(self, sym, exchange, action, qty, ltp=None):
        self.orders.append((sym, exchange, action, qty, ltp))
        return {"status": "success", "orderid": "OPT-1", "fill_price": float(ltp or 0.0)}


class TestWS3OptionsCapitalBand(unittest.TestCase):
    def test_capital_band_boundaries_for_nifty_65_qty(self):
        # Inside [4000, 5500]
        ok_low, cap_low, _ = validate_order_capital_band(61.54, 65, 4000.0, 5500.0)
        self.assertTrue(ok_low)
        self.assertAlmostEqual(cap_low, 4000.10)

        ok_mid, cap_mid, _ = validate_order_capital_band(75.00, 65, 4000.0, 5500.0)
        self.assertTrue(ok_mid)
        self.assertAlmostEqual(cap_mid, 4875.00)

        ok_high, cap_high, _ = validate_order_capital_band(84.61, 65, 4000.0, 5500.0)
        self.assertTrue(ok_high)
        self.assertAlmostEqual(cap_high, 5499.65)

        # Out of band: below 4000 and above 5500 (including 2026-12-02 101.35 breach)
        bad_low, _, _ = validate_order_capital_band(61.53, 65, 4000.0, 5500.0)
        self.assertFalse(bad_low)

        bad_high, _, _ = validate_order_capital_band(84.62, 65, 4000.0, 5500.0)
        self.assertFalse(bad_high)

        bad_breach, cap_breach, _ = validate_order_capital_band(101.35, 65, 4000.0, 5500.0)
        self.assertFalse(bad_breach)
        self.assertAlmostEqual(cap_breach, 6587.75)

    def test_final_trigger_rejects_live_spike_out_of_band_without_substitution(self):
        # Previously cached quote was in-band (78.0 * 65 = 5070), but live LTP spiked to 101.35
        broker = _MockOptionsBroker(fresh_quote={"ltp": 101.35, "valid_depth": True})
        buf = io.StringIO()
        with redirect_stdout(buf):
            resp, used_ltp = execute_validated_entry(
                broker,
                "NIFTY08DEC2625300PE",
                "NFO",
                65,
                cached_quote={"ltp": 78.0, "valid_depth": True},
                min_cap=4000.0,
                max_cap=5500.0,
            )
        self.assertIsNone(resp)
        self.assertEqual(used_ltp, 101.35)
        self.assertEqual(len(broker.orders), 0)
        self.assertIn("CAPITAL BAND REJECT", buf.getvalue())

    def test_final_trigger_rejects_stale_or_zero_ltp(self):
        for bad_q in ({"ltp": 75.0, "stale_cache": True}, {"ltp": 0.0}, {"ltp": float("nan")}):
            broker = _MockOptionsBroker(fresh_quote=bad_q)
            resp, _ = execute_validated_entry(broker, "NIFTY08DEC2625300PE", "NFO", 65)
            self.assertIsNone(resp)
            self.assertEqual(len(broker.orders), 0)

    def test_final_trigger_submits_order_when_in_band(self):
        broker = _MockOptionsBroker(fresh_quote={"ltp": 76.50, "valid_depth": True})
        resp, used_ltp = execute_validated_entry(
            broker, "NIFTY08DEC2625300PE", "NFO", 65, min_cap=4000.0, max_cap=5500.0
        )
        self.assertIsNotNone(resp)
        self.assertEqual(resp["status"], "success")
        self.assertEqual(used_ltp, 76.50)
        self.assertEqual(broker.orders, [("NIFTY08DEC2625300PE", "NFO", "BUY", 65, 76.50)])


if __name__ == "__main__":
    unittest.main()
