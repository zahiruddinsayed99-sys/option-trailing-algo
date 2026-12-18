#!/usr/bin/env python3
"""Read-only, non-invasive SwingPilot EOD evidence collector and archive builder."""

from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = datetime.timezone.utc

DEFAULT_TMUX_TARGETS: Tuple[Tuple[str, str], ...] = (
    ("options", "algo_sess0:0"),
    ("equity", "algo_sess0:1"),
    ("liq_vwap", "algo_sess0:2"),
    ("openalgo", "openalgo:0"),
)

CSV_SPECS: Tuple[Dict[str, str], ...] = (
    {
        "filename": "v3_paper_trades_log.csv",
        "engine": "options_momentum",
        "ts_col": "Timestamp",
        "time_col": "",
        "role": "primary",
    },
    {
        "filename": "equity_paper_trades_log.csv",
        "engine": "equity_intraday",
        "ts_col": "Timestamp",
        "time_col": "",
        "role": "primary",
    },
    {
        "filename": "paper_trades_log.csv",
        "engine": "legacy_v1",
        "ts_col": "Date",
        "time_col": "Exit_Time",
        "role": "legacy",
    },
)

PRIMARY_TELEMETRY_SPECS: Tuple[Dict[str, str], ...] = (
    {"relpath": os.path.join("logs", "v3_telemetry.jsonl"), "engine": "options_momentum"},
    {"relpath": os.path.join("logs", "equity_sweep_telemetry.jsonl"), "engine": "equity_intraday"},
    {"relpath": os.path.join("logs", "liquidity_vwap_telemetry.jsonl"), "engine": "liquidity_vwap"},
)

AUXILIARY_TELEMETRY_SPECS: Tuple[Dict[str, str], ...] = (
    {"relpath": os.path.join("logs", "forward_test_telemetry.jsonl"), "engine": "liq_vwap_forward_test_aux"},
)

RUNTIME_STATE_RELPATHS: Tuple[str, ...] = (
    os.path.join("logs", "options_momentum_state.json"),
    os.path.join("logs", "equity_sweep_state.json"),
    os.path.join("logs", "liquidity_vwap_state.json"),
    os.path.join("logs", "market_regime_state.json"),
    os.path.join("logs", "rest_rate_limit_lock.json"),
    os.path.join("logs", "active_options_config.json"),
    os.path.join("logs", "forward_test_state.json"),
)

SAFETY_KEYWORDS: Tuple[str, ...] = (
    "429",
    "COOLDOWN",
    "FAIL",
    "ERROR",
    "CRITICAL",
    "EXCEPTION",
    "TRACEBACK",
    "FEED_STALE",
    "FEED_DEAD",
    "FEED STALE",
    "FEED DEAD",
    "WS DESYNC",
    "ORPHAN",
    "UNRESOLVED",
    "UNKNOWN",
    "RECONCILE",
    "DUPLICATE",
    "HYDRATION_DEFERRED",
    "RECOVERY_REQUIRED",
    "DAILY_HALT",
)

DETECTED_EVENTS = {"SWEEP_ARMED", "SWEEP_DETECTED"}
QUALIFIED_OR_REJECTED_EVENTS = {
    "CANDIDATE_REJECTED",
    "PRE_TRADE_GATE_REJECTED",
    "RECLAIM_WINDOW_EXPIRED",
    "MSS_INVALIDATED",
    "SWEEP_OVEREXTENDED_ABORT",
    "ABORT_OPTION_VWAP",
    "ENTRY_ORDER_REJECTED",
    "LIMIT_TTL_EXPIRED",
    "LIMIT_WINDOW_END_CANCELLED",
    "LIMIT_ORDER_CANCELLED_OR_REJECTED",
    "SWEEP_EXPIRED",
}
EXECUTED_EVENTS = {"ENTRY_FILLED", "POSITION_CLOSED", "EXIT_CONFIRMED"}
SAFETY_TELEMETRY_EVENTS = {
    "STARTUP_RECONCILIATION_API_ERROR",
    "STARTUP_HISTORY_HYDRATION_DEFERRED",
    "OUTAGE_RECONCILED_OK",
    "OUTAGE_RECONCILE_FAILED",
    "OUTAGE_ADOPTED_BROKER_POSITION",
    "RESTART_ADOPTED_ORPHAN_POSITION",
    "ENTRY_RECONCILE_REQUIRED",
    "EXIT_RECONCILE_DEFERRED",
    "EXIT_VERIFICATION_PENDING",
    "EXIT_SUBMISSION_UNKNOWN",
    "LIMIT_CANCEL_UNCERTAIN_PRESERVED",
    "LOOP_TRANSIENT_EXCEPTION",
    "DAILY_HALT",
    "DAILY_HALT_ON_INIT",
}


def now_ist() -> datetime.datetime:
    """Return current timezone-aware datetime in Asia/Kolkata."""
    return datetime.datetime.now(IST)


def parse_ts_ist(raw: Any) -> Optional[datetime.datetime]:
    """Parse an ISO/datetime/date string and normalize it to Asia/Kolkata, or return None."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            d = datetime.date.fromisoformat(s)
            return datetime.datetime(d.year, d.month, d.day, tzinfo=IST)
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IST)
        return dt.astimezone(IST)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%d-%m-%Y %H:%M:%S"):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            return dt.replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _default_cmd_runner(cmd: Sequence[str], cwd: Optional[str] = None, timeout: int = 10) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except Exception as exc:
        return 1, "", str(exc)


def allocate_archive_dir(archive_root: str, session_date: str, ref_ist: datetime.datetime) -> Tuple[str, bool]:
    """Allocate a unique, non-overwriting archive directory for the session date."""
    os.makedirs(archive_root, exist_ok=True)
    primary = os.path.join(archive_root, session_date)
    if not os.path.exists(primary):
        os.makedirs(primary, exist_ok=False)
        collision = False
        chosen = primary
    else:
        collision = True
        stamp = ref_ist.strftime("%H%M%S")
        candidate = os.path.join(archive_root, f"{session_date}__{stamp}")
        seq = 2
        while os.path.exists(candidate):
            candidate = os.path.join(archive_root, f"{session_date}__{stamp}_{seq:02d}")
            seq += 1
        os.makedirs(candidate, exist_ok=False)
        chosen = candidate

    for sub in (
        "trades",
        os.path.join("trades", "sources"),
        "telemetry",
        os.path.join("telemetry", "sources"),
        os.path.join("telemetry", "auxiliary"),
        "runtime_states",
        "tmux",
    ):
        os.makedirs(os.path.join(chosen, sub), exist_ok=True)
    return chosen, collision


def _check_cross_process_429(lock_path: str) -> Tuple[bool, dict]:
    """Read cross-process 429 cooldown file without mutating it."""
    if not lock_path or not os.path.isfile(lock_path):
        return False, {}
    try:
        with open(lock_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return False, {}
        until_ep = float(data.get("until_epoch", 0.0) or 0.0)
        now_ep = datetime.datetime.now(UTC).timestamp()
        return until_ep > now_ep, data
    except Exception as exc:
        return False, {"read_error": str(exc)}


def collect_system_status(
    repo_root: str,
    ref_ist: datetime.datetime,
    cmd_runner: Callable[..., Tuple[int, str, str]] = _default_cmd_runner,
) -> Dict[str, Any]:
    """Collect read-only git, baseline hash, process, HTTP, and status.sh snapshots."""
    rc_br, out_br, err_br = cmd_runner(["git", "branch", "--show-current"], cwd=repo_root)
    rc_hd, out_hd, err_hd = cmd_runner(["git", "rev-parse", "HEAD"], cwd=repo_root)
    rc_st, out_st, err_st = cmd_runner(["git", "status", "-s"], cwd=repo_root)
    rc_ps, out_ps, err_ps = cmd_runner(
        ["ps", "-eo", "pid,ppid,lstart,etime,args"], cwd=repo_root
    )

    matching_procs: List[str] = []
    if rc_ps == 0:
        for line in out_ps.splitlines():
            if any(
                tok in line
                for tok in (
                    "app.py",
                    "options_momentum/engine.py",
                    "equity_intraday/engine.py",
                    "liquidity_vwap/live_runner.py",
                )
            ) and "eod_collect.py" not in line:
                matching_procs.append(line.strip())

    baseline_sha_path = os.path.join(repo_root, "backups", "baseline_2026-12-07_round6b", "SHA256SUMS.txt")
    baseline_status = "MISSING"
    baseline_output = ""
    if os.path.isfile(baseline_sha_path):
        rc_sha, out_sha, err_sha = cmd_runner(["sha256sum", "-c", baseline_sha_path], cwd=repo_root)
        baseline_status = "OK" if rc_sha == 0 else "MISMATCH"
        baseline_output = (out_sha + err_sha).strip()

    status_sh_path = os.path.join(repo_root, "status.sh")
    status_sh_out = ""
    status_sh_ok = False
    if os.path.isfile(status_sh_path):
        rc_s, out_s, err_s = cmd_runner(["bash", status_sh_path], cwd=repo_root, timeout=10)
        status_sh_ok = rc_s == 0
        status_sh_out = (out_s + err_s).strip()
    else:
        status_sh_out = "status.sh MISSING"

    return {
        "collected_at_ist": ref_ist.isoformat(),
        "repo_root": repo_root,
        "git_branch": out_br.strip() if rc_br == 0 else f"UNAVAILABLE({err_br.strip()})",
        "git_head": out_hd.strip() if rc_hd == 0 else f"UNAVAILABLE({err_hd.strip()})",
        "git_status_lines": out_st.splitlines() if rc_st == 0 else [f"UNAVAILABLE({err_st.strip()})"],
        "baseline_check_status": baseline_status,
        "baseline_check_output": baseline_output,
        "status_sh_ok": status_sh_ok,
        "status_sh_output": status_sh_out,
        "running_processes": matching_procs,
    }


def collect_runtime_states(repo_root: str, runtime_dir: str, ref_ist: datetime.datetime) -> Dict[str, Any]:
    """Copy existing JSON runtime states verbatim and summarize engine self-reported state."""
    results: Dict[str, Any] = {
        "collected_at_ist": ref_ist.isoformat(),
        "authority_note": "Engine self-reported disk state snapshots (distinct from verified broker state).",
        "files": {},
        "engine_reported_exposure": {},
    }
    for relpath in RUNTIME_STATE_RELPATHS:
        src = os.path.join(repo_root, relpath)
        name = os.path.basename(relpath)
        entry: Dict[str, Any] = {"source_path": relpath}
        if not os.path.isfile(src):
            entry["status"] = "MISSING"
            results["files"][name] = entry
            continue
        dst = os.path.join(runtime_dir, name)
        try:
            shutil.copy2(src, dst)
            st = os.stat(src)
            mtime_ist = datetime.datetime.fromtimestamp(st.st_mtime, tz=IST).isoformat()
            with open(src, "r", encoding="utf-8") as f:
                data = json.load(f)
            entry["status"] = "OK"
            entry["archived_copy"] = os.path.join("runtime_states", name)
            entry["file_mtime_ist"] = mtime_ist
            entry["data"] = data
        except Exception as exc:
            entry["status"] = "PARTIAL"
            entry["error"] = str(exc)
        results["files"][name] = entry

    eq = (results["files"].get("equity_sweep_state.json") or {}).get("data") or {}
    opt = (results["files"].get("options_momentum_state.json") or {}).get("data") or {}
    liq = (results["files"].get("liquidity_vwap_state.json") or {}).get("data") or {}

    results["engine_reported_exposure"] = {
        "equity": {
            "date": eq.get("date"),
            "phase": eq.get("phase"),
            "active_position": eq.get("active_position"),
            "pending_limit": eq.get("pending_limit"),
            "entry_blocked_unreconciled": eq.get("entry_blocked_unreconciled"),
            "reconcile_required_after_outage": eq.get("reconcile_required_after_outage"),
            "startup_history_pending": eq.get("startup_history_pending"),
            "or_levels": eq.get("or_levels"),
            "trades_today": eq.get("trades_today"),
            "daily_pnl": eq.get("daily_pnl"),
        },
        "options_momentum": {
            "date": opt.get("date"),
            "stage": opt.get("stage"),
            "in_trade": opt.get("in_trade"),
            "active_sym": opt.get("active_sym"),
            "entry_reconciliation_blocked": opt.get("entry_reconciliation_blocked"),
        },
        "liq_vwap": {
            "date": liq.get("date"),
            "state": liq.get("state"),
            "index_name": liq.get("index_name"),
            "active_position": liq.get("active_position"),
            "recovered_positions": liq.get("recovered_positions"),
            "daily_realized_pnl": liq.get("daily_realized_pnl"),
        },
    }
    return results


def _default_openalgo_client_factory(repo_root: str) -> Any:
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    import config
    from openalgo import api

    return api(api_key=config.OPENALGO_API_KEY, host=config.OPENALGO_HOST, timeout=8.0)


def collect_broker_snapshot(
    repo_root: str,
    rate_limit_lock_path: str,
    ref_ist: datetime.datetime,
    runtime_states: Dict[str, Any],
    skip_rest: bool = False,
    client_factory: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Perform sequential one-shot read-only OpenAlgo checks, honoring 429 cooldown before every call."""
    rl_active_init, rl_data_init = _check_cross_process_429(rate_limit_lock_path)
    snapshot: Dict[str, Any] = {
        "collected_at_ist": ref_ist.isoformat(),
        "broker_status": "NOT_VERIFIED",
        "reason": None,
        "analyze_mode": None,
        "open_positions": None,
        "open_orders": None,
        "total_orders_count": None,
        "rate_limit_lock_before": {"active": rl_active_init, "data": rl_data_init},
        "endpoints_called": [],
        "skipped_endpoints": [],
        "errors": [],
        "engine_reported_exposure": runtime_states.get("engine_reported_exposure", {}),
    }

    if skip_rest:
        snapshot["reason"] = "rest_skipped_by_flag"
        snapshot["skipped_endpoints"] = ["analyzerstatus", "positionbook", "orderbook"]
        return snapshot

    factory = client_factory or _default_openalgo_client_factory
    try:
        client = factory(repo_root)
    except Exception as exc:
        snapshot["reason"] = f"client_init_error:{exc}"
        snapshot["errors"].append(snapshot["reason"])
        snapshot["skipped_endpoints"] = ["analyzerstatus", "positionbook", "orderbook"]
        return snapshot

    endpoints = ("analyzerstatus", "positionbook", "orderbook")
    raw_results: Dict[str, Any] = {}

    for idx, ep in enumerate(endpoints):
        rl_now, rl_info = _check_cross_process_429(rate_limit_lock_path)
        if rl_now:
            snapshot["reason"] = "rest_429_cooldown_active"
            snapshot["rate_limit_lock_during"] = rl_info
            snapshot["skipped_endpoints"].extend(endpoints[idx:])
            return snapshot
        try:
            fn = getattr(client, ep)
            resp = fn()
            snapshot["endpoints_called"].append(ep)
            if not isinstance(resp, dict) or resp.get("status") != "success":
                msg = resp.get("message") if isinstance(resp, dict) else repr(resp)
                snapshot["reason"] = f"{ep}_api_unavailable"
                snapshot["errors"].append(f"{ep}: {msg}")
                snapshot["skipped_endpoints"].extend(endpoints[idx + 1 :])
                return snapshot
            raw_results[ep] = resp
        except Exception as exc:
            snapshot["endpoints_called"].append(ep)
            snapshot["reason"] = f"{ep}_exception"
            snapshot["errors"].append(f"{ep}: {exc}")
            snapshot["skipped_endpoints"].extend(endpoints[idx + 1 :])
            return snapshot

    an_data = raw_results["analyzerstatus"].get("data")
    if not isinstance(an_data, dict) or "analyze_mode" not in an_data:
        snapshot["reason"] = "analyzerstatus_missing_analyze_mode"
        snapshot["errors"].append("analyzerstatus data missing analyze_mode")
        return snapshot

    pos_rows = raw_results["positionbook"].get("data")
    if not isinstance(pos_rows, list):
        snapshot["reason"] = "positionbook_invalid_payload"
        snapshot["errors"].append("positionbook data is not a list")
        return snapshot

    ord_data = raw_results["orderbook"].get("data")
    if isinstance(ord_data, dict) and isinstance(ord_data.get("orders"), list):
        orders = ord_data["orders"]
    elif isinstance(ord_data, list):
        orders = ord_data
    else:
        snapshot["reason"] = "orderbook_invalid_payload"
        snapshot["errors"].append("orderbook data does not contain a valid orders list")
        return snapshot

    open_pos = [
        p
        for p in pos_rows
        if isinstance(p, dict)
        and int(float(p.get("quantity") or p.get("netqty") or p.get("net_quantity") or 0)) != 0
    ]
    open_ord_statuses = {"open", "pending", "trigger pending", "after market order req received"}
    open_ords = [
        o
        for o in orders
        if isinstance(o, dict) and str(o.get("order_status", "") or "").lower() in open_ord_statuses
    ]

    snapshot["analyze_mode"] = bool(an_data["analyze_mode"])
    snapshot["open_positions"] = open_pos
    snapshot["open_orders"] = open_ords
    snapshot["total_orders_count"] = len(orders)
    snapshot["broker_status"] = "VERIFIED_FLAT" if (not open_pos and not open_ords) else "VERIFIED_OPEN"
    snapshot["reason"] = "all_broker_endpoints_ok"
    return snapshot


def collect_csv_trades(repo_root: str, trades_dir: str, session_date: str) -> Dict[str, Any]:
    """Collect full source CSVs and session-filtered records with IST timestamp normalization."""
    out: Dict[str, Any] = {"session_date": session_date, "files": {}, "discovered_extra_csvs": []}
    known_names = {s["filename"] for s in CSV_SPECS}

    for fname in sorted(os.listdir(repo_root)) if os.path.isdir(repo_root) else []:
        if fname.endswith(".csv") and fname not in known_names:
            out["discovered_extra_csvs"].append(fname)

    for spec in CSV_SPECS:
        fname = spec["filename"]
        src = os.path.join(repo_root, fname)
        rec: Dict[str, Any] = {
            "source_file": fname,
            "engine": spec["engine"],
            "role": spec["role"],
            "status": "MISSING",
            "total_rows": 0,
            "session_rows_count": 0,
            "session_rows": [],
            "invalid_timestamps": [],
        }
        if not os.path.isfile(src):
            out["files"][fname] = rec
            continue

        shutil.copy2(src, os.path.join(trades_dir, "sources", fname))
        try:
            with open(src, "r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                fieldnames = list(reader.fieldnames or [])
                rows = list(reader)
            rec["total_rows"] = len(rows)
            session_rows: List[dict] = []
            for idx, row in enumerate(rows, start=1):
                raw_ts = row.get(spec["ts_col"])
                if spec["time_col"] and raw_ts and row.get(spec["time_col"]):
                    raw_combined = f"{str(raw_ts).strip()} {str(row[spec['time_col']]).strip()}"
                else:
                    raw_combined = raw_ts
                parsed = parse_ts_ist(raw_combined)
                if parsed is None:
                    rec["invalid_timestamps"].append({"row": idx, "raw": raw_combined})
                    continue
                if parsed.date().isoformat() == session_date:
                    session_rows.append(dict(row))

            stem = os.path.splitext(fname)[0]
            filtered_path = os.path.join(trades_dir, f"{stem}_{session_date}.csv")
            with open(filtered_path, "w", encoding="utf-8", newline="") as out_f:
                writer = csv.DictWriter(out_f, fieldnames=fieldnames)
                if fieldnames:
                    writer.writeheader()
                    writer.writerows(session_rows)

            rec["session_rows_count"] = len(session_rows)
            rec["session_rows"] = session_rows
            rec["filtered_file"] = os.path.join("trades", f"{stem}_{session_date}.csv")
            rec["archived_source"] = os.path.join("trades", "sources", fname)
            rec["status"] = "PARTIAL" if rec["invalid_timestamps"] else "OK"
        except Exception as exc:
            rec["status"] = "PARTIAL"
            rec["error"] = str(exc)

        out["files"][fname] = rec

    return out


def _collect_single_jsonl(
    repo_root: str,
    relpath: str,
    engine_label: str,
    dest_source_dir: str,
    dest_filtered_dir: str,
    session_date: str,
) -> Dict[str, Any]:
    src = os.path.join(repo_root, relpath)
    base = os.path.basename(relpath)
    stem = os.path.splitext(base)[0]
    info: Dict[str, Any] = {
        "source_path": relpath,
        "engine": engine_label,
        "status": "MISSING",
        "total_lines": 0,
        "session_records_count": 0,
        "invalid_json_lines": [],
        "invalid_timestamps": [],
        "event_counts": {},
        "classification": {
            "DETECTED": {},
            "QUALIFIED_OR_REJECTED": {},
            "EXECUTED": {},
            "SAFETY_AND_RECOVERY": {},
            "LIFECYCLE_OTHER": {},
        },
        "session_records": [],
    }
    if not os.path.isfile(src):
        return info

    shutil.copy2(src, os.path.join(dest_source_dir, base))
    session_recs: List[Dict[str, Any]] = []
    event_counts: Dict[str, int] = {}

    try:
        with open(src, "r", encoding="utf-8") as f:
            lines = f.readlines()
        info["total_lines"] = len(lines)
        for line_no, raw in enumerate(lines, start=1):
            txt = raw.strip()
            if not txt:
                continue
            try:
                obj = json.loads(txt)
            except Exception as exc:
                info["invalid_json_lines"].append({"line": line_no, "error": str(exc)})
                continue
            if not isinstance(obj, dict):
                info["invalid_json_lines"].append({"line": line_no, "error": "non_dict_json"})
                continue
            ts_ist = parse_ts_ist(obj.get("ts") or obj.get("timestamp"))
            if ts_ist is None:
                info["invalid_timestamps"].append({"line": line_no, "raw": obj.get("ts") or obj.get("timestamp")})
                continue
            if ts_ist.date().isoformat() != session_date:
                continue

            obj_copy = dict(obj)
            obj_copy["_ts_ist"] = ts_ist.isoformat()
            session_recs.append(obj_copy)

            ev = str(obj.get("event") or "UNKNOWN")
            event_counts[ev] = event_counts.get(ev, 0) + 1
            if ev in DETECTED_EVENTS:
                bucket = "DETECTED"
            elif ev in QUALIFIED_OR_REJECTED_EVENTS:
                bucket = "QUALIFIED_OR_REJECTED"
            elif ev in EXECUTED_EVENTS:
                bucket = "EXECUTED"
            elif ev in SAFETY_TELEMETRY_EVENTS:
                bucket = "SAFETY_AND_RECOVERY"
            else:
                bucket = "LIFECYCLE_OTHER"
            b_map = info["classification"][bucket]
            b_map[ev] = b_map.get(ev, 0) + 1

        filtered_path = os.path.join(dest_filtered_dir, f"{stem}_{session_date}.jsonl")
        with open(filtered_path, "w", encoding="utf-8") as out_f:
            for r in session_recs:
                out_r = {k: v for k, v in r.items() if k != "_ts_ist"}
                out_f.write(json.dumps(out_r, ensure_ascii=False) + "\n")

        info["session_records_count"] = len(session_recs)
        info["event_counts"] = event_counts
        info["session_records"] = session_recs
        info["filtered_file"] = os.path.relpath(filtered_path, os.path.dirname(dest_filtered_dir))
        info["status"] = "PARTIAL" if (info["invalid_json_lines"] or info["invalid_timestamps"]) else "OK"
    except Exception as exc:
        info["status"] = "PARTIAL"
        info["error"] = str(exc)

    return info


def collect_telemetry(repo_root: str, telemetry_dir: str, session_date: str) -> Dict[str, Any]:
    """Collect primary engine telemetry and auxiliary forward-test telemetry separately."""
    primary: Dict[str, Any] = {}
    for spec in PRIMARY_TELEMETRY_SPECS:
        name = os.path.basename(spec["relpath"])
        primary[name] = _collect_single_jsonl(
            repo_root=repo_root,
            relpath=spec["relpath"],
            engine_label=spec["engine"],
            dest_source_dir=os.path.join(telemetry_dir, "sources"),
            dest_filtered_dir=telemetry_dir,
            session_date=session_date,
        )

    auxiliary: Dict[str, Any] = {}
    for spec in AUXILIARY_TELEMETRY_SPECS:
        name = os.path.basename(spec["relpath"])
        res = _collect_single_jsonl(
            repo_root=repo_root,
            relpath=spec["relpath"],
            engine_label=spec["engine"],
            dest_source_dir=os.path.join(telemetry_dir, "auxiliary"),
            dest_filtered_dir=os.path.join(telemetry_dir, "auxiliary"),
            session_date=session_date,
        )
        res["isolation_note"] = "NON_PRIMARY_AUXILIARY: Never mix counts with primary LIQ_VWAP telemetry."
        auxiliary[name] = res

    return {"session_date": session_date, "primary": primary, "auxiliary": auxiliary}


def collect_tmux_captures(
    tmux_dir: str,
    targets: Sequence[Tuple[str, str]] = DEFAULT_TMUX_TARGETS,
    cmd_runner: Callable[..., Tuple[int, str, str]] = _default_cmd_runner,
) -> Dict[str, Any]:
    """Capture full available TMUX scrollback (-S -) and flag buffer wrap as PARTIAL."""
    out: Dict[str, Any] = {"panes": {}}
    for label, target in targets:
        rec: Dict[str, Any] = {
            "label": label,
            "target": target,
            "status": "MISSING",
            "window_name": None,
            "history_size": None,
            "history_limit": None,
            "captured_lines": 0,
            "file": None,
            "notes": [],
        }
        rc_meta, out_meta, err_meta = cmd_runner(
            ["tmux", "display-message", "-p", "-t", target, "#{window_name}|#{history_size}|#{history_limit}"]
        )
        if rc_meta != 0:
            rec["notes"].append(f"tmux_meta_unavailable:{err_meta.strip()}")
            out["panes"][label] = rec
            continue

        parts = out_meta.strip().split("|")
        if len(parts) == 3:
            rec["window_name"] = parts[0]
            try:
                rec["history_size"] = int(parts[1])
                rec["history_limit"] = int(parts[2])
            except ValueError:
                pass

        rc_cap, out_cap, err_cap = cmd_runner(["tmux", "capture-pane", "-t", target, "-p", "-S", "-"])
        if rc_cap != 0:
            rec["status"] = "PARTIAL"
            rec["notes"].append(f"capture_failed:{err_cap.strip()}")
            out["panes"][label] = rec
            continue

        cap_lines = out_cap.splitlines()
        rec["captured_lines"] = len(cap_lines)
        pane_file = os.path.join(tmux_dir, f"{label}.txt")
        with open(pane_file, "w", encoding="utf-8") as f:
            f.write(out_cap)
        rec["file"] = os.path.join("tmux", f"{label}.txt")

        if rec["history_size"] is not None and rec["history_limit"] is not None and rec["history_size"] >= rec["history_limit"]:
            rec["status"] = "PARTIAL"
            rec["notes"].append(
                f"history_limit_wrapped(size={rec['history_size']},limit={rec['history_limit']}): oldest lines rolled off tmux ring buffer"
            )
        else:
            rec["status"] = "OK"
        out["panes"][label] = rec

    return out


def _extract_keyword_blocks(lines: List[str], context: int = 2) -> List[Tuple[int, int, List[str]]]:
    """Extract merged contextual line blocks matching SAFETY_KEYWORDS."""
    hit_ranges: List[Tuple[int, int]] = []
    for idx, line in enumerate(lines):
        upper = line.upper()
        if any(kw in upper for kw in SAFETY_KEYWORDS):
            hit_ranges.append((max(0, idx - context), min(len(lines) - 1, idx + context)))
    if not hit_ranges:
        return []
    merged: List[Tuple[int, int]] = [hit_ranges[0]]
    for s, e in hit_ranges[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return [(s + 1, e + 1, lines[s : e + 1]) for s, e in merged]


def build_safety_events_report(
    safety_path: str,
    tmux_dir: str,
    telemetry_res: Dict[str, Any],
    tmux_res: Dict[str, Any],
    runtime_states: Dict[str, Any],
    broker_snapshot: Dict[str, Any],
) -> Dict[str, Any]:
    """Assemble contextual safety and error audit across telemetry, tmux panes, and broker state."""
    sections: List[str] = []
    summary_counts: Dict[str, int] = {}

    sections.append("=== 1. BROKER SNAPSHOT & CROSS-PROCESS 429 LOCK ===")
    sections.append(f"broker_status: {broker_snapshot.get('broker_status')} (reason={broker_snapshot.get('reason')})")
    sections.append(f"analyze_mode: {broker_snapshot.get('analyze_mode')}")
    sections.append(f"skipped_endpoints: {broker_snapshot.get('skipped_endpoints')}")
    sections.append(f"errors: {broker_snapshot.get('errors')}")
    rl = (runtime_states.get("files") or {}).get("rest_rate_limit_lock.json") or {}
    sections.append(f"rest_rate_limit_lock.json: status={rl.get('status')} data={json.dumps(rl.get('data'))}")
    sections.append("")

    sections.append("=== 2. SESSION STRUCTURED TELEMETRY SAFETY / RECOVERY / REJECT EVENTS ===")
    for name, tinfo in telemetry_res.get("primary", {}).items():
        matched = []
        for rec in tinfo.get("session_records", []):
            ev = str(rec.get("event") or "")
            if (
                ev in SAFETY_TELEMETRY_EVENTS
                or ev in QUALIFIED_OR_REJECTED_EVENTS
                or rec.get("reject_reason")
            ):
                matched.append(rec)
        summary_counts[f"telemetry:{name}"] = len(matched)
        sections.append(f"--- {name} ({len(matched)} safety/recovery/reject records) ---")
        for rec in matched:
            clean = {k: v for k, v in rec.items() if k != "_ts_ist"}
            sections.append(json.dumps(clean, ensure_ascii=False))
    sections.append("")

    sections.append("=== 3. TMUX CONTEXTUAL LOG AUDIT (+/- 2 LINES CONTEXT) ===")
    for label, pinfo in tmux_res.get("panes", {}).items():
        fname = pinfo.get("file")
        if not fname:
            sections.append(f"--- tmux:{label} ({pinfo.get('status')}) ---")
            summary_counts[f"tmux:{label}_blocks"] = 0
            continue
        abs_p = os.path.join(os.path.dirname(tmux_dir), fname)
        with open(abs_p, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        blocks = _extract_keyword_blocks(lines, context=2)
        summary_counts[f"tmux:{label}_blocks"] = len(blocks)
        sections.append(f"--- tmux:{label} (status={pinfo.get('status')}, matched_blocks={len(blocks)}) ---")
        for s_line, e_line, blk in blocks:
            sections.append(f"[lines {s_line}-{e_line}]")
            sections.extend(blk)
            sections.append("---")

    text = "\n".join(sections) + "\n"
    with open(safety_path, "w", encoding="utf-8") as f:
        f.write(text)
    return {"text": text, "summary_counts": summary_counts}


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def write_sha256sums(archive_dir: str) -> Tuple[str, int]:
    """Compute SHA256 checksums for all evidence files inside archive_dir."""
    rel_files: List[str] = []
    for root, _, files in os.walk(archive_dir):
        for fn in files:
            if fn == "SHA256SUMS":
                continue
            abs_p = os.path.join(root, fn)
            rel_files.append(os.path.relpath(abs_p, archive_dir).replace("\\", "/"))
    rel_files.sort()

    sha_path = os.path.join(archive_dir, "SHA256SUMS")
    with open(sha_path, "w", encoding="utf-8") as f:
        for rel in rel_files:
            digest = _file_sha256(os.path.join(archive_dir, rel))
            f.write(f"{digest}  {rel}\n")
    return sha_path, len(rel_files)


def render_eod_raw(
    archive_dir: str,
    session_date: str,
    manifest: Dict[str, Any],
    system_status: Dict[str, Any],
    broker_snapshot: Dict[str, Any],
    runtime_states: Dict[str, Any],
    csv_res: Dict[str, Any],
    telemetry_res: Dict[str, Any],
    safety_res: Dict[str, Any],
    tmux_res: Dict[str, Any],
) -> str:
    """Render consolidated human/AI-readable EOD package strictly preserving verified vs NOT_CAPTURED boundaries."""
    lines: List[str] = []
    lines.append("=" * 88)
    lines.append(f"SWINGPILOT EOD RAW PACKAGE | SESSION_DATE={session_date} IST")
    lines.append(f"COLLECTED_AT_IST={manifest['collected_at_ist']} | OVERALL_COMPLETENESS={manifest['completeness']}")
    lines.append(f"ARCHIVE_DIR={archive_dir}")
    lines.append("=" * 88)

    lines.append("\n[1. COLLECTION COMPLETENESS & WARNINGS]")
    lines.append(f"Warnings ({len(manifest['warnings'])}): {manifest['warnings']}")
    lines.append(f"Source Statuses: {json.dumps(manifest['source_statuses'], indent=2)}")

    lines.append("\n[2. SYSTEM, GIT & BASELINE STATUS]")
    lines.append(f"Branch: {system_status['git_branch']} | HEAD: {system_status['git_head']}")
    lines.append(f"Baseline SHA256 Check: {system_status['baseline_check_status']}")
    lines.append(f"status.sh: {system_status['status_sh_output']}")
    lines.append("Running Processes:")
    lines.extend([f"  {p}" for p in system_status["running_processes"]] or ["  (none matching running)"])

    lines.append("\n[3. VERIFIED BROKER SNAPSHOT (READ-ONLY ONE-SHOT)]")
    lines.append(json.dumps(
        {k: v for k, v in broker_snapshot.items() if k != "engine_reported_exposure"},
        indent=2,
        ensure_ascii=False,
    ))

    lines.append("\n[4. ENGINE SELF-REPORTED RUNTIME STATES (DISTINCT FROM BROKER STATE)]")
    lines.append(json.dumps(runtime_states.get("engine_reported_exposure", {}), indent=2, ensure_ascii=False))

    lines.append("\n[5. SESSION CSV TRADE RECORDS (IST-FILTERED)]")
    for fname, cinfo in csv_res.get("files", {}).items():
        lines.append(
            f"--- {fname} | engine={cinfo['engine']} | role={cinfo['role']} | status={cinfo['status']} "
            f"| total_rows={cinfo['total_rows']} | session_rows={cinfo['session_rows_count']} "
            f"| invalid_ts={len(cinfo['invalid_timestamps'])} ---"
        )
        for row in cinfo.get("session_rows", []):
            lines.append("  " + json.dumps(row, ensure_ascii=False))
        if cinfo.get("invalid_timestamps"):
            lines.append("  INVALID_TIMESTAMPS: " + json.dumps(cinfo["invalid_timestamps"]))
    if csv_res.get("discovered_extra_csvs"):
        lines.append(f"Discovered Extra Root CSVs (unmapped): {csv_res['discovered_extra_csvs']}")

    lines.append("\n[6. PRIMARY ENGINE TELEMETRY (COMPLETE SESSION STREAM & EVENT CLASSIFICATION)]")
    for fname, tinfo in telemetry_res.get("primary", {}).items():
        lines.append(
            f"--- {fname} | engine={tinfo['engine']} | status={tinfo['status']} "
            f"| total_lines={tinfo['total_lines']} | session_records={tinfo['session_records_count']} "
            f"| invalid_json={len(tinfo['invalid_json_lines'])} | invalid_ts={len(tinfo['invalid_timestamps'])} ---"
        )
        lines.append("  Classification (DETECTED != EXECUTED): " + json.dumps(tinfo["classification"], ensure_ascii=False))
        for rec in tinfo.get("session_records", []):
            clean = {k: v for k, v in rec.items() if k != "_ts_ist"}
            lines.append("  " + json.dumps(clean, ensure_ascii=False))

    lines.append("\n[7. AUXILIARY TELEMETRY (NON-PRIMARY — DO NOT MIX WITH PRIMARY LIQ_VWAP)]")
    for fname, tinfo in telemetry_res.get("auxiliary", {}).items():
        lines.append(
            f"--- {fname} | engine={tinfo['engine']} | status={tinfo['status']} "
            f"| session_records={tinfo['session_records_count']} | note={tinfo.get('isolation_note')} ---"
        )
        for rec in tinfo.get("session_records", []):
            clean = {k: v for k, v in rec.items() if k != "_ts_ist"}
            lines.append("  " + json.dumps(clean, ensure_ascii=False))

    lines.append("\n[8. CONTEXTUAL SAFETY & ERROR AUDIT]")
    lines.append(safety_res["text"].rstrip())

    lines.append("\n[9. TMUX PANE CAPTURE INVENTORY]")
    for label, pinfo in tmux_res.get("panes", {}).items():
        lines.append(
            f"--- {label} ({pinfo['target']}) | status={pinfo['status']} | lines={pinfo['captured_lines']} "
            f"| history_size={pinfo['history_size']} | history_limit={pinfo['history_limit']} | notes={pinfo['notes']} ---"
        )

    return "\n".join(lines) + "\n"


def run_collection(
    repo_root: str,
    session_date: Optional[str] = None,
    archive_root: Optional[str] = None,
    today_raw_path: Optional[str] = None,
    rate_limit_lock_path: Optional[str] = None,
    skip_broker_rest: bool = False,
    tmux_targets: Sequence[Tuple[str, str]] = DEFAULT_TMUX_TARGETS,
    cmd_runner: Callable[..., Tuple[int, str, str]] = _default_cmd_runner,
    client_factory: Optional[Callable[[str], Any]] = None,
    ref_ist_override: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Execute complete read-only EOD collection and produce immutable archive + raw package."""
    ref_ist = ref_ist_override or now_ist()
    if ref_ist.tzinfo is None:
        ref_ist = ref_ist.replace(tzinfo=IST)
    else:
        ref_ist = ref_ist.astimezone(IST)

    eff_date = session_date or ref_ist.date().isoformat()
    eff_archive_root = archive_root or os.path.join(repo_root, "logs", "eod_archive")
    eff_rl_path = rate_limit_lock_path or os.path.join(repo_root, "logs", "rest_rate_limit_lock.json")

    archive_dir, collision = allocate_archive_dir(eff_archive_root, eff_date, ref_ist)

    system_status = collect_system_status(repo_root, ref_ist, cmd_runner=cmd_runner)
    with open(os.path.join(archive_dir, "system_status.txt"), "w", encoding="utf-8") as f:
        f.write(json.dumps(system_status, indent=2, ensure_ascii=False) + "\n")

    runtime_states = collect_runtime_states(repo_root, os.path.join(archive_dir, "runtime_states"), ref_ist)
    broker_snapshot = collect_broker_snapshot(
        repo_root=repo_root,
        rate_limit_lock_path=eff_rl_path,
        ref_ist=ref_ist,
        runtime_states=runtime_states,
        skip_rest=skip_broker_rest,
        client_factory=client_factory,
    )
    with open(os.path.join(archive_dir, "broker_snapshot.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(broker_snapshot, indent=2, ensure_ascii=False) + "\n")

    csv_res = collect_csv_trades(repo_root, os.path.join(archive_dir, "trades"), eff_date)
    telemetry_res = collect_telemetry(repo_root, os.path.join(archive_dir, "telemetry"), eff_date)
    tmux_res = collect_tmux_captures(os.path.join(archive_dir, "tmux"), targets=tmux_targets, cmd_runner=cmd_runner)

    safety_res = build_safety_events_report(
        safety_path=os.path.join(archive_dir, "safety_events.txt"),
        tmux_dir=os.path.join(archive_dir, "tmux"),
        telemetry_res=telemetry_res,
        tmux_res=tmux_res,
        runtime_states=runtime_states,
        broker_snapshot=broker_snapshot,
    )

    warnings: List[str] = []
    source_statuses: Dict[str, str] = {}
    if collision:
        warnings.append(f"archive_date_collision_preserved_prior_and_created:{os.path.basename(archive_dir)}")

    if broker_snapshot["broker_status"] == "NOT_VERIFIED":
        warnings.append(f"broker_snapshot_not_verified:{broker_snapshot.get('reason')}")
    source_statuses["broker_snapshot"] = broker_snapshot["broker_status"]

    for fn, cinfo in csv_res["files"].items():
        source_statuses[f"csv:{fn}"] = cinfo["status"]
        if cinfo["status"] != "OK":
            warnings.append(f"csv:{fn}:{cinfo['status']}")

    for fn, tinfo in telemetry_res["primary"].items():
        source_statuses[f"telemetry:{fn}"] = tinfo["status"]
        if tinfo["status"] != "OK":
            warnings.append(f"telemetry:{fn}:{tinfo['status']}")

    for fn, tinfo in telemetry_res["auxiliary"].items():
        source_statuses[f"aux_telemetry:{fn}"] = tinfo["status"]

    for label, pinfo in tmux_res["panes"].items():
        source_statuses[f"tmux:{label}"] = pinfo["status"]
        if pinfo["status"] != "OK":
            warnings.append(f"tmux:{label}:{pinfo['status']}")

    if not system_status["status_sh_ok"]:
        warnings.append("status_sh_non_zero_or_missing")

    primary_ok = all(v == "OK" for k, v in source_statuses.items() if k.startswith(("telemetry:", "tmux:")))
    csv_primary_ok = all(
        csv_res["files"][s["filename"]]["status"] == "OK" for s in CSV_SPECS if s["role"] == "primary"
    )
    broker_ok = broker_snapshot["broker_status"].startswith("VERIFIED_")
    completeness = "COMPLETE" if (primary_ok and csv_primary_ok and broker_ok) else "PARTIAL"

    manifest: Dict[str, Any] = {
        "collected_at_ist": ref_ist.isoformat(),
        "session_date": eff_date,
        "archive_dir": archive_dir,
        "archive_collision": collision,
        "completeness": completeness,
        "source_statuses": source_statuses,
        "warnings": warnings,
        "safety_summary_counts": safety_res["summary_counts"],
    }

    raw_text = render_eod_raw(
        archive_dir=archive_dir,
        session_date=eff_date,
        manifest=manifest,
        system_status=system_status,
        broker_snapshot=broker_snapshot,
        runtime_states=runtime_states,
        csv_res=csv_res,
        telemetry_res=telemetry_res,
        safety_res=safety_res,
        tmux_res=tmux_res,
    )
    eod_raw_path = os.path.join(archive_dir, "eod_raw.txt")
    with open(eod_raw_path, "w", encoding="utf-8") as f:
        f.write(raw_text)

    if today_raw_path:
        parent = os.path.dirname(today_raw_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_ptr = f"{today_raw_path}.{os.getpid()}.tmp"
        with open(tmp_ptr, "w", encoding="utf-8") as f:
            f.write(raw_text)
        os.replace(tmp_ptr, today_raw_path)

    with open(os.path.join(archive_dir, "manifest.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")

    sha_path, sha_count = write_sha256sums(archive_dir)
    manifest["sha256sums_file"] = sha_path
    manifest["hashed_file_count"] = sha_count
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect immutable SwingPilot EOD evidence package.")
    parser.add_argument("--repo-root", default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    parser.add_argument("--date", default=None, help="Session date YYYY-MM-DD in Asia/Kolkata (defaults to today IST).")
    parser.add_argument("--archive-root", default=None, help="Override archive root (default: <repo>/logs/eod_archive).")
    parser.add_argument("--today-raw", default=None, help="Convenience pointer path (default: <repo>/logs/today_eod_raw.txt).")
    parser.add_argument("--no-broker-rest", action="store_true", help="Skip OpenAlgo REST calls and mark broker NOT_VERIFIED.")
    args = parser.parse_args()

    repo_root = os.path.abspath(args.repo_root)
    today_raw = args.today_raw or os.path.join(repo_root, "logs", "today_eod_raw.txt")
    manifest = run_collection(
        repo_root=repo_root,
        session_date=args.date,
        archive_root=args.archive_root,
        today_raw_path=today_raw,
        skip_broker_rest=args.no_broker_rest,
    )
    print(f"[EOD COLLECT] Date={manifest['session_date']} | Completeness={manifest['completeness']} | Archive={manifest['archive_dir']}")
    print(f"[EOD COLLECT] Files hashed={manifest['hashed_file_count']} | Warnings={len(manifest['warnings'])}")
    if manifest["warnings"]:
        for w in manifest["warnings"]:
            print(f"  [WARN] {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
