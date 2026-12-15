"""Offline unit tests for V2.4 Pre-Trade Decision Cockpit (zero live API calls)."""

from __future__ import annotations

import datetime
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from web_app.backend.cache import SingleFlightTTLCache
from web_app.backend.config import IST
from web_app.backend.services.regime import (
    build_regime_response,
    classify_routing_mode,
    evaluate_index_eligibility,
)
from web_app.backend.services.risk_math import (
    build_dual_entry_plans,
    build_order_ticket,
    evaluate_late_entry,
)
from web_app.backend.services.screener import build_underlying_chain_batch
from web_app.backend.services.setup_gate import (
    evaluate_setup_gate,
    inspect_contract_setup,
    run_shadow_replay,
)
from web_app.backend.services.symbol_master import (
    ExpiryChainMeta,
    SymbolMasterService,
    parse_contract_query,
)


def _make_mock_bars(
    closes: list[float],
    vols: list[float] | None = None,
    start_hh: int = 9,
    start_mm: int = 15,
    pullback_last: bool = False,
) -> list[dict]:
    base_dt = datetime.datetime(2026, 12, 14, start_hh, start_mm, tzinfo=IST)
    bars = []
    for idx, c in enumerate(closes):
        ts = (base_dt + datetime.timedelta(minutes=3 * idx)).isoformat()
        o = closes[idx - 1] if idx > 0 else c - 0.5
        if o >= c:
            o = c - 0.8
        h = max(o, c) + 0.5
        l = min(o, c) - 0.5
        if pullback_last and idx == len(closes) - 1:
            # Dip low near recent EMA9/21 while closing bullishly above open
            l = min(closes[max(0, idx - 5) : idx + 1])
        v = vols[idx] if vols else 1000.0
        bars.append(
            {
                "timestamp": ts,
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": v,
            }
        )
    return bars


class TestRegimeAndRouting(unittest.TestCase):
    def test_dte_zero_hard_block(self) -> None:
        nifty = evaluate_index_eligibility(
            symbol="NIFTY", dte=0, vix=13.5, expiry="15-DEC-26", lot_size=65, spot=25900.0
        )
        sensex = evaluate_index_eligibility(
            symbol="SENSEX", dte=2, vix=13.5, expiry="17-DEC-26", lot_size=20, spot=84500.0
        )
        self.assertTrue(nifty.blocked)
        self.assertFalse(nifty.eligible)
        self.assertIn("DTE == 0", nifty.reason)
        self.assertFalse(sensex.blocked)
        self.assertTrue(sensex.eligible)

    def test_vix_routing_modes(self) -> None:
        # VIX <= 16 -> INDEX_AND_STOCKS
        raw_low_vix = {
            "INDIAVIX": {"ltp": 14.2},
            "NIFTY": {"ltp": 25900.0},
            "SENSEX": {"ltp": 84500.0},
            "RELIANCE": {"ltp": 1320.0, "prev_close": 1300.0},
            "INFY": {"ltp": 1850.0, "prev_close": 1880.0},
        }
        res_low = build_regime_response(
            raw_low_vix,
            {"NIFTY": ("15-DEC-26", 1, 65), "SENSEX": ("17-DEC-26", 3, 20)},
        )
        self.assertEqual(res_low.vix_regime, "LOW_VOL_LE_16")
        self.assertEqual(res_low.routing_mode, "INDEX_AND_STOCKS")
        self.assertEqual(res_low.ranked_stocks[0].symbol, "INFY")
        self.assertEqual(res_low.total_stock_batches, 1)

        # VIX > 16 and DTE > 2 -> STOCKS_ONLY
        idx_gt2 = [
            evaluate_index_eligibility("NIFTY", dte=4, vix=18.5),
            evaluate_index_eligibility("SENSEX", dte=6, vix=18.5),
        ]
        self.assertEqual(classify_routing_mode(18.5, idx_gt2), "STOCKS_ONLY")

        # VIX > 16 and 1 <= DTE <= 2 -> STOCKS_PRIORITY_INDEX_IF_LE_10K
        idx_short = [
            evaluate_index_eligibility("NIFTY", dte=0, vix=18.5),
            evaluate_index_eligibility("SENSEX", dte=2, vix=18.5),
        ]
        self.assertEqual(
            classify_routing_mode(18.5, idx_short),
            "STOCKS_PRIORITY_INDEX_IF_LE_10K",
        )


class TestProgressiveWaterfallAndScreener(unittest.TestCase):
    def _make_meta(self, name: str, lot_size: int, step: float, atm: float) -> ExpiryChainMeta:
        strikes = [atm + i * step for i in range(-5, 6)]
        contracts = {}
        for st in strikes:
            contracts[(st, "CE")] = f"{name}29DEC26{int(st)}CE"
            contracts[(st, "PE")] = f"{name}29DEC26{int(st)}PE"
        return ExpiryChainMeta(
            name=name,
            exchange="NFO",
            expiry="29-DEC-26",
            expiry_date=datetime.date(2026, 12, 29),
            dte=15,
            lot_size=lot_size,
            strike_step=step,
            strikes=strikes,
            contracts=contracts,
        )

    def test_waterfall_6k_to_8k_to_10k(self) -> None:
        meta = self._make_meta("NIFTY", lot_size=65, step=50.0, atm=25900.0)
        # Tier 1 (<=6K): 65 * 85 = 5,525
        quotes_t1 = {
            meta.contracts[(25950.0, "CE")]: {"ltp": 85.0, "low": 75.0, "volume": 1000},
            meta.contracts[(25850.0, "PE")]: {"ltp": 88.0, "low": 78.0, "volume": 1000},
        }
        b1 = build_underlying_chain_batch(meta, spot=25905.0, raw_quotes=quotes_t1)
        self.assertEqual(len(b1.rows), 11)
        self.assertEqual(b1.selected_tier, 6000)
        self.assertIsNotNone(b1.best_ce)
        self.assertIsNotNone(b1.best_pe)

        # Tier 2 (<=8K): 65 * 115 = 7,475 (no <=6K available)
        quotes_t2 = {
            meta.contracts[(25950.0, "CE")]: {"ltp": 115.0, "low": 100.0, "volume": 1000},
            meta.contracts[(25850.0, "PE")]: {"ltp": 120.0, "low": 105.0, "volume": 1000},
        }
        b2 = build_underlying_chain_batch(meta, spot=25905.0, raw_quotes=quotes_t2)
        self.assertEqual(b2.selected_tier, 8000)

        # Tier 3 (<=10K): 65 * 145 = 9,425
        quotes_t3 = {
            meta.contracts[(25950.0, "CE")]: {"ltp": 145.0, "low": 130.0, "volume": 1000},
        }
        b3 = build_underlying_chain_batch(meta, spot=25905.0, raw_quotes=quotes_t3)
        self.assertEqual(b3.selected_tier, 10000)

        # Over 10K rejected: 65 * 170 = 11,050
        quotes_over = {
            meta.contracts[(25950.0, "CE")]: {"ltp": 170.0, "low": 150.0, "volume": 1000},
        }
        b_over = build_underlying_chain_batch(meta, spot=25905.0, raw_quotes=quotes_over)
        self.assertIsNone(b_over.selected_tier)
        self.assertIsNone(b_over.best_ce)

    def test_stock_otm_and_liquidity_filters(self) -> None:
        meta = self._make_meta("INFY", lot_size=400, step=20.0, atm=1800.0)
        quotes = {
            # 1880 CE is 4.44% OTM (> 3.5% cap) -> rejected
            meta.contracts[(1880.0, "CE")]: {"ltp": 10.0, "volume": 500, "bid": 9.9, "ask": 10.1},
            # 1840 CE is 2.22% OTM, 400*14 = 5,600 <= 6K, good spread -> accepted
            meta.contracts[(1840.0, "CE")]: {"ltp": 14.0, "volume": 500, "bid": 13.9, "ask": 14.1},
            # 1760 PE has 0 volume -> rejected
            meta.contracts[(1760.0, "PE")]: {"ltp": 12.0, "volume": 0, "bid": 11.9, "ask": 12.1},
        }
        batch = build_underlying_chain_batch(meta, spot=1800.0, raw_quotes=quotes)
        self.assertEqual(batch.selected_tier, 6000)
        self.assertIsNotNone(batch.best_ce)
        self.assertEqual(batch.best_ce.strike, 1840.0)
        self.assertIsNone(batch.best_pe)


class TestSymbolMasterSQLite(unittest.TestCase):
    def test_sqlite_ro_lookup_and_min_dte(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "mock_openalgo.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE symtoken ("
                "id INTEGER PRIMARY KEY, symbol TEXT, brsymbol TEXT, name TEXT, "
                "exchange TEXT, brexchange TEXT, token TEXT, expiry TEXT, "
                "strike REAL, lotsize INTEGER, instrumenttype TEXT, tick_size REAL, contract_value REAL)"
            )
            rows = []
            # Add INFY NFO options for 16-DEC-26 (DTE=2, blocked by MIN_DTE=4) and 29-DEC-26 (DTE=15)
            for exp, lot in [("16-DEC-26", 400), ("29-DEC-26", 400)]:
                comp = exp.replace("-", "")
                for st in range(1700, 1960, 20):
                    for side in ("CE", "PE"):
                        rows.append((f"INFY{comp}{st}{side}", f"NSE:INFY{comp}{st}{side}", "INFY", "NFO", "NFO", "1", exp, float(st), lot, side, 0.05, 0.0))
            conn.executemany(
                "INSERT INTO symtoken (symbol, brsymbol, name, exchange, brexchange, token, expiry, strike, lotsize, instrumenttype, tick_size, contract_value) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            conn.close()

            svc = SymbolMasterService(db_path=db_path)
            today = datetime.date(2026, 12, 14)
            meta = svc.get_chain_meta("INFY", spot=1822.0, today_ist=today)
            self.assertIsNotNone(meta)
            self.assertEqual(meta.expiry, "29-DEC-26")
            self.assertEqual(meta.dte, 15)
            self.assertEqual(meta.lot_size, 400)
            self.assertEqual(meta.strike_step, 20.0)
            self.assertEqual(len(meta.strikes), 11)
            self.assertEqual(meta.strikes[0], 1720.0)
            self.assertEqual(meta.strikes[-1], 1920.0)

    def test_actual_symtoken_strikes_dividend_adjusted_and_paired(self) -> None:
        """Verifies non-round dividend-adjusted strikes and 20-pt steps come from symtoken without synthetic/one-sided rows."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "mock_strikes.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE symtoken ("
                "id INTEGER PRIMARY KEY, symbol TEXT, brsymbol TEXT, name TEXT, "
                "exchange TEXT, brexchange TEXT, token TEXT, expiry TEXT, "
                "strike REAL, lotsize INTEGER, instrumenttype TEXT, tick_size REAL, contract_value REAL)"
            )
            rows = []
            # INFY dividend-adjusted strikes (1134..1254 step 20) + one-sided orphan strikes (1160 CE-only, 1180 PE-only)
            for st in [1134, 1154, 1174, 1194, 1214, 1234, 1254]:
                for side in ("CE", "PE"):
                    rows.append((f"INFY29DEC26{st}{side}", f"NSE:INFY{st}{side}", "INFY", "NFO", "NFO", "1", "29-DEC-26", float(st), 400, side, 0.05, 0.0))
            rows.append(("INFY29DEC261160CE", "NSE:INFY1160CE", "INFY", "NFO", "NFO", "1", "29-DEC-26", 1160.0, 400, "CE", 0.05, 0.0))
            rows.append(("INFY29DEC261180PE", "NSE:INFY1180PE", "INFY", "NFO", "NFO", "1", "29-DEC-26", 1180.0, 400, "PE", 0.05, 0.0))

            # ICICIBANK 20-point step strikes around spot 1660 (1560..1760)
            for st in range(1540, 1800, 20):
                for side in ("CE", "PE"):
                    rows.append((f"ICICIBANK29DEC26{st}{side}", f"NSE:ICICIBANK{st}{side}", "ICICIBANK", "NFO", "NFO", "2", "29-DEC-26", float(st), 700, side, 0.05, 0.0))

            conn.executemany(
                "INSERT INTO symtoken (symbol, brsymbol, name, exchange, brexchange, token, expiry, strike, lotsize, instrumenttype, tick_size, contract_value) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            conn.close()

            svc = SymbolMasterService(db_path=db_path)
            today = datetime.date(2026, 12, 14)

            infy_meta = svc.get_chain_meta("INFY", spot=1192.0, today_ist=today)
            self.assertIsNotNone(infy_meta)
            self.assertEqual(infy_meta.strikes, [1134.0, 1154.0, 1174.0, 1194.0, 1214.0, 1234.0, 1254.0])
            self.assertNotIn(1160.0, infy_meta.strikes)
            self.assertNotIn(1180.0, infy_meta.strikes)
            for st in infy_meta.strikes:
                self.assertIn((st, "CE"), infy_meta.contracts)
                self.assertIn((st, "PE"), infy_meta.contracts)

            icici_meta = svc.get_chain_meta("ICICIBANK", spot=1660.0, today_ist=today)
            self.assertIsNotNone(icici_meta)
            self.assertEqual(icici_meta.strike_step, 20.0)
            self.assertEqual(len(icici_meta.strikes), 11)
            self.assertEqual(icici_meta.strikes[0], 1560.0)
            self.assertEqual(icici_meta.strikes[5], 1660.0)
            self.assertEqual(icici_meta.strikes[-1], 1760.0)


class TestSingleFlightCache(unittest.TestCase):
    def test_ttl_and_single_flight_coalescing(self) -> None:
        now = [100.0]
        cache = SingleFlightTTLCache[str](time_fn=lambda: now[0])
        calls = [0]
        lock = threading.Lock()

        def slow_loader() -> str:
            with lock:
                calls[0] += 1
            return "val_1"

        results: list[tuple[str | None, bool]] = []
        threads = [
            threading.Thread(target=lambda: results.append(cache.get_or_load("k1", 10.0, slow_loader)))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(calls[0], 1)
        self.assertEqual(len(results), 8)

        # Advance past TTL -> reloads
        now[0] = 115.0
        val, hit = cache.get_or_load("k1", 10.0, slow_loader)
        self.assertFalse(hit)
        self.assertEqual(val, "val_1")
        self.assertEqual(calls[0], 2)


class TestSetupGateAndRiskMath(unittest.TestCase):
    def test_direction_lock_gate_and_shadow_replay(self) -> None:
        spot_closes = [25800 + i * 5 for i in range(25)]
        ce_closes = [100 + i * 0.25 for i in range(25)]
        pe_closes = [150 - i * 1.2 for i in range(25)]
        ce_vols = [1000.0] * 24 + [1800.0]  # 1.8x volume surge on last closed bar

        spot_bars = _make_mock_bars(spot_closes)
        ce_bars = _make_mock_bars(ce_closes, vols=ce_vols, pullback_last=True)
        pe_bars = _make_mock_bars(pe_closes)

        res = evaluate_setup_gate(
            ce_symbol="NIFTY22DEC2625900CE",
            pe_symbol="NIFTY22DEC2625900PE",
            lot_size=65,
            spot_bars=spot_bars,
            ce_bars=ce_bars,
            pe_bars=pe_bars,
            underlying_exchange="NSE_INDEX",
            option_exchange="NFO",
            now_ist=datetime.datetime(2026, 12, 14, 10, 45, tzinfo=IST),
        )
        self.assertEqual(res.direction_lock, "CE")
        self.assertEqual(res.blocked_side, "PE")
        self.assertTrue(res.gate_passed)
        self.assertIsNotNone(res.ticket)
        self.assertEqual(res.ticket.qty, 65)
        self.assertGreater(res.ticket.target_2r, res.ticket.target_1r)
        self.assertGreater(res.ticket.entry_ref, res.ticket.stop_loss)

        replay = run_shadow_replay(
            ce_symbol="NIFTY22DEC2625900CE",
            pe_symbol="NIFTY22DEC2625900PE",
            lot_size=65,
            spot_bars=spot_bars,
            ce_bars=ce_bars,
            pe_bars=pe_bars,
        )
        self.assertEqual(replay.total_bars, 25)
        self.assertGreaterEqual(replay.triggered_count, 1)

    def test_late_entry_sl_and_reward_room_math(self) -> None:
        ticket = build_order_ticket(
            symbol="NIFTY22DEC2625900CE",
            side="CE",
            lot_size=65,
            entry_ref=120.0,
            vwap=110.0,
            prev_low=112.0,
        )
        self.assertEqual(ticket.stop_loss, 110.0)
        self.assertEqual(ticket.risk_per_unit, 10.0)
        self.assertEqual(ticket.max_risk_inr, 650.0)
        self.assertEqual(ticket.target_1r, 130.0)
        self.assertEqual(ticket.target_2r, 140.0)

        # Slightly late entry @ 122 -> SL 110 (risk 12), reward to 140 = 18 -> R:R = 1.5 >= 1.25 -> ACCEPTABLE
        ok = evaluate_late_entry(
            trigger_price=120.0,
            current_ltp=122.0,
            structural_sl=110.0,
            lot_size=65,
            target_2r=140.0,
        )
        self.assertEqual(ok.verdict, "ACCEPTABLE")
        self.assertEqual(ok.reward_risk_ratio, 1.5)

        # Too late entry @ 132 -> SL 110 (risk 22), reward to 140 = 8 -> R:R = 0.36 < 1.25 -> SKIP_POOR_RR
        poor = evaluate_late_entry(
            trigger_price=120.0,
            current_ltp=132.0,
            structural_sl=110.0,
            lot_size=65,
            target_2r=140.0,
        )
        self.assertEqual(poor.verdict, "SKIP_POOR_RR")

        # Below SL -> INVALID_SL
        bad = evaluate_late_entry(
            trigger_price=120.0,
            current_ltp=108.0,
            structural_sl=110.0,
            lot_size=65,
            target_2r=140.0,
        )
        self.assertEqual(bad.verdict, "INVALID_SL")

        # Fresh SL max(ema9, higher_low) + <=10K affordability check
        fresh = evaluate_late_entry(
            trigger_price=120.0,
            current_ltp=125.0,
            structural_sl=110.0,
            lot_size=65,
            target_2r=150.0,
            ema9=115.0,
            latest_higher_low=117.0,
        )
        self.assertEqual(fresh.late_entry_sl, 117.0)
        self.assertTrue(fresh.affordable_10k)
        self.assertEqual(fresh.verdict, "ACCEPTABLE")

        # Over ₹10,000 live 1-lot cost (65 * 160 = 10,400) -> OVER_BUDGET_10K
        over_10k = evaluate_late_entry(
            trigger_price=120.0,
            current_ltp=160.0,
            structural_sl=110.0,
            lot_size=65,
            target_2r=240.0,
            ema9=145.0,
            latest_higher_low=148.0,
        )
        self.assertFalse(over_10k.affordable_10k)
        self.assertEqual(over_10k.verdict, "OVER_BUDGET_10K")

    def test_natural_language_query_and_inspect_dual_plan(self) -> None:
        self.assertEqual(parse_contract_query("nifty 26000 ce"), ("NIFTY", 26000.0, "CE"))
        self.assertEqual(parse_contract_query("nifty26000ce"), ("NIFTY", 26000.0, "CE"))
        self.assertEqual(parse_contract_query("sensex 85000 pe"), ("SENSEX", 85000.0, "PE"))
        self.assertEqual(parse_contract_query("reliance 1330 ce"), ("RELIANCE", 1330.0, "CE"))
        # Zerodha / Kite YYMON and OpenAlgo DDMONYY formats
        self.assertEqual(parse_contract_query("NTPC26DEC315PE"), ("NTPC", 315.0, "PE"))
        self.assertEqual(parse_contract_query("NTPC 26DEC 315PE"), ("NTPC", 315.0, "PE"))
        self.assertEqual(parse_contract_query("NTPC 26DEC 315 PE"), ("NTPC", 315.0, "PE"))
        self.assertEqual(parse_contract_query("NIFTY26DEC26000CE"), ("NIFTY", 26000.0, "CE"))
        self.assertEqual(parse_contract_query("SENSEX17DEC2685200CE"), ("SENSEX", 85200.0, "CE"))
        self.assertEqual(parse_contract_query("NTPC29DEC26315PE"), ("NTPC", 315.0, "PE"))
        self.assertEqual(parse_contract_query("NTPC 29DEC26 315PE"), ("NTPC", 315.0, "PE"))
        self.assertEqual(parse_contract_query("NTPC 29-DEC-26 315 PE"), ("NTPC", 315.0, "PE"))
        self.assertEqual(parse_contract_query("M&M 26DEC 2900 CALL"), ("M&M", 2900.0, "CE"))
        self.assertIsNone(parse_contract_query("NIFTY CE"))
        self.assertIsNone(parse_contract_query("NIFTY 26000"))

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "mock_nl.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE symtoken ("
                "id INTEGER PRIMARY KEY, symbol TEXT, brsymbol TEXT, name TEXT, "
                "exchange TEXT, brexchange TEXT, token TEXT, expiry TEXT, "
                "strike REAL, lotsize INTEGER, instrumenttype TEXT, tick_size REAL, contract_value REAL)"
            )
            rows = [
                ("NIFTY22DEC2626000CE", "NSE:NIFTY26000CE", "NIFTY", "NFO", "NFO", "1", "22-DEC-26", 26000.0, 65, "CE", 0.05, 0.0),
                ("NIFTY22DEC2626000PE", "NSE:NIFTY26000PE", "NIFTY", "NFO", "NFO", "2", "22-DEC-26", 26000.0, 65, "PE", 0.05, 0.0),
                ("RELIANCE29DEC261330CE", "NSE:RELIANCE1330CE", "RELIANCE", "NFO", "NFO", "3", "29-DEC-26", 1330.0, 500, "CE", 0.05, 0.0),
                ("RELIANCE29DEC261330PE", "NSE:RELIANCE1330PE", "RELIANCE", "NFO", "NFO", "4", "29-DEC-26", 1330.0, 500, "PE", 0.05, 0.0),
                ("NTPC29DEC26315CE", "NSE:NTPC315CE", "NTPC", "NFO", "NFO", "5", "29-DEC-26", 315.0, 1500, "CE", 0.05, 0.0),
                ("NTPC29DEC26315PE", "NSE:NTPC315PE", "NTPC", "NFO", "NFO", "6", "29-DEC-26", 315.0, 1500, "PE", 0.05, 0.0),
                ("SENSEX17DEC2685200CE", "BSE:SENSEX85200CE", "SENSEX", "BFO", "BFO", "7", "17-DEC-26", 85200.0, 20, "CE", 0.05, 0.0),
                ("SENSEX17DEC2685200PE", "BSE:SENSEX85200PE", "SENSEX", "BFO", "BFO", "8", "17-DEC-26", 85200.0, 20, "PE", 0.05, 0.0),
                ("SENSEX24DEC2685200CE", "BSE:SENSEX85200CE2", "SENSEX", "BFO", "BFO", "9", "24-DEC-26", 85200.0, 20, "CE", 0.05, 0.0),
                ("SENSEX24DEC2685200PE", "BSE:SENSEX85200PE2", "SENSEX", "BFO", "BFO", "10", "24-DEC-26", 85200.0, 20, "PE", 0.05, 0.0),
            ]
            conn.executemany(
                "INSERT INTO symtoken (symbol, brsymbol, name, exchange, brexchange, token, expiry, strike, lotsize, instrumenttype, tick_size, contract_value) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            conn.close()

            svc = SymbolMasterService(db_path=db_path)
            today = datetime.date(2026, 12, 14)
            res = svc.resolve_contract_query("nifty 26000 ce", today_ist=today)
            self.assertIsNotNone(res)
            self.assertEqual(res["selected_symbol"], "NIFTY22DEC2626000CE")
            self.assertEqual(res["pe_symbol"], "NIFTY22DEC2626000PE")
            self.assertEqual(res["lot_size"], 65)

            rel = svc.resolve_contract_query("reliance 1330 ce", today_ist=today)
            self.assertIsNotNone(rel)
            self.assertEqual(rel["selected_symbol"], "RELIANCE29DEC261330CE")
            self.assertEqual(rel["lot_size"], 500)

            for ntpc_q in ("NTPC26DEC315PE", "NTPC 26DEC 315PE", "NTPC29DEC26315PE"):
                ntpc = svc.resolve_contract_query(ntpc_q, today_ist=today)
                self.assertIsNotNone(ntpc, msg=ntpc_q)
                self.assertEqual(ntpc["selected_symbol"], "NTPC29DEC26315PE")
                self.assertEqual(ntpc["ce_symbol"], "NTPC29DEC26315CE")
                self.assertEqual(ntpc["lot_size"], 1500)

            sx_exact = svc.resolve_contract_query("SENSEX24DEC2685200CE", today_ist=today)
            self.assertIsNotNone(sx_exact)
            self.assertEqual(sx_exact["selected_symbol"], "SENSEX24DEC2685200CE")
            self.assertEqual(sx_exact["expiry"], "24-DEC-26")

            sx_kite = svc.resolve_contract_query("SENSEX17DEC2685200CE", today_ist=today)
            self.assertIsNotNone(sx_kite)
            self.assertEqual(sx_kite["selected_symbol"], "SENSEX17DEC2685200CE")
            self.assertEqual(sx_kite["pe_symbol"], "SENSEX17DEC2685200PE")

            spot_bars = _make_mock_bars([25800 + i * 5 for i in range(25)])
            ce_bars = _make_mock_bars([100 + i * 0.25 for i in range(25)], vols=[1000.0] * 24 + [1800.0], pullback_last=True)
            pe_bars = _make_mock_bars([150 - i * 1.2 for i in range(25)])

            insp = inspect_contract_setup(
                query="nifty 26000 ce",
                resolved=res,
                spot_bars=spot_bars,
                ce_bars=ce_bars,
                pe_bars=pe_bars,
                now_ist=datetime.datetime(2026, 12, 14, 10, 45, tzinfo=IST),
            )
            self.assertEqual(insp.scorecard.symbol, "NIFTY22DEC2626000CE")
            self.assertIsNotNone(insp.scorecard.vwap)
            self.assertIsNotNone(insp.evaluation.ce_indicators.day_low)
            self.assertGreater(insp.evaluation.ce_indicators.bounce_pct, 0.0)
            self.assertIsNotNone(insp.dual_plan.pullback_plan)
            self.assertEqual(insp.lifecycle.state, "ENTRY_TRIGGERED")

            # Extended case -> Breakout Continuation Plan populated
            dual_ext = build_dual_entry_plans(
                lot_size=65,
                close=130.0,
                high=131.0,
                prev_low=122.0,
                vwap=118.0,
                ema9=124.0,
                ext_pct=4.84,
            )
            self.assertIsNotNone(dual_ext.pullback_plan)
            self.assertIsNotNone(dual_ext.continuation_plan)
            self.assertGreater(dual_ext.continuation_plan.entry_ref, 130.0)


class TestScreenerBatchTwoStocks(unittest.TestCase):
    def test_two_stock_batch_populates_both_underlyings_per_underlying_multiquotes(self) -> None:
        from web_app.backend.routers import screener as screener_router
        from web_app.backend.schemas import RankedStockSpot, RegimeResponse

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "mock_batch.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE symtoken ("
                "id INTEGER PRIMARY KEY, symbol TEXT, brsymbol TEXT, name TEXT, "
                "exchange TEXT, brexchange TEXT, token TEXT, expiry TEXT, "
                "strike REAL, lotsize INTEGER, instrumenttype TEXT, tick_size REAL, contract_value REAL)"
            )
            rows = []
            # Use future expiry relative to any today_ist
            future_exp = (datetime.datetime.now(IST).date() + datetime.timedelta(days=15)).strftime("%d-%b-%y").upper()
            for st in range(1094, 1314, 20):
                for side in ("CE", "PE"):
                    rows.append((f"INFY29DEC26{st}{side}", f"NSE:INFY{st}{side}", "INFY", "NFO", "NFO", "1", future_exp, float(st), 400, side, 0.05, 0.0))
            for st in range(1560, 1780, 20):
                for side in ("CE", "PE"):
                    rows.append((f"ICICIBANK29DEC26{st}{side}", f"NSE:ICICIBANK{st}{side}", "ICICIBANK", "NFO", "NFO", "2", future_exp, float(st), 700, side, 0.05, 0.0))
            conn.executemany(
                "INSERT INTO symtoken (symbol, brsymbol, name, exchange, brexchange, token, expiry, strike, lotsize, instrumenttype, tick_size, contract_value) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            conn.close()

            local_cache = SingleFlightTTLCache()
            local_sm = SymbolMasterService(db_path=db_path, cache=local_cache)
            multiquote_calls: list[list[str]] = []

            class _FakeBroker:
                def is_rate_limited(self) -> bool:
                    return False

                def get_quote(self, sym: str, exch: str, **kwargs) -> dict:
                    return {"ltp": 1194.0 if sym == "INFY" else 1660.0}

                def get_multiquotes(self, symbols, exchange: str = "NSE") -> dict:
                    names = [item["symbol"] if isinstance(item, dict) else str(item) for item in symbols]
                    multiquote_calls.append(names)
                    return {
                        name: {"ltp": 12.5, "bid": 12.4, "ask": 12.6, "volume": 50000}
                        for name in names
                    }

            fake_regime = RegimeResponse(
                timestamp_ist=datetime.datetime.now(IST).isoformat(),
                vix=14.0,
                vix_regime="LOW_VOL_LE_16",
                routing_mode="INDEX_AND_STOCKS",
                indices=[],
                ranked_stocks=[
                    RankedStockSpot(symbol="INFY", exchange="NSE", ltp=1194.0, prev_close=1180.0, day_change_pct=1.19, abs_change_pct=1.19),
                    RankedStockSpot(symbol="ICICIBANK", exchange="NSE", ltp=1660.0, prev_close=1640.0, day_change_pct=1.22, abs_change_pct=1.22),
                ],
                total_stock_batches=1,
                cache_hit=False,
            )

            with (
                patch.object(screener_router, "_cache", local_cache),
                patch.object(screener_router, "_symbol_master", local_sm),
                patch.object(screener_router, "_get_broker", return_value=_FakeBroker()),
                patch.object(screener_router, "get_regime", return_value=fake_regime),
                patch("web_app.backend.routers.screener.time.sleep") as mock_sleep,
            ):
                resp = screener_router.get_screener_batch(batch=1, symbol=None, tier=None)

            self.assertEqual(len(resp.underlyings), 2)
            self.assertEqual(resp.underlyings[0].underlying, "INFY")
            self.assertEqual(resp.underlyings[1].underlying, "ICICIBANK")
            # 1 multiquotes call per underlying (max 22 contracts each), with 0.15s pause between the 2 stocks
            self.assertEqual(len(multiquote_calls), 2)
            self.assertEqual(len(multiquote_calls[0]), 22)
            self.assertEqual(len(multiquote_calls[1]), 22)
            mock_sleep.assert_called_once_with(0.15)
            # Both 1st and 2nd stock must have valid CE & PE quotes on every row
            for chain in resp.underlyings:
                self.assertEqual(len(chain.rows), 11)
                for row in chain.rows:
                    self.assertIsNotNone(row.ce)
                    self.assertIsNotNone(row.pe)
                    self.assertIsNotNone(row.ce.ltp)
                    self.assertIsNotNone(row.pe.ltp)


if __name__ == "__main__":
    unittest.main()
