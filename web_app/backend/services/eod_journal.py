"""EOD Archive & Trade Post-Mortem parser (read-only, zero external deps)."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ARCHIVE_ROOT = REPO_ROOT / "logs" / "eod_archive"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RATE_LIMIT_RE = re.compile(r"429|Too Many Requests|rate limited", re.IGNORECASE)


def list_archive_dates(archive_root: Path | None = None) -> list[str]:
    root = archive_root or DEFAULT_ARCHIVE_ROOT
    if not root.exists():
        return []
    dates = [
        p.name for p in root.iterdir()
        if p.is_dir() and _DATE_RE.match(p.name)
    ]
    return sorted(dates, reverse=True)


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _parse_trades_csv(day_dir: Path, date_str: str) -> list[dict[str, Any]]:
    csv_path = day_dir / "trades" / f"v3_paper_trades_log_{date_str}.csv"
    if not csv_path.exists():
        return []

    trades: list[dict[str, Any]] = []
    with csv_path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            row = {str(k).strip().lower(): v for k, v in raw.items() if k is not None}
            entry = _safe_float(row.get("entry_price") or row.get("entry"))
            exit_px = _safe_float(row.get("exit_price") or row.get("exit"))
            highest = _safe_float(row.get("highest_price") or row.get("highest") or max(entry, exit_px))
            qty = _safe_int(row.get("qty"))
            gross = _safe_float(row.get("gross_pnl") or row.get("pnl_gross"))
            net = _safe_float(row.get("net_pnl") or row.get("pnl_net"))
            charges = round(gross - net, 2) if gross != 0 or net != 0 else 0.0
            mfe_pts = round(max(0.0, highest - entry), 2) if entry > 0 else 0.0
            mfe_rs = round(mfe_pts * qty, 2) if qty > 0 else 0.0
            trades.append({
                "timestamp": row.get("timestamp") or row.get("time") or "",
                "symbol": row.get("symbol") or "",
                "qty": qty,
                "entry": entry,
                "exit": exit_px,
                "highest": highest,
                "stage": row.get("highest_stage") or row.get("stage") or "",
                "reason": row.get("exit_reason") or row.get("reason") or "",
                "gross_pnl": gross,
                "charges": charges,
                "net_pnl": net,
                "mfe_pts": mfe_pts,
                "mfe_rs": mfe_rs,
                "mfe_r": None,  # enriched from telemetry initial R if available
            })
    return trades


def _parse_telemetry(day_dir: Path, date_str: str) -> tuple[dict[str, int], dict[str, dict[str, float]]]:
    jl_path = day_dir / "telemetry" / f"v3_telemetry_{date_str}.jsonl"
    reject_counts: dict[str, int] = {}
    entry_risk_by_sym: dict[str, dict[str, float]] = {}

    if not jl_path.exists():
        return reject_counts, entry_risk_by_sym

    with jl_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            event_name = ev.get("event")
            if event_name == "CANDIDATE_REJECTED":
                reason = str(ev.get("reject_reason") or ev.get("reason") or "UNKNOWN")
                reject_counts[reason] = reject_counts.get(reason, 0) + 1
            elif event_name == "ENTRY_FILLED":
                sym = str(ev.get("symbol") or "")
                entry = _safe_float(ev.get("entry"))
                sl = _safe_float(ev.get("sl"))
                if sym and entry > 0 and sl > 0 and entry > sl:
                    entry_risk_by_sym[sym] = {"entry": entry, "sl": sl, "r_pts": round(entry - sl, 2)}

    return reject_counts, entry_risk_by_sym


def _count_rate_limits(day_dir: Path) -> dict[str, Any]:
    oa_log = day_dir / "tmux" / "openalgo.txt"
    total = 0
    by_endpoint: dict[str, int] = {}
    if not oa_log.exists():
        return {"total": 0, "by_endpoint": {}}

    with oa_log.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not _RATE_LIMIT_RE.search(line):
                continue
            total += 1
            if "/data/depth" in line:
                ep = "/data/depth"
            elif "/data/history" in line:
                ep = "/data/history"
            elif "/data/quotes" in line:
                ep = "/data/quotes"
            else:
                ep = "other"
            by_endpoint[ep] = by_endpoint.get(ep, 0) + 1

    return {"total": total, "by_endpoint": by_endpoint}


def load_eod_report(date_str: str, archive_root: Path | None = None) -> dict[str, Any]:
    if not _DATE_RE.match(date_str):
        raise ValueError(f"Invalid archive date format: {date_str}")

    root = archive_root or DEFAULT_ARCHIVE_ROOT
    day_dir = root / date_str
    if not day_dir.exists() or not day_dir.is_dir():
        raise FileNotFoundError(f"Archive not found for date: {date_str}")

    trades = _parse_trades_csv(day_dir, date_str)
    reject_counts, entry_risk_by_sym = _parse_telemetry(day_dir, date_str)
    rate_limits = _count_rate_limits(day_dir)

    for t in trades:
        risk_info = entry_risk_by_sym.get(t["symbol"])
        if risk_info and risk_info["r_pts"] > 0:
            t["initial_sl"] = risk_info["sl"]
            t["initial_r_pts"] = risk_info["r_pts"]
            t["mfe_r"] = round(t["mfe_pts"] / risk_info["r_pts"], 2)

    gross_total = round(sum(t["gross_pnl"] for t in trades), 2)
    charges_total = round(sum(t["charges"] for t in trades), 2)
    net_total = round(sum(t["net_pnl"] for t in trades), 2)
    mfe_vals = [t["mfe_r"] for t in trades if t["mfe_r"] is not None]
    avg_mfe_r = round(sum(mfe_vals) / len(mfe_vals), 2) if mfe_vals else None

    broker_snap = {}
    snap_path = day_dir / "broker_snapshot.json"
    if snap_path.exists():
        try:
            broker_snap = json.loads(snap_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            broker_snap = {}

    return {
        "date": date_str,
        "summary": {
            "total_trades": len(trades),
            "gross_pnl": gross_total,
            "charges": charges_total,
            "net_pnl": net_total,
            "avg_mfe_r": avg_mfe_r,
            "rate_limit_hits": rate_limits["total"],
        },
        "trades": trades,
        "reject_reasons": reject_counts,
        "rate_limits": rate_limits,
        "broker_snapshot": broker_snap,
    }
