import io
import unittest
from contextlib import redirect_stdout

from engines.options_momentum.engine import (
    OptionsRiskHeadroomGuard,
    compute_initial_sl,
    execute_validated_entry,
)


class _MockOrderBroker:
    def __init__(self, ltp=75.0, spread=0.20, order_resp=None, raise_exc=False):
        self.ltp = ltp
        self.spread = spread
        self.order_resp = order_resp
        self.raise_exc = raise_exc
        self.orders = []

    def get_quote(self, sym, exchange, advance_sim=False, for_order_entry=False):
        return {"ltp": self.ltp, "valid_depth": True, "spread": self.spread}

    def place_market_order(self, sym, exchange, action, qty, ltp=None):
        self.orders.append((sym, action, qty, ltp))
        if self.raise_exc:
            raise RuntimeError("Simulated order failure")
        return self.order_resp


class TestWS4OptionsHeadroom(unittest.TestCase):
    def test_remaining_headroom_formula_with_positive_zero_and_negative_pnl(self):
        guard = OptionsRiskHeadroomGuard(daily_loss_cap=-1200.0)
        # Positive P&L must NOT expand daily loss cap beyond 1200
        self.assertEqual(guard.remaining_headroom(500.0), 1200.0)
        self.assertEqual(guard.remaining_headroom(0.0), 1200.0)
        # 2026-12-02 real scenario: Trade 1 lost -1085.25 -> only 114.75 left
        self.assertEqual(guard.remaining_headroom(-1085.25), 114.75)

    def test_rejects_second_trade_when_headroom_below_planned_1r_risk(self):
        guard = OptionsRiskHeadroomGuard(daily_loss_cap=-1200.0)
        candles = [{"low": 66.0}, {"low": 67.0}, {"low": 68.0}]
        broker = _MockOrderBroker(
            ltp=75.0,
            spread=0.10,
            order_resp={"status": "success", "orderid": "O1", "fill_price": 75.0},
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            resp, _ = execute_validated_entry(
                broker,
                "NIFTY08DEC2625300PE",
                "NFO",
                65,
                cached_quote={"ltp": 75.0, "valid_depth": True, "spread": 0.10},
                risk_guard=guard,
                daily_pnl=-1085.25,
                candles=candles,
                ema21=70.0,
                charges_per_trade=55.0,
            )
        self.assertIsNone(resp)
        self.assertEqual(len(broker.orders), 0)
        self.assertIn("RISK HEADROOM REJECT", buf.getvalue())
        self.assertEqual(guard.pending_risk_by_token, {})

    def test_rejects_oversized_25pct_sl_on_first_trade_and_accepts_tight_structural_sl(self):
        guard = OptionsRiskHeadroomGuard(daily_loss_cap=-1200.0)
        # Expensive in-band strike ₹82 * 65 = ₹5,330 with deep structural SL -> 25% cap SL = ₹61.50
        # 1R risk = (82 - 61.5) * 65 + 55 = 1332.5 + 55 = 1387.5 > 1200 -> REJECT
        deep_candles = [{"low": 50.0}, {"low": 52.0}, {"low": 54.0}]
        broker_deep = _MockOrderBroker(
            ltp=82.0,
            spread=0.0,
            order_resp={"status": "success", "orderid": "O2", "fill_price": 82.0},
        )
        resp_bad, _ = execute_validated_entry(
            broker_deep,
            "NIFTY08DEC2625300PE",
            "NFO",
            65,
            cached_quote={"ltp": 82.0, "valid_depth": True, "spread": 0.0},
            risk_guard=guard,
            daily_pnl=0.0,
            candles=deep_candles,
            ema21=55.0,
            charges_per_trade=55.0,
        )
        self.assertIsNone(resp_bad)
        self.assertEqual(len(broker_deep.orders), 0)

        # Tight structural SL (low=68.0 -> SL=67.50, risk=(75-67.5)*65 + 55 = 542.5 <= 1200) -> APPROVE
        tight_candles = [{"low": 68.0}, {"low": 69.0}, {"low": 70.0}]
        broker_ok = _MockOrderBroker(
            ltp=75.0,
            spread=0.0,
            order_resp={"status": "success", "orderid": "O3", "fill_price": 75.0},
        )
        resp_ok, _ = execute_validated_entry(
            broker_ok,
            "NIFTY08DEC2625300PE",
            "NFO",
            65,
            cached_quote={"ltp": 75.0, "valid_depth": True, "spread": 0.0},
            risk_guard=guard,
            daily_pnl=0.0,
            candles=tight_candles,
            ema21=70.0,
            charges_per_trade=55.0,
        )
        self.assertIsNotNone(resp_ok)
        self.assertEqual(len(broker_ok.orders), 1)
        # Open risk committed and pending released
        self.assertEqual(guard.pending_risk_by_token, {})
        self.assertAlmostEqual(guard.open_risk_by_symbol["NIFTY08DEC2625300PE"], 542.5)
        self.assertAlmostEqual(guard.remaining_headroom(0.0), 657.5)

        guard.release_open_position("NIFTY08DEC2625300PE")
        self.assertEqual(guard.remaining_headroom(0.0), 1200.0)

    def test_releases_pending_risk_on_order_rejection_or_exception(self):
        guard = OptionsRiskHeadroomGuard(daily_loss_cap=-1200.0)
        candles = [{"low": 68.0}, {"low": 69.0}, {"low": 70.0}]

        # 1. Order rejected (returns None)
        broker_rej = _MockOrderBroker(ltp=75.0, spread=0.0, order_resp=None)
        resp, _ = execute_validated_entry(
            broker_rej,
            "NIFTY08DEC2625300PE",
            "NFO",
            65,
            cached_quote={"ltp": 75.0, "valid_depth": True, "spread": 0.0},
            risk_guard=guard,
            daily_pnl=0.0,
            candles=candles,
            ema21=70.0,
            charges_per_trade=55.0,
        )
        self.assertIsNone(resp)
        self.assertEqual(guard.pending_risk_by_token, {})
        self.assertEqual(guard.remaining_headroom(0.0), 1200.0)

        # 2. Exception during order submission
        broker_err = _MockOrderBroker(ltp=75.0, spread=0.0, raise_exc=True)
        with self.assertRaises(RuntimeError):
            execute_validated_entry(
                broker_err,
                "NIFTY08DEC2625300PE",
                "NFO",
                65,
                cached_quote={"ltp": 75.0, "valid_depth": True, "spread": 0.0},
                risk_guard=guard,
                daily_pnl=0.0,
                candles=candles,
                ema21=70.0,
                charges_per_trade=55.0,
            )
        self.assertEqual(guard.pending_risk_by_token, {})
        self.assertEqual(guard.remaining_headroom(0.0), 1200.0)

    def test_accounts_for_concurrent_pending_order_risk(self):
        guard = OptionsRiskHeadroomGuard(daily_loss_cap=-1200.0)
        ok, _, tok = guard.check_and_reserve("SYM1", 0.0, 700.0)
        self.assertTrue(ok)
        self.assertEqual(guard.remaining_headroom(0.0), 500.0)
        ok2, rem2, tok2 = guard.check_and_reserve("SYM2", 0.0, 600.0)
        self.assertFalse(ok2)
        self.assertEqual(rem2, 500.0)
        self.assertIsNone(tok2)
        guard.release_pending(tok)
        self.assertEqual(guard.remaining_headroom(0.0), 1200.0)


if __name__ == "__main__":
    unittest.main()
