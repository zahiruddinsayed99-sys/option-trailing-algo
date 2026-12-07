"""Pure quantitative volatility and range calculation helpers for P1 Shadow Observer."""

from __future__ import annotations

import math
from typing import Optional, Sequence, Tuple

from shadow_observer.models import OHLCVBar


def is_finite_number(val: object) -> bool:
    """True when val is a finite non-boolean int or float."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def is_finite_positive(val: object) -> bool:
    """True when val is finite and strictly > 0."""
    return is_finite_number(val) and float(val) > 0.0


def infer_bar_minutes(bars: Sequence[OHLCVBar], default_minutes: float = 3.0) -> float:
    """Infers median bar spacing in minutes from consecutive timestamps when available."""
    import datetime

    parsed: list[datetime.datetime] = []
    for bar in bars:
        try:
            dt = datetime.datetime.fromisoformat(str(bar.timestamp_ist))
            parsed.append(dt)
        except Exception:
            continue
    if len(parsed) < 2:
        return default_minutes
    deltas = []
    for prev_dt, cur_dt in zip(parsed, parsed[1:]):
        diff_min = (cur_dt - prev_dt).total_seconds() / 60.0
        if 0.5 <= diff_min <= 60.0:
            deltas.append(diff_min)
    if not deltas:
        return default_minutes
    deltas.sort()
    mid = len(deltas) // 2
    return deltas[mid]


def compute_annualized_realized_vol_pct(
    closes: Sequence[float],
    bars_per_day: float = 125.0,
    trading_days_per_year: int = 252,
) -> Optional[float]:
    """Computes annualized realized volatility (%) from sequential close prices.

    Uses sample standard deviation of log returns scaled by sqrt(bars_per_day * trading_days_per_year).
    Returns None if fewer than 3 valid positive closes (2 returns) are available.
    """
    valid = [float(c) for c in closes if is_finite_positive(c)]
    if len(valid) < 3 or bars_per_day <= 0 or trading_days_per_year <= 0:
        return None
    log_rets = [math.log(cur / prev) for prev, cur in zip(valid, valid[1:])]
    n = len(log_rets)
    if n < 2:
        return None
    mean_r = sum(log_rets) / n
    var_r = sum((r - mean_r) ** 2 for r in log_rets) / (n - 1)
    if var_r < 0.0:
        return None
    ann_factor = math.sqrt(float(bars_per_day) * float(trading_days_per_year))
    return round(math.sqrt(var_r) * ann_factor * 100.0, 4)


def compute_bars_realized_vol_pct(
    bars: Sequence[OHLCVBar],
    market_minutes_per_day: int = 375,
    trading_days_per_year: int = 252,
    bar_minutes: Optional[float] = None,
) -> Tuple[Optional[float], str]:
    """Computes annualized RV (%) from intraday OHLCV bars and returns (rv_pct, method_label)."""
    if len(bars) < 3:
        return None, "insufficient_bars"
    step_min = bar_minutes if (bar_minutes and bar_minutes > 0) else infer_bar_minutes(bars)
    bars_per_day = float(market_minutes_per_day) / float(step_min)
    rv = compute_annualized_realized_vol_pct(
        [b.close for b in bars],
        bars_per_day=bars_per_day,
        trading_days_per_year=trading_days_per_year,
    )
    if rv is None:
        return None, "invalid_closes"
    return rv, f"intraday_log_return_{step_min:g}m"


def compute_pct_change(current: Optional[float], baseline: Optional[float]) -> Optional[float]:
    """Computes percentage change ((current - baseline) / baseline * 100) safely."""
    if not is_finite_number(current) or not is_finite_positive(baseline):
        return None
    return round(((float(current) - float(baseline)) / float(baseline)) * 100.0, 4)
