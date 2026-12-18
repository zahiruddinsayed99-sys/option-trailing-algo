"""Offline unit tests for SwingPilot V3.1 EOD Archive & Trade Post-Mortem."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from web_app.backend.services.eod_journal import list_archive_dates, load_eod_report


def _build_mock_archive(root: Path, date_str: str = "2026-12-18") -> None:
    day = root / date_str
    (day / "trades").mkdir(parents=True)
    (day / "telemetry").mkdir(parents=True)
    (day / "tmux").mkdir(parents=True)

    (day / "trades" / f"v3_paper_trades_log_{date_str}.csv").write_text(
        "Timestamp,Symbol,Qty,Entry_Price,Exit_Price,Highest_Price,Highest_Stage,Exit_Reason,Gross_PnL,Net_PnL,Cumulative_Daily_PnL\n"
        f"{date_str} 09:54:55,SENSEX24DEC2682300PE,20,237.95,201.35,270.2,INITIAL_SL,STOP_LOSS (INITIAL_SL),-732.0,-787.0,-787.0\n",
        encoding="utf-8",
    )

    events = [
        {"event": "CANDIDATE_REJECTED", "reject_reason": "BEARISH_OR_DOJI_CANDLE"},
        {"event": "ENTRY_FILLED", "symbol": "SENSEX24DEC2682300PE", "entry": 237.95, "sl": 202.25},
        {"event": "POSITION_CLOSED", "symbol": "SENSEX24DEC2682300PE", "mfe_r": 0.9, "mae_r": 1.03},
    ]
    (day / "telemetry" / f"v3_telemetry_{date_str}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )

    (day / "tmux" / "openalgo.txt").write_text(
        "WARNING: Fyers API rate limited (429) on /data/depth?symbol=X\n"
        "WARNING: Fyers API rate limited (429) on /data/history?symbol=Y\n"
        "INFO: normal log line\n",
        encoding="utf-8",
    )


def test_list_and_load_eod_report(tmp_path: Path) -> None:
    _build_mock_archive(tmp_path, "2026-12-18")
    _build_mock_archive(tmp_path, "2026-12-17")

    assert list_archive_dates(tmp_path) == ["2026-12-18", "2026-12-17"]

    report = load_eod_report("2026-12-18", archive_root=tmp_path)
    assert report["summary"]["total_trades"] == 1
    assert report["summary"]["gross_pnl"] == -732.0
    assert report["summary"]["charges"] == 55.0
    assert report["summary"]["net_pnl"] == -787.0
    assert report["summary"]["avg_mfe_r"] == 0.9
    assert report["summary"]["rate_limit_hits"] == 2
    assert report["rate_limits"]["by_endpoint"]["/data/depth"] == 1
    assert report["rate_limits"]["by_endpoint"]["/data/history"] == 1
    assert report["reject_reasons"]["BEARISH_OR_DOJI_CANDLE"] == 1

    trade = report["trades"][0]
    assert trade["mfe_pts"] == 32.25
    assert trade["mfe_rs"] == 645.0
    assert trade["mfe_r"] == 0.9
    assert trade["initial_r_pts"] == 35.7


def test_invalid_date_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        load_eod_report("../2026-12-18", archive_root=tmp_path)
