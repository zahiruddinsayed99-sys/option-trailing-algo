"""Minimal manual CSV/JSON template generator and fixture importer for P1 Shadow Observer.

Offline-only utility (zero broker/OpenAlgo/live API calls). Converts trader-entered
raw EOD/Morning CSVs and optional intraday bar CSVs into StaticFixtureProvider JSONs
under `eod/<INSTRUMENT>_<YYYY-MM-DD>.json` and `morning/<INSTRUMENT>_<YYYY-MM-DD>.json`.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import math
import os
from typing import Any, Dict, List, Optional, Sequence

from shadow_observer.config import IST

_NULL_TOKENS = {"", "na", "n/a", "none", "null", "nan", "-"}

MANUAL_EOD_COLUMNS: List[str] = [
    "instrument",
    "trading_date",
    "source_timestamp_ist",
    "index_open",
    "index_high",
    "index_low",
    "index_close",
    "prior_daily_closes",
    "india_vix",
    "india_vix_prev_close",
    "atm_iv_pct",
    "expiry_date",
]

MANUAL_MORNING_COLUMNS: List[str] = [
    "instrument",
    "trading_date",
    "source_timestamp_ist",
    "open_price",
    "morning_high",
    "morning_low",
    "morning_price",
    "india_vix",
    "atm_iv_pct",
    "atm_ce_premium",
    "atm_pe_premium",
    "futures_or_option_volume",
    "expiry_date",
]

MANUAL_BARS_COLUMNS: List[str] = [
    "timestamp_ist",
    "open",
    "high",
    "low",
    "close",
    "volume",
]


def _clean_opt_str(raw: object) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    if s.lower() in _NULL_TOKENS:
        return None
    return s


def _parse_opt_float(raw: object, field_name: str) -> Optional[float]:
    text = _clean_opt_str(raw)
    if text is None:
        return None
    val = float(text)
    if not math.isfinite(val):
        raise ValueError(f"Invalid non-finite float for {field_name}: {raw!r}")
    return val


def _parse_req_float(raw: object, field_name: str) -> float:
    val = _parse_opt_float(raw, field_name)
    if val is None:
        raise ValueError(f"Missing required numeric field {field_name}")
    return val


def _parse_prior_closes(raw: object) -> List[float]:
    text = _clean_opt_str(raw)
    if text is None:
        return []
    parts = [p.strip() for p in text.replace(";", "|").replace(",", "|").split("|") if p.strip()]
    out: List[float] = []
    for item in parts:
        val = float(item)
        if not math.isfinite(val):
            raise ValueError(f"Invalid prior_daily_closes value: {item!r}")
        out.append(val)
    return out


def normalize_ist_timestamp_text(raw: object, default_date: Optional[str] = None) -> Optional[str]:
    """Normalizes common ISO/date-time strings into +05:30 ISO-8601 strings."""
    text = _clean_opt_str(raw)
    if text is None:
        return None
    if len(text) in (5, 8) and ":" in text and "T" not in text and " " not in text and "-" not in text:
        if not default_date:
            raise ValueError(f"Time-only timestamp {text!r} requires a trading date")
        hhmmss = f"{text}:00" if len(text) == 5 else text
        text = f"{default_date}T{hhmmss}+05:30"
    iso_cand = text[:-1] + "+00:00" if text.endswith("Z") else text
    iso_cand = iso_cand.replace(" ", "T", 1) if (" " in iso_cand and "T" not in iso_cand) else iso_cand
    dt = datetime.datetime.fromisoformat(iso_cand)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    else:
        dt = dt.astimezone(IST)
    return dt.isoformat()


def parse_bars_csv(csv_path: str, default_date: Optional[str] = None) -> List[Dict[str, Any]]:
    """Reads 1m/3m/5m intraday OHLCV bars from a CSV file without fabricating missing values."""
    if not os.path.isfile(csv_path):
        raise FileNotFoundError(f"Bars CSV not found: {csv_path}")

    bars: List[Dict[str, Any]] = []
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"Empty bars CSV: {csv_path}")
        cols = {c.strip().lower(): c for c in reader.fieldnames if c}
        for row_num, raw_row in enumerate(reader, start=2):
            row = {k.strip().lower(): v for k, v in raw_row.items() if k}
            ts_raw = row.get("timestamp_ist") or row.get("timestamp") or row.get("datetime")
            if not _clean_opt_str(ts_raw) and _clean_opt_str(row.get("date")) and _clean_opt_str(row.get("time")):
                ts_raw = f"{row['date'].strip()}T{row['time'].strip()}"
            ts_norm = normalize_ist_timestamp_text(ts_raw, default_date=default_date)
            if ts_norm is None:
                raise ValueError(f"Row {row_num} in {csv_path}: missing timestamp")

            bar: Dict[str, Any] = {
                "timestamp_ist": ts_norm,
                "open": _parse_req_float(row.get("open"), f"row {row_num} open"),
                "high": _parse_req_float(row.get("high"), f"row {row_num} high"),
                "low": _parse_req_float(row.get("low"), f"row {row_num} low"),
                "close": _parse_req_float(row.get("close"), f"row {row_num} close"),
            }
            if "volume" in cols:
                vol = _parse_opt_float(row.get("volume"), f"row {row_num} volume")
                if vol is not None:
                    bar["volume"] = vol
            bars.append(bar)
    return bars


def _read_single_csv_row(csv_path: str) -> Dict[str, str]:
    if not os.path.isfile(csv_path):
        raise FileNotFoundError(f"CSV file not found: {csv_path}")
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = [
            {k.strip().lower(): (v.strip() if isinstance(v, str) else "") for k, v in r.items() if k}
            for r in reader
            if any(_clean_opt_str(val) is not None for val in r.values())
        ]
    if not rows:
        raise ValueError(f"No data rows found in {csv_path}")
    if len(rows) > 1:
        raise ValueError(f"Expected 1 row in {csv_path}, found {len(rows)}")
    return rows[0]


def build_eod_fixture_payload(
    row: Dict[str, Any],
    *,
    bars: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Builds a StaticFixtureProvider-compatible manual EOD JSON payload."""
    inst = str(_clean_opt_str(row.get("instrument")) or "").upper()
    if not inst:
        raise ValueError("EOD input missing required field: instrument")
    t_date = _clean_opt_str(row.get("trading_date"))
    if not t_date:
        raise ValueError("EOD input missing required field: trading_date")

    payload: Dict[str, Any] = {
        "instrument": inst,
        "trading_date": t_date,
        "source_timestamp_ist": normalize_ist_timestamp_text(
            row.get("source_timestamp_ist"), default_date=t_date
        ),
        "index_open": _parse_req_float(row.get("index_open"), "index_open"),
        "index_high": _parse_req_float(row.get("index_high"), "index_high"),
        "index_low": _parse_req_float(row.get("index_low"), "index_low"),
        "index_close": _parse_req_float(row.get("index_close"), "index_close"),
        "prior_daily_closes": _parse_prior_closes(row.get("prior_daily_closes")),
        "india_vix": _parse_opt_float(row.get("india_vix"), "india_vix"),
        "india_vix_prev_close": _parse_opt_float(row.get("india_vix_prev_close"), "india_vix_prev_close"),
        "atm_iv_pct": _parse_opt_float(row.get("atm_iv_pct"), "atm_iv_pct"),
        "expiry_date": _clean_opt_str(row.get("expiry_date")),
        "bars": list(bars or []),
        "raw_metadata": {
            "data_source": "manual-data-based",
            "entry_mode": "manual_csv_import",
        },
    }
    return payload


def build_morning_fixture_payload(
    row: Dict[str, Any],
    *,
    bars: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Builds a StaticFixtureProvider-compatible manual Morning JSON payload."""
    inst = str(_clean_opt_str(row.get("instrument")) or "").upper()
    if not inst:
        raise ValueError("Morning input missing required field: instrument")
    t_date = _clean_opt_str(row.get("trading_date"))
    if not t_date:
        raise ValueError("Morning input missing required field: trading_date")

    payload: Dict[str, Any] = {
        "instrument": inst,
        "trading_date": t_date,
        "source_timestamp_ist": normalize_ist_timestamp_text(
            row.get("source_timestamp_ist"), default_date=t_date
        ),
        "open_price": _parse_req_float(row.get("open_price"), "open_price"),
        "morning_high": _parse_req_float(row.get("morning_high"), "morning_high"),
        "morning_low": _parse_req_float(row.get("morning_low"), "morning_low"),
        "morning_price": _parse_req_float(row.get("morning_price"), "morning_price"),
        "india_vix": _parse_opt_float(row.get("india_vix"), "india_vix"),
        "atm_iv_pct": _parse_opt_float(row.get("atm_iv_pct"), "atm_iv_pct"),
        "atm_ce_premium": _parse_opt_float(row.get("atm_ce_premium"), "atm_ce_premium"),
        "atm_pe_premium": _parse_opt_float(row.get("atm_pe_premium"), "atm_pe_premium"),
        "futures_or_option_volume": _parse_opt_float(
            row.get("futures_or_option_volume"), "futures_or_option_volume"
        ),
        "expiry_date": _clean_opt_str(row.get("expiry_date")),
        "bars": list(bars or []),
        "raw_metadata": {
            "data_source": "manual-data-based",
            "entry_mode": "manual_csv_import",
        },
    }
    return payload


def import_manual_csv_to_fixtures(
    *,
    fixture_dir: str,
    eod_csv: Optional[str] = None,
    morning_csv: Optional[str] = None,
    eod_bars_csv: Optional[str] = None,
    morning_bars_csv: Optional[str] = None,
) -> Dict[str, str]:
    """Converts manual EOD/Morning CSVs + optional bar CSVs into StaticFixtureProvider JSON files."""
    if not eod_csv and not morning_csv:
        raise ValueError("At least one of eod_csv or morning_csv is required")

    written: Dict[str, str] = {}
    root = os.path.abspath(fixture_dir)

    if eod_csv:
        eod_row = _read_single_csv_row(eod_csv)
        eod_date = _clean_opt_str(eod_row.get("trading_date"))
        eod_bars = parse_bars_csv(eod_bars_csv, default_date=eod_date) if eod_bars_csv else []
        payload = build_eod_fixture_payload(eod_row, bars=eod_bars)
        out_dir = os.path.join(root, "eod")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"{payload['instrument']}_{payload['trading_date']}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        written["eod"] = out_path

    if morning_csv:
        m_row = _read_single_csv_row(morning_csv)
        m_date = _clean_opt_str(m_row.get("trading_date"))
        m_bars = parse_bars_csv(morning_bars_csv, default_date=m_date) if morning_bars_csv else []
        payload = build_morning_fixture_payload(m_row, bars=m_bars)
        out_dir = os.path.join(root, "morning")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"{payload['instrument']}_{payload['trading_date']}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        written["morning"] = out_path

    return written


def write_manual_templates(
    out_dir: str,
    *,
    instrument: str = "NIFTY",
    eod_date: str = "YYYY-MM-DD",
    morning_date: str = "YYYY-MM-DD",
) -> Dict[str, str]:
    """Writes minimal blank CSV and JSON starter templates for trader manual collection."""
    root = os.path.abspath(out_dir)
    os.makedirs(root, exist_ok=True)
    inst = instrument.strip().upper()
    paths: Dict[str, str] = {}

    eod_csv_path = os.path.join(root, "manual_eod_template.csv")
    with open(eod_csv_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(MANUAL_EOD_COLUMNS)
        writer.writerow([inst, eod_date, f"{eod_date}T15:30:00+05:30", "", "", "", "", "", "", "", "", ""])
    paths["eod_csv"] = eod_csv_path

    m_csv_path = os.path.join(root, "manual_morning_template.csv")
    with open(m_csv_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(MANUAL_MORNING_COLUMNS)
        writer.writerow([inst, morning_date, f"{morning_date}T09:28:00+05:30", "", "", "", "", "", "", "", "", "", ""])
    paths["morning_csv"] = m_csv_path

    bars_csv_path = os.path.join(root, "manual_bars_template.csv")
    with open(bars_csv_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(MANUAL_BARS_COLUMNS)
        writer.writerow([f"{morning_date}T09:15:00+05:30", "", "", "", "", ""])
    paths["bars_csv"] = bars_csv_path

    eod_json_template = {
        "instrument": inst,
        "trading_date": eod_date,
        "source_timestamp_ist": f"{eod_date}T15:30:00+05:30",
        "index_open": None,
        "index_high": None,
        "index_low": None,
        "index_close": None,
        "prior_daily_closes": [],
        "india_vix": None,
        "india_vix_prev_close": None,
        "atm_iv_pct": None,
        "expiry_date": None,
        "bars": [],
        "raw_metadata": {"data_source": "manual-data-based"},
    }
    eod_json_path = os.path.join(root, f"eod_{inst}_template.json")
    with open(eod_json_path, "w", encoding="utf-8") as f:
        json.dump(eod_json_template, f, indent=2)
    paths["eod_json"] = eod_json_path

    morning_json_template = {
        "instrument": inst,
        "trading_date": morning_date,
        "source_timestamp_ist": f"{morning_date}T09:28:00+05:30",
        "open_price": None,
        "morning_high": None,
        "morning_low": None,
        "morning_price": None,
        "india_vix": None,
        "atm_iv_pct": None,
        "atm_ce_premium": None,
        "atm_pe_premium": None,
        "futures_or_option_volume": None,
        "expiry_date": None,
        "bars": [],
        "raw_metadata": {"data_source": "manual-data-based"},
    }
    morning_json_path = os.path.join(root, f"morning_{inst}_template.json")
    with open(morning_json_path, "w", encoding="utf-8") as f:
        json.dump(morning_json_template, f, indent=2)
    paths["morning_json"] = morning_json_path

    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description="Shadow Observer P1 Manual CSV/JSON Template Utility")
    parser.add_argument("--init-templates", action="store_true", help="Write blank manual CSV and JSON templates")
    parser.add_argument("--out-dir", default=None, help="Output directory for --init-templates")
    parser.add_argument("--instrument", default="NIFTY", choices=["NIFTY", "SENSEX"])
    parser.add_argument("--eod-date", default="YYYY-MM-DD")
    parser.add_argument("--morning-date", default="YYYY-MM-DD")

    parser.add_argument("--convert", action="store_true", help="Convert manual CSVs into static fixture JSON files")
    parser.add_argument("--fixture-dir", default=None, help="Target fixture root directory (writes eod/ and morning/)")
    parser.add_argument("--eod-csv", default=None)
    parser.add_argument("--morning-csv", default=None)
    parser.add_argument("--eod-bars-csv", default=None)
    parser.add_argument("--morning-bars-csv", default=None)
    args = parser.parse_args()

    if args.init_templates:
        target = args.out_dir or "."
        res = write_manual_templates(
            target, instrument=args.instrument, eod_date=args.eod_date, morning_date=args.morning_date
        )
        print(json.dumps({"action": "init_templates", "files": res}, indent=2))
        return 0

    if args.convert:
        if not args.fixture_dir:
            parser.error("--convert requires --fixture-dir")
        res = import_manual_csv_to_fixtures(
            fixture_dir=args.fixture_dir,
            eod_csv=args.eod_csv,
            morning_csv=args.morning_csv,
            eod_bars_csv=args.eod_bars_csv,
            morning_bars_csv=args.morning_bars_csv,
        )
        print(json.dumps({"action": "convert", "written_fixtures": res}, indent=2))
        return 0

    parser.error("Specify --init-templates or --convert")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
