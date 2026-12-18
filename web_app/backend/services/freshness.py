"""V3.0 Quote and Bar Freshness Gate (never invents missing timestamps)."""

from __future__ import annotations

import datetime
import math
from typing import Any

from web_app.backend.config import IST, MAX_QUOTE_AGE_SEC
from web_app.backend.schemas import FreshnessInfo


def _normalize_now_ist(now_ist: datetime.datetime | None) -> datetime.datetime:
    if now_ist is None:
        return datetime.datetime.now(IST)
    if now_ist.tzinfo is None:
        return now_ist.replace(tzinfo=IST)
    return now_ist.astimezone(IST)


def _epoch_to_ist(epoch_val: float) -> datetime.datetime | None:
    if not math.isfinite(epoch_val) or epoch_val <= 0:
        return None
    # Distinguish epoch milliseconds (>= 1e11) from epoch seconds
    epoch_sec = epoch_val / 1000.0 if epoch_val >= 1e11 else epoch_val
    try:
        return datetime.datetime.fromtimestamp(epoch_sec, tz=datetime.timezone.utc).astimezone(IST)
    except (OverflowError, OSError, ValueError):
        return None


def parse_timestamp_ist(ts_val: Any) -> datetime.datetime | None:
    """Parse ISO strings, epoch seconds/ms, or datetime into IST. Returns None if invalid."""
    if ts_val is None or isinstance(ts_val, bool):
        return None

    if isinstance(ts_val, datetime.datetime):
        return ts_val.replace(tzinfo=IST) if ts_val.tzinfo is None else ts_val.astimezone(IST)

    if isinstance(ts_val, (int, float)):
        return _epoch_to_ist(float(ts_val))

    if isinstance(ts_val, str):
        raw = ts_val.strip()
        if not raw:
            return None
        iso_str = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.datetime.fromisoformat(iso_str)
            return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
        except ValueError:
            pass
        try:
            return _epoch_to_ist(float(raw))
        except ValueError:
            return None

    return None


def evaluate_freshness(
    quote_ts: Any,
    now_ist: datetime.datetime | None = None,
    max_age_sec: float = MAX_QUOTE_AGE_SEC,
) -> FreshnessInfo:
    """Evaluate quote/bar freshness against now_ist and max_age_sec.

    Missing or unparseable timestamps return status='MISSING', is_tradable=False.
    """
    parsed_dt = parse_timestamp_ist(quote_ts)
    if parsed_dt is None:
        return FreshnessInfo(
            status="MISSING",
            age_sec=None,
            is_tradable=False,
            quote_ts=None,
            reason="Missing or unparseable timestamp",
        )

    ref_now = _normalize_now_ist(now_ist)
    age_sec = max(0.0, (ref_now - parsed_dt).total_seconds())
    rounded_age = round(age_sec, 3)

    if age_sec <= max_age_sec:
        return FreshnessInfo(
            status="FRESH",
            age_sec=rounded_age,
            is_tradable=True,
            quote_ts=parsed_dt.isoformat(),
            reason="Within freshness threshold",
        )

    return FreshnessInfo(
        status="STALE",
        age_sec=rounded_age,
        is_tradable=False,
        quote_ts=parsed_dt.isoformat(),
        reason=f"Age {rounded_age:.1f}s exceeds max {max_age_sec:.1f}s",
    )
