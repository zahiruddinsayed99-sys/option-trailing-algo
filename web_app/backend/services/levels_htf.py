"""V3.0 Higher-Timeframe Levels, Opening Range, HTF Alignment, and Swing Invalidation."""

from __future__ import annotations

import datetime
from typing import Any, Literal

from web_app.backend.config import IST
from web_app.backend.services.freshness import parse_timestamp_ist


def _ema_last(vals: list[float], period: int) -> float:
    k = 2.0 / (period + 1)
    ema = vals[0]
    for v in vals[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def _compute_vwap(bars: list[dict[str, Any]]) -> float:
    cum_pv = 0.0
    cum_v = 0.0
    tp_list: list[float] = []
    for b in bars:
        tp = (float(b["high"]) + float(b["low"]) + float(b["close"])) / 3.0
        vol = float(b.get("volume", 0) or 0)
        tp_list.append(tp)
        cum_pv += tp * vol
        cum_v += vol
    if cum_v > 0.0:
        return cum_pv / cum_v
    return sum(tp_list) / len(tp_list)


def _compute_rsi14(closes: list[float]) -> float | None:
    if len(closes) < 2:
        return None
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]

    period = 14
    if len(deltas) >= period:
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period
        for g, l in zip(gains[period:], losses[period:]):
            avg_gain = (avg_gain * (period - 1) + g) / period
            avg_loss = (avg_loss * (period - 1) + l) / period
    else:
        avg_gain = sum(gains) / len(gains)
        avg_loss = sum(losses) / len(losses)

    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _compute_atr14(bars: list[dict[str, Any]]) -> float | None:
    if not bars:
        return None
    trs: list[float] = []
    for idx, b in enumerate(bars):
        high = float(b["high"])
        low = float(b["low"])
        if idx == 0:
            tr = high - low
        else:
            prev_close = float(bars[idx - 1]["close"])
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)

    period = 14
    if len(trs) >= period:
        atr = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / period
        return atr
    return sum(trs) / len(trs)


def compute_pdh_pdl(
    daily_bars: list[dict[str, Any]],
    now_ist: datetime.datetime | None = None,
) -> dict[str, float | None]:
    """Extract Previous Day High (PDH), Previous Day Low (PDL), and Previous Close."""
    if not daily_bars:
        return {"pdh": None, "pdl": None, "prev_close": None}

    ref_date = (now_ist.astimezone(IST) if now_ist and now_ist.tzinfo else (now_ist or datetime.datetime.now(IST))).date()
    target_bar = daily_bars[-1]
    if len(daily_bars) >= 2:
        last_dt = parse_timestamp_ist(daily_bars[-1].get("timestamp"))
        if last_dt is not None and last_dt.date() == ref_date:
            target_bar = daily_bars[-2]

    return {
        "pdh": round(float(target_bar["high"]), 2),
        "pdl": round(float(target_bar["low"]), 2),
        "prev_close": round(float(target_bar["close"]), 2),
    }


def compute_opening_range(
    intraday_bars: list[dict[str, Any]],
    minutes: int = 15,
) -> dict[str, float | None]:
    """Compute Opening Range High/Low for the first `minutes` from 09:15 IST on the latest session."""
    if not intraday_bars or minutes <= 0:
        return {"orh": None, "orl": None}

    parsed_bars: list[tuple[datetime.datetime, dict[str, Any]]] = []
    for bar in intraday_bars:
        dt = parse_timestamp_ist(bar.get("timestamp"))
        if dt is not None:
            parsed_bars.append((dt, bar))

    if not parsed_bars:
        return {"orh": None, "orl": None}

    latest_date = max(dt.date() for dt, _ in parsed_bars)
    session_start = datetime.datetime.combine(latest_date, datetime.time(9, 15), tzinfo=IST)
    session_end = session_start + datetime.timedelta(minutes=minutes)

    or_bars = [bar for dt, bar in parsed_bars if session_start <= dt < session_end]
    if not or_bars:
        return {"orh": None, "orl": None}

    orh = max(float(b["high"]) for b in or_bars)
    orl = min(float(b["low"]) for b in or_bars)
    return {"orh": round(orh, 2), "orl": round(orl, 2)}


def compute_htf_alignment(
    bars_15m: list[dict[str, Any]],
    spot: float,
    side: Literal["CE", "PE"],
) -> dict[str, Any]:
    """Compute 15m EMA9, EMA21, VWAP, RSI14, ATR14 and directional alignment."""
    if not bars_15m or spot <= 0 or side not in ("CE", "PE"):
        return {
            "ema9": None,
            "ema21": None,
            "vwap": None,
            "rsi14": None,
            "atr14": None,
            "aligned": False,
        }

    closes = [float(b["close"]) for b in bars_15m]
    ema9 = _ema_last(closes, 9)
    ema21 = _ema_last(closes, 21)
    vwap = _compute_vwap(bars_15m)
    rsi14 = _compute_rsi14(closes)
    atr14 = _compute_atr14(bars_15m)

    if side == "CE":
        aligned = spot >= vwap and ema9 >= ema21
    else:
        aligned = spot <= vwap and ema9 <= ema21

    return {
        "ema9": round(ema9, 2),
        "ema21": round(ema21, 2),
        "vwap": round(vwap, 2),
        "rsi14": round(rsi14, 2) if rsi14 is not None else None,
        "atr14": round(atr14, 2) if atr14 is not None else None,
        "aligned": aligned,
    }


def compute_swing_invalidation(
    bars: list[dict[str, Any]],
    side: Literal["CE", "PE"] = "CE",
    lookback: int = 20,
    pivot_window: int = 2,
) -> float | None:
    """Find nearest recent swing low (for CE) or swing high (for PE)."""
    if not bars or side not in ("CE", "PE"):
        return None

    window_bars = bars[-lookback:] if lookback > 0 else bars
    n = len(window_bars)
    if n == 0:
        return None

    w = max(1, min(pivot_window, (n - 1) // 2)) if n >= 3 else 0

    if side == "CE":
        lows = [float(b["low"]) for b in window_bars]
        if w >= 1:
            for idx in range(n - 1 - w, w - 1, -1):
                center = lows[idx]
                if all(center <= lows[j] for j in range(idx - w, idx + w + 1) if j != idx):
                    return round(center, 2)
        return round(min(lows), 2)

    highs = [float(b["high"]) for b in window_bars]
    if w >= 1:
        for idx in range(n - 1 - w, w - 1, -1):
            center = highs[idx]
            if all(center >= highs[j] for j in range(idx - w, idx + w + 1) if j != idx):
                return round(center, 2)
    return round(max(highs), 2)
