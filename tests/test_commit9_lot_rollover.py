import datetime
import json
import os
import sqlite3
import tempfile
import unittest

import config
from engines.options_momentum import screener


class TestCommit9LotRollover(unittest.TestCase):
    def test_get_lot_size_calendar_rollover(self):
        # All Dec 2026 SENSEX expiries stay 20
        self.assertEqual(config.get_lot_size("SENSEX", expiry_date=datetime.date(2026, 12, 3)), 20)
        self.assertEqual(config.get_lot_size("SENSEX", expiry_date="31-DEC-26"), 20)
        self.assertEqual(config.get_lot_size("SENSEX", expiry_date="SENSEX31DEC2685000PE"), 20)

        # >= 2027-01-01 SENSEX expiries automatically switch to 25 (even if DB lotsize is stale 20)
        self.assertEqual(config.get_lot_size("SENSEX", expiry_date=datetime.date(2027, 1, 1), db_lotsize=20), 25)
        self.assertEqual(config.get_lot_size("SENSEX", expiry_date="07-JAN-27", db_lotsize=20), 25)
        self.assertEqual(config.get_lot_size("SENSEX", expiry_date="SENSEX07JAN2785000PE"), 25)

        # NIFTY stays 65 unchanged across calendar boundary
        self.assertEqual(config.get_lot_size("NIFTY", expiry_date=datetime.date(2026, 12, 29)), 65)
        self.assertEqual(config.get_lot_size("NIFTY", expiry_date=datetime.date(2027, 1, 5)), 65)

    def test_load_daily_targets_enforces_rollover_guard(self):
        orig = (
            config.UNDERLYING,
            config.EXCHANGE,
            config.QTY,
            list(config.CANDIDATE_STRIKES),
            config.SYMBOL,
        )
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        tmp.close()
        try:
            today_str = datetime.date.today().strftime("%Y-%m-%d")
            # Dec 2026 SENSEX -> 20
            with open(tmp.name, "w", encoding="utf-8") as f:
                json.dump({
                    "date": today_str,
                    "options": {
                        "underlying": "SENSEX",
                        "exchange": "BFO",
                        "expiry": "31-DEC-26",
                        "candidate_strikes": ["SENSEX31DEC2685000PE"],
                    },
                }, f)
            self.assertTrue(config.load_daily_targets(tmp.name))
            self.assertEqual(config.QTY, 20)

            # Jan 2027 SENSEX with stale qty=20 -> auto-corrected to 25
            with open(tmp.name, "w", encoding="utf-8") as f:
                json.dump({
                    "date": today_str,
                    "options": {
                        "underlying": "SENSEX",
                        "exchange": "BFO",
                        "expiry": "07-JAN-27",
                        "qty": 20,
                        "candidate_strikes": ["SENSEX07JAN2785000PE"],
                    },
                }, f)
            self.assertTrue(config.load_daily_targets(tmp.name))
            self.assertEqual(config.QTY, 25)
        finally:
            (
                config.UNDERLYING,
                config.EXCHANGE,
                config.QTY,
                config.CANDIDATE_STRIKES,
                config.SYMBOL,
            ) = orig
            if os.path.isfile(tmp.name):
                os.remove(tmp.name)

    def test_resolve_active_index_lot_size_rollover_on_sqlite_db(self):
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        tmp.close()
        try:
            conn = sqlite3.connect(tmp.name)
            conn.execute(
                "CREATE TABLE symtoken (symbol TEXT, strike REAL, expiry TEXT, lotsize INTEGER, exchange TEXT, name TEXT, instrumenttype TEXT)"
            )
            conn.executemany(
                "INSERT INTO symtoken VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("SENSEX24DEC2685000PE", 85000.0, "24-DEC-26", 20, "BFO", "SENSEX", "PE"),
                    ("SENSEX31DEC2685000PE", 85000.0, "31-DEC-26", 20, "BFO", "SENSEX", "PE"),
                    ("SENSEX07JAN2785000PE", 85000.0, "07-JAN-27", 20, "BFO", "SENSEX", "PE"),  # stale 20 in DB
                    ("NIFTY05JAN2725500PE", 25500.0, "05-JAN-27", 65, "NFO", "NIFTY", "PE"),
                ],
            )
            conn.commit()
            conn.close()

            # Dec 2026: SENSEX -> 20
            res_dec = screener.resolve_active_index(db_path=tmp.name, min_dte=2, today=datetime.date(2026, 12, 20))
            self.assertEqual(res_dec["underlying"], "SENSEX")
            self.assertEqual(res_dec["lot_size"], 20)

            # Jan 2027 rollover: on 2027-01-02 -> SENSEX 07-JAN-27 -> 25
            res_jan = screener.resolve_active_index(db_path=tmp.name, min_dte=2, today=datetime.date(2027, 1, 2))
            self.assertEqual(res_jan["underlying"], "SENSEX")
            self.assertEqual(res_jan["lot_size"], 25)

            # Rotation to NIFTY on 2026-12-30 (SENSEX 31-DEC-26 has 1 DTE < 2) -> NIFTY 65
            res_rot = screener.resolve_active_index(db_path=tmp.name, min_dte=2, today=datetime.date(2026, 12, 30))
            self.assertEqual(res_rot["underlying"], "NIFTY")
            self.assertTrue(res_rot["rotated"])
            self.assertEqual(res_rot["lot_size"], 65)
        finally:
            if os.path.isfile(tmp.name):
                os.remove(tmp.name)


if __name__ == "__main__":
    unittest.main()
