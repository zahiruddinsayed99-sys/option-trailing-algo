"""Stage 2/3 Setup Gate, Quick Contract Inspector, Late-Entry SL, and Shadow Replay endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from web_app.backend.cache import SingleFlightTTLCache
from web_app.backend.config import TTL_BARS_SEC
from web_app.backend.schemas import (
    LateEntryRequest,
    LateEntryResponse,
    SetupEvaluateRequest,
    SetupEvaluateResponse,
    SetupInspectResponse,
    ShadowReplayRequest,
    ShadowReplayResponse,
)
from web_app.backend.services.risk_math import evaluate_late_entry
from web_app.backend.services.setup_gate import (
    evaluate_setup_gate,
    inspect_contract_setup,
    run_shadow_replay,
)
from web_app.backend.services.symbol_master import SymbolMasterService

router = APIRouter(prefix="/api/setup", tags=["setup"])

_bars_cache = SingleFlightTTLCache[list[dict[str, Any]]]()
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
    bars, _ = _bars_cache.get_or_load(
        key,
        TTL_BARS_SEC,
        lambda: broker.fetch_intraday_history(symbol, exchange=exchange, interval="3m") or [],
    )
    return bars or []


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

    spot_bars = _get_cached_bars(
        broker, str(resolved["underlying"]), str(resolved["underlying_exchange"])
    )
    ce_bars = _get_cached_bars(
        broker, str(resolved["ce_symbol"]), str(resolved["option_exchange"])
    )
    pe_bars = _get_cached_bars(
        broker, str(resolved["pe_symbol"]), str(resolved["option_exchange"])
    )

    return inspect_contract_setup(
        query=query,
        resolved=resolved,
        spot_bars=spot_bars,
        ce_bars=ce_bars,
        pe_bars=pe_bars,
    )


@router.post("/evaluate", response_model=SetupEvaluateResponse)
def post_evaluate_setup(req: SetupEvaluateRequest) -> SetupEvaluateResponse:
    broker = _get_broker()
    if broker.is_rate_limited():
        raise HTTPException(status_code=429, detail="OpenAlgo 429 cooldown active")

    spot_bars = _get_cached_bars(broker, req.underlying, req.underlying_exchange)
    ce_bars = _get_cached_bars(broker, req.ce_symbol, req.option_exchange)
    pe_bars = _get_cached_bars(broker, req.pe_symbol, req.option_exchange)

    return evaluate_setup_gate(
        ce_symbol=req.ce_symbol,
        pe_symbol=req.pe_symbol,
        lot_size=req.lot_size,
        spot_bars=spot_bars,
        ce_bars=ce_bars,
        pe_bars=pe_bars,
        underlying_exchange=req.underlying_exchange,
        option_exchange=req.option_exchange,
    )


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
