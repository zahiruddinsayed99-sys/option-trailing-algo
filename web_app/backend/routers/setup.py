"""Stage 2/3 Setup Gate, Quick Contract Inspector, Late-Entry SL, and Shadow Replay endpoints."""

from __future__ import annotations

import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query

from web_app.backend.cache import SingleFlightTTLCache
from web_app.backend.config import TTL_BARS_SEC
from web_app.backend.schemas import (
    DualHorizonTargets,
    FreshnessInfo,
    HtfLevelsInfo,
    LateEntryRequest,
    LateEntryResponse,
    OptionGreeksInfo,
    SetupEvaluateRequest,
    SetupEvaluateResponse,
    SetupInspectResponse,
    ShadowReplayRequest,
    ShadowReplayResponse,
)
from web_app.backend.services.freshness import evaluate_freshness
from web_app.backend.services.greeks import compute_option_greeks
from web_app.backend.services.levels_htf import (
    compute_htf_alignment,
    compute_opening_range,
    compute_pdh_pdl,
    compute_swing_invalidation,
)
from web_app.backend.services.risk_math import build_dual_horizon_targets, evaluate_late_entry
from web_app.backend.services.setup_gate import (
    evaluate_setup_gate,
    inspect_contract_setup,
    run_shadow_replay,
)
from web_app.backend.services.symbol_master import SymbolMasterService

router = APIRouter(prefix="/api/setup", tags=["setup"])

_bars_cache = SingleFlightTTLCache[list[dict[str, Any]] | None]()
_symbol_master = SymbolMasterService()
_broker_instance: Any = None


def _get_broker() -> Any:
    global _broker_instance
    if _broker_instance is None:
        from broker_adapter import BrokerAdapter

        _broker_instance = BrokerAdapter()
    return _broker_instance


def _get_cached_bars(broker: Any, symbol: str, exchange: str) -> list[dict[str, Any]]:
    key = f"bars:{exchange}:{symbol}:3m"

    def _load() -> list[dict[str, Any]]:
        try:
            return broker.fetch_intraday_history(symbol, exchange=exchange, interval="3m") or []
        except Exception:
            return []

    bars, _ = _bars_cache.get_or_load(key, TTL_BARS_SEC, _load)
    return bars or []


def _get_cached_htf_bars(
    broker: Any,
    symbol: str,
    exchange: str,
    interval: str,
    lookback_days: int,
) -> list[dict[str, Any]] | None:
    key = f"bars:{exchange}:{symbol}:{interval}"

    def _load() -> list[dict[str, Any]] | None:
        try:
            if hasattr(broker, "fetch_multi_day_history"):
                res = broker.fetch_multi_day_history(
                    symbol, exchange=exchange, interval=interval, lookback_days=lookback_days
                )
                return res if res else None
            res = broker.fetch_intraday_history(symbol, exchange=exchange, interval=interval)
            return res if res else None
        except Exception:
            return None

    bars, _ = _bars_cache.get_or_load(key, TTL_BARS_SEC, _load)
    return bars


def _get_safe_quote(broker: Any, symbol: str, exchange: str) -> dict[str, Any] | None:
    try:
        q = broker.get_quote(symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=False)
        return q if isinstance(q, dict) else None
    except Exception:
        return None


def _compute_htf_levels_info(
    spot_bars_3m: list[dict[str, Any]],
    bars_15m: list[dict[str, Any]] | None,
    daily_bars: list[dict[str, Any]] | None,
    spot_ltp: float | None,
    side: Literal["CE", "PE"],
) -> HtfLevelsInfo:
    pdh_pdl = compute_pdh_pdl(daily_bars) if daily_bars else {"pdh": None, "pdl": None, "prev_close": None}
    or_src = bars_15m if bars_15m else spot_bars_3m
    or_15m = compute_opening_range(or_src, minutes=15) if or_src else {"orh": None, "orl": None}
    htf_align = (
        compute_htf_alignment(bars_15m, spot=spot_ltp, side=side)
        if bars_15m and spot_ltp and spot_ltp > 0
        else {"ema9": None, "ema21": None, "vwap": None, "rsi14": None, "atr14": None, "aligned": False}
    )
    swing_inv = compute_swing_invalidation(or_src, side=side) if or_src else None
    return HtfLevelsInfo(
        pdh=pdh_pdl["pdh"],
        pdl=pdh_pdl["pdl"],
        prev_close=pdh_pdl["prev_close"],
        orh=or_15m["orh"],
        orl=or_15m["orl"],
        ema9=htf_align["ema9"],
        ema21=htf_align["ema21"],
        vwap=htf_align["vwap"],
        rsi14=htf_align["rsi14"],
        atr14=htf_align["atr14"],
        aligned=bool(htf_align["aligned"]),
        swing_invalidation=swing_inv,
    )


def enrich_inspect_with_v3(
    res: SetupInspectResponse,
    spot_bars_3m: list[dict[str, Any]],
    bars_15m: list[dict[str, Any]] | None,
    daily_bars: list[dict[str, Any]] | None,
    opt_quote: dict[str, Any] | None,
    now_ist: datetime.datetime | None = None,
) -> SetupInspectResponse:
    """Attaches V3.0 Freshness, Greeks, HTF levels, DualHorizonTargets, and STALE_BLOCKED gate."""
    quote_ts = None
    quote_ltp: float | None = None
    if isinstance(opt_quote, dict):
        quote_ts = (
            opt_quote.get("timestamp")
            or opt_quote.get("ts")
            or opt_quote.get("last_trade_time")
            or opt_quote.get("ltt")
        )
        raw_ltp = opt_quote.get("ltp") or opt_quote.get("last_price") or opt_quote.get("close")
        if raw_ltp and float(raw_ltp) > 0:
            quote_ltp = float(raw_ltp)

    freshness = evaluate_freshness(quote_ts, now_ist=now_ist)
    spot_ltp = res.scorecard.spot_ltp
    opt_ltp = quote_ltp if quote_ltp is not None else res.scorecard.ltp

    greeks = (
        compute_option_greeks(
            option_price=opt_ltp,
            spot=spot_ltp,
            strike=res.strike,
            dte=float(res.dte),
            side=res.side,
        )
        if opt_ltp and spot_ltp and spot_ltp > 0 and res.dte > 0
        else OptionGreeksInfo()
    )
    htf_levels = _compute_htf_levels_info(
        spot_bars_3m=spot_bars_3m,
        bars_15m=bars_15m,
        daily_bars=daily_bars,
        spot_ltp=spot_ltp,
        side=res.side,
    )

    ticket = res.evaluation.ticket
    pb_plan = res.dual_plan.pullback_plan
    entry_ref = (
        ticket.entry_ref
        if ticket
        else (pb_plan.entry_ref if pb_plan else (opt_ltp or 0.0))
    )
    sl_ref = (
        ticket.stop_loss
        if ticket
        else (pb_plan.stop_loss if pb_plan else (entry_ref * 0.85 if entry_ref > 0 else 0.0))
    )
    dual_targets = (
        build_dual_horizon_targets(
            entry=entry_ref,
            sl=sl_ref,
            delta=greeks.delta,
            theta_per_day=greeks.theta_per_day,
            dte=res.dte,
            ivp=greeks.ivp,
            atr14=htf_levels.atr14,
            nearest_sr=None,
        )
        if entry_ref > 0
        else DualHorizonTargets()
    )

    res.freshness = freshness
    res.greeks = greeks
    res.htf_levels = htf_levels
    res.dual_targets = dual_targets
    res.evaluation.freshness = freshness
    res.evaluation.greeks = greeks
    res.evaluation.htf_levels = htf_levels
    res.evaluation.dual_targets = dual_targets

    if not freshness.is_tradable:
        res.lifecycle.state = "STALE_BLOCKED"
        res.lifecycle.summary = f"STALE_BLOCKED: {freshness.reason}"
        res.evaluation.gate_passed = False

    return res


@router.get("/inspect", response_model=SetupInspectResponse)
def get_inspect_setup(query: str = Query(..., min_length=3)) -> SetupInspectResponse:
    resolved = _symbol_master.resolve_contract_query(query)
    if not resolved:
        raise HTTPException(
            status_code=404,
            detail=f"Could not resolve contract query '{query}' in OpenAlgo symbol master.",
        )

    broker = _get_broker()
    if broker.is_rate_limited():
        raise HTTPException(status_code=429, detail="OpenAlgo 429 cooldown active")

    underlying = str(resolved["underlying"])
    u_exch = str(resolved["underlying_exchange"])
    opt_exch = str(resolved["option_exchange"])

    spot_bars = _get_cached_bars(broker, underlying, u_exch)
    ce_bars = _get_cached_bars(broker, str(resolved["ce_symbol"]), opt_exch)
    pe_bars = _get_cached_bars(broker, str(resolved["pe_symbol"]), opt_exch)

    bars_15m = _get_cached_htf_bars(broker, underlying, u_exch, interval="15m", lookback_days=5)
    daily_bars = _get_cached_htf_bars(broker, underlying, u_exch, interval="D", lookback_days=30)
    opt_quote = _get_safe_quote(broker, str(resolved["selected_symbol"]), opt_exch)

    res = inspect_contract_setup(
        query=query,
        resolved=resolved,
        spot_bars=spot_bars,
        ce_bars=ce_bars,
        pe_bars=pe_bars,
    )
    return enrich_inspect_with_v3(
        res=res,
        spot_bars_3m=spot_bars,
        bars_15m=bars_15m,
        daily_bars=daily_bars,
        opt_quote=opt_quote,
    )


@router.post("/evaluate", response_model=SetupEvaluateResponse)
def post_evaluate_setup(req: SetupEvaluateRequest) -> SetupEvaluateResponse:
    broker = _get_broker()
    if broker.is_rate_limited():
        raise HTTPException(status_code=429, detail="OpenAlgo 429 cooldown active")

    spot_bars = _get_cached_bars(broker, req.underlying, req.underlying_exchange)
    ce_bars = _get_cached_bars(broker, req.ce_symbol, req.option_exchange)
    pe_bars = _get_cached_bars(broker, req.pe_symbol, req.option_exchange)
    bars_15m = _get_cached_htf_bars(broker, req.underlying, req.underlying_exchange, interval="15m", lookback_days=5)
    daily_bars = _get_cached_htf_bars(broker, req.underlying, req.underlying_exchange, interval="D", lookback_days=30)

    eval_res = evaluate_setup_gate(
        ce_symbol=req.ce_symbol,
        pe_symbol=req.pe_symbol,
        lot_size=req.lot_size,
        spot_bars=spot_bars,
        ce_bars=ce_bars,
        pe_bars=pe_bars,
        underlying_exchange=req.underlying_exchange,
        option_exchange=req.option_exchange,
    )
    side: Literal["CE", "PE"] = "PE" if eval_res.direction_lock == "PE" else "CE"
    spot_ltp = eval_res.spot_indicators.close if eval_res.spot_indicators else None
    eval_res.htf_levels = _compute_htf_levels_info(
        spot_bars_3m=spot_bars,
        bars_15m=bars_15m,
        daily_bars=daily_bars,
        spot_ltp=spot_ltp,
        side=side,
    )
    return eval_res


@router.post("/late-entry", response_model=LateEntryResponse)
def post_late_entry(req: LateEntryRequest) -> LateEntryResponse:
    return evaluate_late_entry(
        trigger_price=req.trigger_price,
        current_ltp=req.current_ltp,
        structural_sl=req.structural_sl,
        lot_size=req.lot_size,
        target_2r=req.target_2r,
        ema9=req.ema9,
        latest_higher_low=req.latest_higher_low,
    )


@router.post("/shadow-replay", response_model=ShadowReplayResponse)
def post_shadow_replay(req: ShadowReplayRequest) -> ShadowReplayResponse:
    return run_shadow_replay(
        ce_symbol=req.ce_symbol,
        pe_symbol=req.pe_symbol,
        lot_size=req.lot_size,
        spot_bars=req.spot_bars,
        ce_bars=req.ce_bars,
        pe_bars=req.pe_bars,
        underlying_exchange=req.underlying_exchange,
        option_exchange=req.option_exchange,
    )
