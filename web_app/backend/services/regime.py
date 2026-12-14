"""V2.4 Market Regime, DTE == 0 Hard Block, and India VIX <= 16 Routing."""

from __future__ import annotations

import datetime
import math
from typing import Any

from web_app.backend.config import (
    CURATED_LIQUID_STOCKS,
    INDEX_SHORT_DTE_MAX,
    INDEX_SPECS,
    IST,
    VIX_THRESHOLD,
)
from web_app.backend.schemas import IndexRegimeStatus, RankedStockSpot, RegimeResponse


def evaluate_index_eligibility(
    symbol: str,
    dte: int | None,
    vix: float | None,
    expiry: str | None = None,
    lot_size: int | None = None,
    spot: float | None = None,
) -> IndexRegimeStatus:
    """Applies V2.4 DTE == 0 hard block and VIX <= 16 routing rules to an index."""
    if dte is None:
        return IndexRegimeStatus(
            symbol=symbol,
            spot=spot,
            expiry=expiry,
            dte=None,
            lot_size=lot_size,
            blocked=True,
            eligible=False,
            reason="Expiry unavailable in symbol master",
        )
    if dte == 0:
        return IndexRegimeStatus(
            symbol=symbol,
            spot=spot,
            expiry=expiry,
            dte=0,
            lot_size=lot_size,
            blocked=True,
            eligible=False,
            reason="NO TRADE: DTE == 0 expiry-day index hard block",
        )
    if vix is not None and vix > VIX_THRESHOLD and dte > INDEX_SHORT_DTE_MAX:
        return IndexRegimeStatus(
            symbol=symbol,
            spot=spot,
            expiry=expiry,
            dte=dte,
            lot_size=lot_size,
            blocked=False,
            eligible=False,
            reason=f"Skipped: India VIX {vix:.2f} > {VIX_THRESHOLD:.0f} and DTE {dte} > {INDEX_SHORT_DTE_MAX}",
        )
    if vix is not None and vix > VIX_THRESHOLD and 1 <= dte <= INDEX_SHORT_DTE_MAX:
        return IndexRegimeStatus(
            symbol=symbol,
            spot=spot,
            expiry=expiry,
            dte=dte,
            lot_size=lot_size,
            blocked=False,
            eligible=True,
            reason=f"Conditional: VIX > {VIX_THRESHOLD:.0f}, 1 <= DTE ({dte}) <= 2 (eligible only if <= ₹10,000)",
        )
    return IndexRegimeStatus(
        symbol=symbol,
        spot=spot,
        expiry=expiry,
        dte=dte,
        lot_size=lot_size,
        blocked=False,
        eligible=True,
        reason=f"Eligible: DTE={dte} >= 1 and VIX <= {VIX_THRESHOLD:.0f}",
    )


def classify_routing_mode(vix: float | None, index_statuses: list[IndexRegimeStatus]) -> str:
    """Determines V2.4 routing mode from India VIX and index DTE statuses."""
    if vix is None or vix <= VIX_THRESHOLD:
        if any(idx.eligible and not idx.blocked for idx in index_statuses):
            return "INDEX_AND_STOCKS"
        return "STOCKS_ONLY"

    has_short_dte_index = any(
        (not idx.blocked) and idx.eligible and idx.dte is not None and 1 <= idx.dte <= INDEX_SHORT_DTE_MAX
        for idx in index_statuses
    )
    if has_short_dte_index:
        return "STOCKS_PRIORITY_INDEX_IF_LE_10K"
    return "STOCKS_ONLY"


def rank_stock_spots(raw_quotes: dict[str, dict[str, Any]]) -> list[RankedStockSpot]:
    """Ranks curated liquid stocks by descending |Day % Change|."""
    ranked: list[RankedStockSpot] = []
    for sym in CURATED_LIQUID_STOCKS:
        q = raw_quotes.get(sym) or raw_quotes.get(f"NSE:{sym}")
        if not isinstance(q, dict):
            continue
        ltp = float(q.get("ltp") or q.get("last_price") or q.get("close") or 0.0)
        if ltp <= 0:
            continue
        prev_close_raw = q.get("prev_close") or q.get("previous_close") or q.get("pc") or q.get("open")
        prev_close = float(prev_close_raw) if prev_close_raw and float(prev_close_raw) > 0 else None
        if prev_close:
            chg_pct = ((ltp - prev_close) / prev_close) * 100.0
        else:
            chg_pct = float(q.get("change_pct") or q.get("pChange") or 0.0)
        ranked.append(
            RankedStockSpot(
                symbol=sym,
                exchange="NSE",
                ltp=round(ltp, 2),
                prev_close=round(prev_close, 2) if prev_close else None,
                day_change_pct=round(chg_pct, 2),
                abs_change_pct=round(abs(chg_pct), 2),
            )
        )
    ranked.sort(key=lambda item: (-item.abs_change_pct, item.symbol))
    return ranked


def build_regime_response(
    raw_quotes: dict[str, dict[str, Any]],
    index_expiries: dict[str, tuple[str, int, int] | None],
    now_ist: datetime.datetime | None = None,
    cache_hit: bool = False,
) -> RegimeResponse:
    """Pure-logic builder for `GET /api/screener/regime`."""
    ts = (now_ist or datetime.datetime.now(IST)).strftime("%Y-%m-%d %H:%M:%S IST")

    vix_q = raw_quotes.get("INDIAVIX") or raw_quotes.get("NSE_INDEX:INDIAVIX") or {}
    raw_vix = vix_q.get("ltp") or vix_q.get("last_price") or vix_q.get("close")
    vix = round(float(raw_vix), 2) if raw_vix and float(raw_vix) > 0 else None

    if vix is None:
        vix_regime = "UNKNOWN"
    elif vix <= VIX_THRESHOLD:
        vix_regime = "LOW_VOL_LE_16"
    else:
        vix_regime = "HIGH_VOL_GT_16"

    indices: list[IndexRegimeStatus] = []
    for idx_name, spec in INDEX_SPECS.items():
        spot_exch = str(spec["spot_exchange"])
        q = raw_quotes.get(idx_name) or raw_quotes.get(f"{spot_exch}:{idx_name}") or {}
        raw_spot = q.get("ltp") or q.get("last_price") or q.get("close")
        spot = round(float(raw_spot), 2) if raw_spot and float(raw_spot) > 0 else None

        exp_info = index_expiries.get(idx_name)
        expiry, dte, lot_size = exp_info if exp_info else (None, None, None)
        indices.append(
            evaluate_index_eligibility(
                symbol=idx_name,
                dte=dte,
                vix=vix,
                expiry=expiry,
                lot_size=lot_size,
                spot=spot,
            )
        )

    routing_mode = classify_routing_mode(vix, indices)
    ranked_stocks = rank_stock_spots(raw_quotes)
    total_batches = math.ceil(len(ranked_stocks) / 2) if ranked_stocks else 0

    return RegimeResponse(
        timestamp_ist=ts,
        vix=vix,
        vix_regime=vix_regime,
        routing_mode=routing_mode,
        indices=indices,
        ranked_stocks=ranked_stocks,
        total_stock_batches=total_batches,
        cache_hit=cache_hit,
    )
