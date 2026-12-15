"""Screener & Regime API endpoints."""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from web_app.backend.cache import SingleFlightTTLCache
from web_app.backend.config import (
    CURATED_LIQUID_STOCKS,
    INDEX_SPECS,
    TTL_BATCH_SEC,
    TTL_REGIME_SEC,
)
from web_app.backend.schemas import (
    RegimeResponse,
    ScreenerBatchResponse,
    UnderlyingChainBatch,
)
from web_app.backend.services.regime import build_regime_response
from web_app.backend.services.screener import build_underlying_chain_batch
from web_app.backend.services.symbol_master import SymbolMasterService

router = APIRouter(prefix="/api/screener", tags=["screener"])
logger = logging.getLogger(__name__)

_cache = SingleFlightTTLCache[Any]()
_symbol_master = SymbolMasterService(cache=_cache)
_broker_instance: Any = None


def _get_broker() -> Any:
    global _broker_instance
    if _broker_instance is None:
        from broker_adapter import BrokerAdapter

        _broker_instance = BrokerAdapter()
    return _broker_instance


def _fetch_regime_quotes(broker: Any) -> dict[str, dict[str, Any]]:
    symbols = [{"symbol": "INDIAVIX", "exchange": "NSE_INDEX"}]
    for idx_name, spec in INDEX_SPECS.items():
        symbols.append({"symbol": idx_name, "exchange": str(spec["spot_exchange"])})
    for stock in CURATED_LIQUID_STOCKS:
        symbols.append({"symbol": stock, "exchange": "NSE"})
    return broker.get_multiquotes(symbols, exchange="NSE") or {}


@router.get("/regime", response_model=RegimeResponse)
def get_regime() -> RegimeResponse:
    broker = _get_broker()
    if broker.is_rate_limited():
        stale = _cache.get_stale("regime:spot_ranker")
        if stale is not None:
            return stale
        raise HTTPException(status_code=429, detail="OpenAlgo 429 cooldown active")

    def _load() -> RegimeResponse:
        raw_quotes = _fetch_regime_quotes(broker)
        idx_expiries = {}
        for idx_name in INDEX_SPECS:
            info = _symbol_master.get_nearest_expiry_info(idx_name)
            if info:
                exp_str, _, dte, lot_sz = info
                idx_expiries[idx_name] = (exp_str, dte, lot_sz)
            else:
                idx_expiries[idx_name] = None
        return build_regime_response(raw_quotes, idx_expiries, cache_hit=False)

    res, hit = _cache.get_or_load("regime:spot_ranker", TTL_REGIME_SEC, _load)
    if res is None:
        raise HTTPException(status_code=503, detail="Unable to load regime snapshot")
    if hit:
        res.cache_hit = True
    return res


@router.get("/batch", response_model=ScreenerBatchResponse)
def get_screener_batch(
    batch: int = Query(0, ge=0),
    symbol: str | None = Query(None),
    tier: int | None = Query(None),
) -> ScreenerBatchResponse:
    broker = _get_broker()
    if broker.is_rate_limited():
        raise HTTPException(status_code=429, detail="OpenAlgo 429 cooldown active")

    regime = get_regime()
    if symbol:
        target_symbols = [symbol.strip().upper()]
        has_next = False
    elif batch == 0:
        target_symbols = [idx.symbol for idx in regime.indices if idx.eligible and not idx.blocked]
        has_next = regime.total_stock_batches > 0
    else:
        start = (batch - 1) * 2
        end = start + 2
        target_symbols = [s.symbol for s in regime.ranked_stocks[start:end]]
        has_next = end < len(regime.ranked_stocks)

    cache_key = f"batch:{batch}:{symbol or 'ALL'}:{tier or 'AUTO'}"

    def _load_batch() -> ScreenerBatchResponse:
        underlyings: list[UnderlyingChainBatch] = []
        for idx, sym in enumerate(target_symbols):
            if idx > 0:
                time.sleep(0.15)
            spot_exch = (
                str(INDEX_SPECS[sym]["spot_exchange"])
                if sym in INDEX_SPECS
                else "NSE"
            )
            sq = broker.get_quote(sym, spot_exch, advance_sim=False, allow_rest=True, for_order_entry=False) or {}
            spot = float(sq.get("ltp") or sq.get("last_price") or sq.get("close") or 0.0)
            if spot <= 0:
                continue

            meta = _symbol_master.get_chain_meta(sym, spot=spot)
            if meta is None:
                continue

            req_syms = [
                {"symbol": opt_sym, "exchange": meta.exchange}
                for opt_sym in meta.contracts.values()
            ]
            raw_quotes: dict[str, dict[str, Any]] = (
                broker.get_multiquotes(req_syms, exchange=meta.exchange) or {}
                if req_syms
                else {}
            )
            missing_syms = [
                r["symbol"]
                for r in req_syms
                if r["symbol"] not in raw_quotes and f"{meta.exchange}:{r['symbol']}" not in raw_quotes
            ]
            if missing_syms:
                logger.warning(
                    "Screener multiquotes partial response for %s (%s): missing %d/%d symbols: %s",
                    sym,
                    meta.exchange,
                    len(missing_syms),
                    len(req_syms),
                    missing_syms[:10],
                )

            chain = build_underlying_chain_batch(
                meta=meta,
                spot=spot,
                raw_quotes=raw_quotes,
                requested_tier=tier,
            )
            if (
                not symbol
                and batch == 0
                and regime.routing_mode == "STOCKS_PRIORITY_INDEX_IF_LE_10K"
                and chain.selected_tier is None
            ):
                continue
            underlyings.append(chain)
        return ScreenerBatchResponse(
            batch=batch,
            has_next=has_next,
            underlyings=underlyings,
            cache_hit=False,
        )

    res, hit = _cache.get_or_load(cache_key, TTL_BATCH_SEC, _load_batch)
    if res is None:
        raise HTTPException(status_code=503, detail="Unable to load option batch")
    if hit:
        res.cache_hit = True
    return res
