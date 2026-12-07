import csv
import datetime
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from zoneinfo import ZoneInfo

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from scripts import eod_collect

IST = ZoneInfo("Asia/Kolkata")


def _sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _verify_sha256sums(archive_dir: str) -> None:
    sha_file = os.path.join(archive_dir, "SHA256SUMS")
    assert os.path.isfile(sha_file)
    with open(sha_file, "r", encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip()]
    assert len(lines) > 0
    for ln in lines:
        expected, rel = ln.split("  ", 1)
        actual = _sha256(os.path.join(archive_dir, rel))
        assert actual == expected, f"Checksum mismatch for {rel}: {actual} != {expected}"


class _MockOpenAlgoClient:
    def __init__(self, on_analyzer=None, pos_resp=None, ord_resp=None):
        self.calls = []
        self._on_analyzer = on_analyzer
        self._pos_resp = pos_resp
        self._ord_resp = ord_resp

    def analyzerstatus(self):
        self.calls.append("analyzerstatus")
        if self._on_analyzer:
            return self._on_analyzer()
        return {"status": "success", "data": {"analyze_mode": True}}

    def positionbook(self):
        self.calls.append("positionbook")
        if self._pos_resp is not None:
            return self._pos_resp
        return {"status": "success", "data": [{"symbol": "INFY", "quantity": 0}]}

    def orderbook(self):
        self.calls.append("orderbook")
        if self._ord_resp is not None:
            return self._ord_resp
        return {"status": "success", "data": {"orders": [{"orderid": "1", "order_status": "complete"}]}}


class TestEodCollector(unittest.TestCase):
    def _build_sample_repo(self, root: str, include_optional: bool = True) -> None:
        os.makedirs(os.path.join(root, "logs"), exist_ok=True)
        os.makedirs(os.path.join(root, "backups", "baseline_2026-12-07_round6b"), exist_ok=True)

        # CSV 1: Options Momentum (includes UTC+0 row crossing date + bad ts row)
        with open(os.path.join(root, "v3_paper_trades_log.csv"), "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Timestamp", "Symbol", "Qty", "Entry_Price", "Exit_Price", "Highest_Price", "Highest_Stage", "Exit_Reason", "Gross_PnL", "Net_PnL", "Cumulative_Daily_PnL"])
            w.writerow(["2026-12-07 18:45:00+00:00", "NIFTY08DEC2625500CE", "65", "100.0", "110.0", "112.0", "BREAKEVEN", "TARGET", "650.0", "595.0", "595.0"])  # 2026-12-08 00:15 IST -> excluded from 2026-12-07
            w.writerow(["2026-12-07 05:00:00Z", "SENSEX10DEC2684800CE", "20", "210.0", "225.0", "228.0", "PROFIT_TRAIL", "TRAIL_SL", "300.0", "245.0", "245.0"])  # 2026-12-07 10:30 IST -> included!
            w.writerow(["INVALID_DATE", "BADSYM", "20", "10.0", "11.0", "12.0", "INITIAL_SL", "SL", "20.0", "15.0", "15.0"])

        # CSV 2: Equity Intraday (20+ rows, mix of dates)
        with open(os.path.join(root, "equity_paper_trades_log.csv"), "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Timestamp", "Symbol", "Direction", "Qty", "Entry_Price", "Exit_Price", "Stop_Loss", "Highest_Stage", "Exit_Reason", "Gross_PnL", "Net_PnL", "Cumulative_Daily_PnL"])
            for i in range(18):
                w.writerow([f"2026-12-06 10:{10+i:02d}:00", "TCS", "LONG", "10", "2600", "2605", "2590", "INITIAL_SL", "TRAIL", "50", "40", str(40 * (i + 1))])
            w.writerow(["2026-12-07 11:05:00+05:30", "INFY", "LONG", "15", "1200.0", "1210.0", "1194.0", "PROFIT_TRAIL", "TARGET", "150.0", "130.0", "130.0"])

        # CSV 3: Legacy CSV
        with open(os.path.join(root, "paper_trades_log.csv"), "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Date", "Symbol", "Entry_Time", "Exit_Time", "Entry_Price", "Exit_Price", "Highest_Price", "Qty", "Gross_PnL", "Net_PnL", "Exit_Reason"])
            w.writerow(["2026-11-18", "SENSEX26NOV80800PE", "06:49:46", "06:50:02", "127.17", "141.87", "159.88", "20", "294.0", "280.55", "Trailed SL Hit"])

        # Telemetry JSONLs (>20 lines on Equity to prove full session capture, not tail 15)
        eq_events = []
        for idx in range(20):
            eq_events.append({"ts": f"2026-12-07T10:{15 + idx:02d}:00+05:30", "mode": "ANALYZE", "engine": "equity_sweep_v2_1", "state": "SETUP_ARMED", "substate": "AWAITING_RECLAIM", "event": "SWEEP_ARMED", "symbol": "TECHM", "direction": "SHORT", "daily_pnl": 0.0, "reject_reason": None, "mfe_r": 0.0, "mae_r": 0.0, "pnl_net": 0.0})
        eq_events.append({"ts": "2026-12-07T11:01:00+05:30", "mode": "ANALYZE", "engine": "equity_sweep_v2_1", "state": "HUNTING_SETUP", "substate": None, "event": "PRE_TRADE_GATE_REJECTED", "symbol": "TCS", "direction": "LONG", "daily_pnl": 0.0, "reject_reason": "INVALID_OR_MISSING_DEPTH", "mfe_r": 0.0, "mae_r": 0.0, "pnl_net": 0.0})
        eq_events.append({"ts": "2026-12-07T11:05:00+05:30", "mode": "ANALYZE", "engine": "equity_sweep_v2_1", "state": "HUNTING_SETUP", "substate": None, "event": "POSITION_CLOSED", "symbol": "INFY", "direction": "LONG", "daily_pnl": 130.0, "reject_reason": None, "mfe_r": 1.85, "mae_r": -0.25, "pnl_net": 130.0})
        with open(os.path.join(root, "logs", "equity_sweep_telemetry.jsonl"), "w", encoding="utf-8") as f:
            for e in eq_events:
                f.write(json.dumps(e) + "\n")

        if include_optional:
            with open(os.path.join(root, "logs", "v3_telemetry.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({"ts": "2026-12-07T09:58:00+05:30", "mode": "PAPER", "engine": "options_momentum", "state": "PRE_MARKET_INIT", "event": "SESSION_INIT", "symbol": "SENSEX10DEC2684800CE"}) + "\n")
                f.write(json.dumps({"ts": "2026-12-07T10:30:00+05:30", "mode": "PAPER", "engine": "options_momentum", "state": "HUNTING_SETUP", "event": "POSITION_CLOSED", "symbol": "SENSEX10DEC2684800CE", "pnl_net": 245.0}) + "\n")

        with open(os.path.join(root, "logs", "liquidity_vwap_telemetry.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": "2026-12-07T13:45:00+05:30", "mode": "PAPER", "engine": "liquidity_vwap", "state": "SETUP_ARMED", "event": "SWEEP_DETECTED", "level_id": "FSH_1026"}) + "\n")
            f.write(json.dumps({"ts": "2026-12-07T13:51:00+05:30", "mode": "PAPER", "engine": "liquidity_vwap", "state": "HUNTING_SETUP", "event": "SWEEP_EXPIRED", "reject_reason": "RECLAIM_TIMEOUT"}) + "\n")

        # Auxiliary forward_test telemetry with an EXECUTED record that MUST NOT mix into primary LIQ_VWAP
        with open(os.path.join(root, "logs", "forward_test_telemetry.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": "2026-12-07T14:00:00+05:30", "mode": "FORWARD_TEST", "engine": "liquidity_vwap", "state": "IN_POSITION", "event": "POSITION_CLOSED", "pnl_net": 999.0}) + "\n")

        # Runtime state snapshots
        with open(os.path.join(root, "logs", "equity_sweep_state.json"), "w", encoding="utf-8") as f:
            json.dump({"date": "2026-12-07", "phase": "SESSION_HANDOVER", "active_position": None, "pending_limit": None, "entry_blocked_unreconciled": False, "startup_history_pending": False, "trades_today": 1, "daily_pnl": 130.0}, f)
        with open(os.path.join(root, "logs", "options_momentum_state.json"), "w", encoding="utf-8") as f:
            json.dump({"date": "2026-12-07", "stage": "IDLE", "in_trade": False, "active_sym": "SENSEX10DEC2684800CE", "entry_reconciliation_blocked": False}, f)
        with open(os.path.join(root, "logs", "liquidity_vwap_state.json"), "w", encoding="utf-8") as f:
            json.dump({"date": "2026-12-07", "state": "SCANNING_LIQUIDITY", "index_name": "SENSEX", "active_position": None, "recovered_positions": [], "daily_realized_pnl": 0.0}, f)

    def _mock_cmd_runner_factory(self, wrapped_target=None, missing_target=None):
        def _runner(cmd, cwd=None, timeout=10):
            if cmd[:2] == ["git", "branch"]:
                return 0, "feat/phase2-engine-alignment\n", ""
            if cmd[:2] == ["git", "rev-parse"]:
                return 0, "2a367d5ed746dbe9ace907dd64adce7a7779a686\n", ""
            if cmd[:2] == ["git", "status"]:
                return 0, " M engines/equity_intraday/engine.py\n", ""
            if cmd[0] == "ps":
                return 0, "1459 1457 Mon python3 app.py\n2951 2949 Mon python3 engines/liquidity_vwap/live_runner.py --auto\n", ""
            if cmd[:2] == ["tmux", "display-message"]:
                target = cmd[4]
                if target == missing_target:
                    return 1, "", "can't find pane"
                if target == wrapped_target:
                    return 0, "options|2000|2000\n", ""
                return 0, f"{target}|55|2000\n", ""
            if cmd[:2] == ["tmux", "capture-pane"]:
                target = cmd[3]
                if target == missing_target:
                    return 1, "", "can't find pane"
                return 0, f"line1 {target}\n[429 COOLDOWN] sample alert on {target}\nline3 ok\n", ""
            return 0, "", ""
        return _runner

    def test_complete_collection_classifications_aux_isolation_and_source_integrity(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_sample_repo(tmp)
            src_hashes = {
                fn: _sha256(os.path.join(tmp, fn))
                for fn in ("v3_paper_trades_log.csv", "equity_paper_trades_log.csv", os.path.join("logs", "equity_sweep_telemetry.jsonl"))
            }
            client = _MockOpenAlgoClient()
            today_ptr = os.path.join(tmp, "logs", "today_eod_raw.txt")
            manifest = eod_collect.run_collection(
                repo_root=tmp,
                session_date="2026-12-07",
                today_raw_path=today_ptr,
                cmd_runner=self._mock_cmd_runner_factory(),
                client_factory=lambda _r: client,
                ref_ist_override=datetime.datetime(2026, 12, 7, 15, 25, 0, tzinfo=IST),
            )
            # Zero duplicate broker requests
            self.assertEqual(client.calls, ["analyzerstatus", "positionbook", "orderbook"])
            self.assertEqual(manifest["source_statuses"]["broker_snapshot"], "VERIFIED_FLAT")

            # Verify source files completely unmodified
            for fn, before in src_hashes.items():
                self.assertEqual(_sha256(os.path.join(tmp, fn)), before)

            # Checksums valid for entire archive
            arch = manifest["archive_dir"]
            _verify_sha256sums(arch)
            self.assertTrue(os.path.isfile(today_ptr))

            # Verify IST timestamp conversion & invalid timestamp logging on CSVs
            with open(os.path.join(arch, "eod_raw.txt"), "r", encoding="utf-8") as f:
                raw_txt = f.read()
            self.assertIn("SENSEX10DEC2684800CE", raw_txt)
            self.assertNotIn("2026-12-07 18:45:00+00:00", raw_txt.split("[6. PRIMARY ENGINE TELEMETRY")[0])
            self.assertIn("INVALID_TIMESTAMPS:", raw_txt)

            # Full >15-line Equity telemetry captured & DETECTED != EXECUTED
            with open(os.path.join(arch, "telemetry", "equity_sweep_telemetry_2026-12-07.jsonl"), "r", encoding="utf-8") as f:
                eq_lines = f.read().splitlines()
            self.assertEqual(len(eq_lines), 22)

            # Auxiliary forward_test record NOT mixed into primary LIQ_VWAP
            with open(os.path.join(arch, "telemetry", "liquidity_vwap_telemetry_2026-12-07.jsonl"), "r", encoding="utf-8") as f:
                lv_lines = [json.loads(ln) for ln in f if ln.strip()]
            self.assertEqual(len(lv_lines), 2)
            self.assertEqual(sum(1 for r in lv_lines if r["event"] == "POSITION_CLOSED"), 0)

    def test_429_cooldown_before_and_during_broker_snapshot_and_api_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_sample_repo(tmp)
            rl_path = os.path.join(tmp, "logs", "rest_rate_limit_lock.json")

            # A. Cooldown already active before first call -> 0 broker REST calls -> NOT_VERIFIED
            with open(rl_path, "w", encoding="utf-8") as f:
                json.dump({"until_epoch": time.time() + 120.0, "reason": "broker_429_cooldown"}, f)
            c1 = _MockOpenAlgoClient()
            m1 = eod_collect.run_collection(
                repo_root=tmp,
                session_date="2026-12-07",
                rate_limit_lock_path=rl_path,
                today_raw_path=os.path.join(tmp, "logs", "today_eod_raw.txt"),
                cmd_runner=self._mock_cmd_runner_factory(),
                client_factory=lambda _r: c1,
                ref_ist_override=datetime.datetime(2026, 12, 7, 15, 25, 0, tzinfo=IST),
            )
            self.assertEqual(c1.calls, [])
            self.assertEqual(m1["source_statuses"]["broker_snapshot"], "NOT_VERIFIED")
            self.assertEqual(m1["completeness"], "PARTIAL")

            # B. Cooldown activates right after analyzerstatus() -> skips positionbook/orderbook -> NOT_VERIFIED
            os.remove(rl_path)
            def _trip_429():
                with open(rl_path, "w", encoding="utf-8") as f:
                    json.dump({"until_epoch": time.time() + 60.0}, f)
                return {"status": "success", "data": {"analyze_mode": True}}

            c2 = _MockOpenAlgoClient(on_analyzer=_trip_429)
            m2 = eod_collect.run_collection(
                repo_root=tmp,
                session_date="2026-12-07",
                rate_limit_lock_path=rl_path,
                today_raw_path=os.path.join(tmp, "logs", "today_eod_raw.txt"),
                cmd_runner=self._mock_cmd_runner_factory(),
                client_factory=lambda _r: c2,
                ref_ist_override=datetime.datetime(2026, 12, 7, 15, 26, 0, tzinfo=IST),
            )
            self.assertEqual(c2.calls, ["analyzerstatus"])
            self.assertEqual(m2["source_statuses"]["broker_snapshot"], "NOT_VERIFIED")

            # C. positionbook returns error -> NOT_VERIFIED (never VERIFIED_FLAT)
            os.remove(rl_path)
            c3 = _MockOpenAlgoClient(pos_resp={"status": "error", "message": "timeout"})
            m3 = eod_collect.run_collection(
                repo_root=tmp,
                session_date="2026-12-07",
                rate_limit_lock_path=rl_path,
                today_raw_path=os.path.join(tmp, "logs", "today_eod_raw.txt"),
                cmd_runner=self._mock_cmd_runner_factory(),
                client_factory=lambda _r: c3,
                ref_ist_override=datetime.datetime(2026, 12, 7, 15, 27, 0, tzinfo=IST),
            )
            self.assertEqual(c3.calls, ["analyzerstatus", "positionbook"])
            self.assertEqual(m3["source_statuses"]["broker_snapshot"], "NOT_VERIFIED")

    def test_tmux_wrap_missing_files_and_collision_preserves_prior_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_sample_repo(tmp, include_optional=False)
            today_ptr = os.path.join(tmp, "logs", "today_eod_raw.txt")
            c1 = _MockOpenAlgoClient()
            m1 = eod_collect.run_collection(
                repo_root=tmp,
                session_date="2026-12-08",
                today_raw_path=today_ptr,
                cmd_runner=self._mock_cmd_runner_factory(wrapped_target="algo_sess0:0", missing_target="algo_sess0:2"),
                client_factory=lambda _r: c1,
                ref_ist_override=datetime.datetime(2026, 12, 8, 15, 25, 0, tzinfo=IST),
            )
            self.assertEqual(os.path.basename(m1["archive_dir"]), "2026-12-08")
            self.assertFalse(m1["archive_collision"])
            self.assertEqual(m1["source_statuses"]["tmux:options"], "PARTIAL")
            self.assertEqual(m1["source_statuses"]["tmux:liq_vwap"], "MISSING")
            self.assertEqual(m1["source_statuses"]["telemetry:v3_telemetry.jsonl"], "MISSING")
            self.assertEqual(m1["completeness"], "PARTIAL")
            first_raw_sha = _sha256(os.path.join(m1["archive_dir"], "eod_raw.txt"))

            # Re-run on same session date -> creates non-overwriting timestamped archive; prior archive untouched!
            c2 = _MockOpenAlgoClient()
            m2 = eod_collect.run_collection(
                repo_root=tmp,
                session_date="2026-12-08",
                today_raw_path=today_ptr,
                cmd_runner=self._mock_cmd_runner_factory(),
                client_factory=lambda _r: c2,
                ref_ist_override=datetime.datetime(2026, 12, 8, 15, 30, 12, tzinfo=IST),
            )
            self.assertTrue(m2["archive_collision"])
            self.assertEqual(os.path.basename(m2["archive_dir"]), "2026-12-08__153012")
            self.assertEqual(_sha256(os.path.join(m1["archive_dir"], "eod_raw.txt")), first_raw_sha)
            _verify_sha256sums(m1["archive_dir"])
            _verify_sha256sums(m2["archive_dir"])

    def test_collect_eod_shell_syntax(self):
        res = subprocess.run(["bash", "-n", os.path.join(REPO_ROOT, "collect_eod.sh")], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
