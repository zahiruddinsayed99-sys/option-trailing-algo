"""V2.4 Market Regime, DTE == 0 Hard Block, and India VIX <= 16 Routing."""

from __future__ import annotations

import datetime
import math
from typing import Any, Sequence

from web_app.backend.config import (
    CURATED_LIQUID_STOCKS,
    INDEX_SHORT_DTE_MAX,
    INDEX_SPECS,
    IST,
    VIX_THRESHOLD,
)
from web_app.backend.schemas import (
    IndexBuyerRegime,
    IndexRegimeStatus,
    RankedStockSpot,
    RegimeResponse,
    StockBuyerScore,
)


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


def _score_vix_band(vix: float | None) -> tuple[int, str]:
    if vix is None:
        return 10, "VIX unavailable (neutral 10/25)"
    if 13.0 <= vix <= 18.0:
        return 25, f"VIX {vix:.2f} in optimal 13–18 band"
    if 11.0 <= vix < 13.0 or 18.0 < vix <= 21.0:
        return 15, f"VIX {vix:.2f} acceptable (near 13–18 band)"
    return 5, f"VIX {vix:.2f} outside optimal 13–18 band"


def _score_session_window(now_ist: datetime.datetime | None) -> tuple[int, str, str]:
    dt = (now_ist.astimezone(IST) if now_ist and now_ist.tzinfo else (now_ist or datetime.datetime.now(IST)))
    hm = (dt.hour, dt.minute)
    if (9, 30) <= hm <= (10, 30):
        return 25, "09:30-10:30 IST", "Active opening trend window (09:30–10:30 IST)"
    if (13, 30) <= hm <= (14, 30):
        return 25, "13:30-14:30 IST", "Active afternoon momentum window (13:30–14:30 IST)"
    if (11, 30) <= hm < (13, 30):
        return 20, "11:30-13:30 IST", "Active midday window (11:30–13:30 IST)"
    if (9, 15) <= hm < (9, 30) or (10, 30) < hm < (11, 30) or (14, 30) < hm <= (15, 15):
        return 10, "OFF_PEAK", f"Off-peak IST session ({dt.strftime('%H:%M')} IST)"
    return 0, "CLOSED", f"Outside market hours ({dt.strftime('%H:%M')} IST)"


def score_index_buyer_regime(
    vix: float | None,
    ranked_stocks: Sequence[RankedStockSpot] | None = None,
    constituent_changes: Sequence[float] | None = None,
    index_statuses: Sequence[IndexRegimeStatus] | None = None,
    max_index_dte: int | None = None,
    now_ist: datetime.datetime | None = None,
) -> IndexBuyerRegime:
    """Tier-1 Index Buyer Regime (0–100): VIX band, breadth, IST window, and Index DTE."""
    vix_score, vix_reason = _score_vix_band(vix)
    session_score, session_label, session_reason = _score_session_window(now_ist)

    changes: list[float] = []
    if constituent_changes is not None:
        changes = [float(x) for x in constituent_changes]
    elif ranked_stocks:
        changes = [float(s.day_change_pct) for s in ranked_stocks]

    advances = sum(1 for x in changes if x > 0)
    declines = sum(1 for x in changes if x < 0)
    avg_abs = round(sum(abs(x) for x in changes) / len(changes), 2) if changes else 0.0
    if changes:
        skew = abs(advances - declines) / len(changes)
        if avg_abs >= 0.35 and skew >= 0.4:
            breadth_score = 25
            breadth_reason = f"Strong breadth: |avg|={avg_abs:.2f}% >= 0.35%, Adv/Dec={advances}/{declines}"
        elif avg_abs >= 0.35 or skew >= 0.4:
            breadth_score = 15
            breadth_reason = f"Moderate breadth: |avg|={avg_abs:.2f}%, Adv/Dec={advances}/{declines}"
        elif avg_abs >= 0.15:
            breadth_score = 8
            breadth_reason = f"Mild breadth: |avg|={avg_abs:.2f}%, Adv/Dec={advances}/{declines}"
        else:
            breadth_score = 0
            breadth_reason = f"Flat breadth: |avg|={avg_abs:.2f}% < 0.15%"
    else:
        breadth_score = 0
        breadth_reason = "Breadth unavailable"

    eff_dte = max_index_dte
    if eff_dte is None and index_statuses:
        dtes = [idx.dte for idx in index_statuses if idx.dte is not None]
        eff_dte = max(dtes) if dtes else None

    if eff_dte is None:
        dte_score = 0
        dte_reason = "Index DTE unavailable"
    elif eff_dte == 0:
        dte_score = 0
        dte_reason = "Index DTE == 0 (expiry-day hard avoid)"
    elif eff_dte >= 2:
        dte_score = 25
        dte_reason = f"Index DTE={eff_dte} >= 2"
    else:
        dte_score = 12
        dte_reason = f"Index DTE={eff_dte} (short DTE)"

    total_score = max(0, min(100, vix_score + breadth_score + session_score + dte_score))
    if eff_dte == 0:
        verdict = "AVOID"
    elif total_score >= 70:
        verdict = "FAVORABLE"
    elif total_score >= 45:
        verdict = "SELECTIVE"
    else:
        verdict = "AVOID"

    return IndexBuyerRegime(
        score=total_score,
        verdict=verdict,  # type: ignore[arg-type]
        vix_score=vix_score,
        breadth_score=breadth_score,
        session_score=session_score,
        dte_score=dte_score,
        advances=advances,
        declines=declines,
        avg_abs_change_pct=avg_abs,
        session_window=session_label,
        reasons=[vix_reason, breadth_reason, session_reason, dte_reason],
    )


def score_stock_buyer_setup(
    rvol: float | None = None,
    ivp: float | None = None,
    spread_pct: float | None = None,
    dte: int | None = None,
    htf_aligned: bool = False,
) -> StockBuyerScore:
    """Tier-2 Stock Buyer Score (0–100), independent of index direction."""
    reasons: list[str] = []

    if rvol is None:
        rvol_score = 10
        reasons.append("RVOL unavailable (neutral 10/25)")
    elif rvol >= 1.5:
        rvol_score = 25
        reasons.append(f"RVOL {rvol:.2f}x >= 1.50x")
    elif rvol >= 1.25:
        rvol_score = 20
        reasons.append(f"RVOL {rvol:.2f}x >= 1.25x")
    elif rvol >= 1.0:
        rvol_score = 10
        reasons.append(f"RVOL {rvol:.2f}x >= 1.00x")
    else:
        rvol_score = 0
        reasons.append(f"Low RVOL {rvol:.2f}x < 1.00x")

    if ivp is None:
        ivp_score = 10
        reasons.append("IVP unavailable (neutral 10/20)")
    elif ivp < 35.0:
        ivp_score = 20
        reasons.append(f"Low IVP {ivp:.1f}% < 35% (cheap option)")
    elif ivp < 50.0:
        ivp_score = 15
        reasons.append(f"Moderate IVP {ivp:.1f}% < 50%")
    elif ivp < 70.0:
        ivp_score = 8
        reasons.append(f"Elevated IVP {ivp:.1f}%")
    else:
        ivp_score = 0
        reasons.append(f"High IVP {ivp:.1f}% >= 70% (expensive option)")

    if spread_pct is None:
        spread_score = 10
        reasons.append("Spread unavailable (neutral 10/20)")
    elif spread_pct <= 0.8:
        spread_score = 20
        reasons.append(f"Tight spread {spread_pct:.2f}%")
    elif spread_pct <= 1.5:
        spread_score = 15
        reasons.append(f"Acceptable spread {spread_pct:.2f}%")
    elif spread_pct <= 2.5:
        spread_score = 8
        reasons.append(f"Wide spread {spread_pct:.2f}%")
    else:
        spread_score = 0
        reasons.append(f"Excessive spread {spread_pct:.2f}% > 2.5%")

    if dte is None:
        dte_score = 5
        reasons.append("DTE unavailable (5/15)")
    elif dte >= 5:
        dte_score = 15
        reasons.append(f"DTE={dte} >= 5")
    elif dte >= 4:
        dte_score = 12
        reasons.append(f"DTE={dte} >= 4")
    elif dte >= 2:
        dte_score = 6
        reasons.append(f"Short DTE={dte}")
    else:
        dte_score = 0
        reasons.append(f"Very short DTE={dte} < 2")

    htf_score = 20 if htf_aligned else 0
    reasons.append("15m HTF aligned" if htf_aligned else "15m HTF not aligned")

    total = max(0, min(100, rvol_score + ivp_score + spread_score + dte_score + htf_score))
    verdict = "FAVORABLE" if total >= 70 else ("SELECTIVE" if total >= 45 else "AVOID")

    return StockBuyerScore(
        score=total,
        verdict=verdict,  # type: ignore[arg-type]
        rvol_score=rvol_score,
        ivp_score=ivp_score,
        spread_score=spread_score,
        dte_score=dte_score,
        htf_score=htf_score,
        reasons=reasons,
    )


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
    index_buyer_regime = score_index_buyer_regime(
        vix=vix,
        ranked_stocks=ranked_stocks,
        index_statuses=indices,
        now_ist=now_ist,
    )

    return RegimeResponse(
        timestamp_ist=ts,
        vix=vix,
        vix_regime=vix_regime,
        routing_mode=routing_mode,
        indices=indices,
        ranked_stocks=ranked_stocks,
        total_stock_batches=total_batches,
        cache_hit=cache_hit,
        index_buyer_regime=index_buyer_regime,
    )
