import datetime
import json
import os
import subprocess
import tempfile
import unittest

import config
from engines.common.lifecycle import EnginePhase, TelemetryWriter
import engines.options_momentum.engine as options_engine
from engines.options_momentum.engine import (
    _execute_exit,
    evaluate_midday_direction_reassessment,
)
from engines.options_momentum.screener import resolve_regime_direction


class _MockVerifyBroker:
    def __init__(self, verified=True, fill_price=88.0):
        self.mode = "OPENALGO"
        self.client = None
        self.verified = verified
        self.fill_price = fill_price
        self.orders = []

    def is_rate_limited(self):
        return False

    def place_market_order(self, sym, exchange, action, qty, strategy="", ltp=None):
        oid = f"V3-EXIT-{len(self.orders) + 1}"
        self.orders.append((sym, action, qty))
        return {"status": "success", "orderid": oid, "fill_price": self.fill_price}

    def get_orderbook(self):
        return [{"orderid": "V3-EXIT-1", "order_status": "complete"}]

    def get_positions(self):
        if self.verified:
            return []
        return [{"symbol": "NIFTY08DEC2625500PE", "exchange": "NFO", "quantity": 65}]


class TestPhase2Alignment(unittest.TestCase):
    def setUp(self):
        self._tmp_tel = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        self._tmp_tel.close()
        self._tmp_reg = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self._tmp_reg.close()

    def tearDown(self):
        for p in (self._tmp_tel.name, self._tmp_reg.name):
            if os.path.isfile(p):
                os.remove(p)

    def test_options_midday_reassessment_disabled_by_default_and_flips_when_enabled(self):
        self.assertFalse(getattr(config, "OPTIONS_ENABLE_MIDDAY_REASSESSMENT", False))

        spot_candles = [
            {"high": 25500.0, "low": 25450.0, "close": 25480.0},
            {"high": 25510.0, "low": 25460.0, "close": 25495.0},
            {"high": 25505.0, "low": 25470.0, "close": 25500.0},
            {"high": 25560.0, "low": 25500.0, "close": 25550.0},  # displacement > 25510
        ]

        d_off, changed_off, reason_off = evaluate_midday_direction_reassessment(
            now_t=datetime.time(10, 0),
            current_direction="PE",
            spot_candles=spot_candles,
            enabled=getattr(config, "OPTIONS_ENABLE_MIDDAY_REASSESSMENT", False),
        )
        self.assertEqual(d_off, "PE")
        self.assertFalse(changed_off)
        self.assertEqual(reason_off, "disabled_by_default")

        d_on, changed_on, reason_on = evaluate_midday_direction_reassessment(
            now_t=datetime.time(11, 30),
            current_direction="PE",
            spot_candles=spot_candles,
            enabled=True,
        )
        self.assertEqual(d_on, "CE")
        self.assertTrue(changed_on)
        self.assertEqual(reason_on, "bullish_mss")

    def test_screener_regime_direction_reads_today_market_regime_state(self):
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        with open(self._tmp_reg.name, "w", encoding="utf-8") as f:
            json.dump({"date": today_str, "regime": "BULLISH_TREND"}, f)
        self.assertEqual(resolve_regime_direction(default="PE", regime_path=self._tmp_reg.name), "CE")

        with open(self._tmp_reg.name, "w", encoding="utf-8") as f:
            json.dump({"date": "2020-01-01", "regime": "BULLISH_TREND"}, f)
        self.assertEqual(resolve_regime_direction(default="PE", regime_path=self._tmp_reg.name), "PE")

    def test_options_execute_exit_verifies_protective_exit_and_emits_ist_telemetry(self):
        tel = TelemetryWriter(self._tmp_tel.name, engine="options_momentum", mode="PAPER")
        tmp_csv = tempfile.NamedTemporaryFile(delete=False, suffix=".csv")
        tmp_csv.close()
        orig_log_file = options_engine.LOG_FILE
        options_engine.LOG_FILE = tmp_csv.name
        try:
            # When broker position remains open, _execute_exit returns False and logs EXIT_VERIFICATION_PENDING
            broker_open = _MockVerifyBroker(verified=False)
            ok_fail, pnl_fail, trades_fail = _execute_exit(
                broker_open, "NIFTY08DEC2625500PE", "NFO", 65, 75.0, 92.0,
                "STAGE1_1.5R_BREAKEVEN", "TARGET", 88.0, 55.0, 0.0, 0,
                datetime.datetime(2026, 12, 2, 10, 15),
                telemetry=tel, direction="PE",
            )
            self.assertFalse(ok_fail)
            self.assertEqual(pnl_fail, 0.0)
            self.assertEqual(trades_fail, 0)

            # When flat, _execute_exit returns True and emits canonical POSITION_CLOSED
            broker_ok = _MockVerifyBroker(verified=True, fill_price=88.0)
            ok_pass, pnl_pass, trades_pass = _execute_exit(
                broker_ok, "NIFTY08DEC2625500PE", "NFO", 65, 75.0, 92.0,
                "STAGE1_1.5R_BREAKEVEN", "TARGET", 88.0, 55.0, 0.0, 0,
                datetime.datetime(2026, 12, 2, 10, 16),
                telemetry=tel, direction="PE",
            )
            self.assertTrue(ok_pass)
            self.assertEqual(trades_pass, 1)
            self.assertEqual(pnl_pass, 790.0)  # (88 - 75)*65 - 55 = 845 - 55 = 790
        finally:
            options_engine.LOG_FILE = orig_log_file
            if os.path.isfile(tmp_csv.name):
                os.remove(tmp_csv.name)
        with open(self._tmp_tel.name, "r", encoding="utf-8") as f:
            recs = [json.loads(line) for line in f if line.strip()]
        self.assertEqual(recs[0]["event"], "EXIT_VERIFICATION_PENDING")
        self.assertEqual(recs[1]["event"], "POSITION_CLOSED")
        self.assertEqual(recs[1]["engine"], "options_momentum")
        self.assertEqual(recs[1]["state"], EnginePhase.HUNTING_SETUP.value)
        self.assertIn("+05:30", recs[1]["ts"])

    def test_status_sh_runs_cleanly_on_unified_jsonl(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        status_path = os.path.join(repo_root, "status.sh")
        self.assertTrue(os.path.isfile(status_path))
        if os.name == "posix":
            out = subprocess.check_output(["bash", status_path], cwd=repo_root, text=True)
            self.assertIn("Options:", out)
            self.assertIn("Equity:", out)
            self.assertIn("LiqVWAP:", out)


if __name__ == "__main__":
    unittest.main()
