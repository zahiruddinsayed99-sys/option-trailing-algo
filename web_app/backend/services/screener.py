"""V2.4 Paginated ATM±5 Screener & Progressive Budget Waterfall."""

from __future__ import annotations

import datetime
from typing import Any, Literal

from web_app.backend.config import (
    BUDGET_TIERS_INR,
    INDEX_SPECS,
    STOCK_MAX_OTM_PCT,
    STOCK_MAX_SPREAD_ABS,
    STOCK_MAX_SPREAD_PCT,
)
from web_app.backend.schemas import (
    OptionGreeksInfo,
    StrikeContractQuote,
    StrikeRow,
    UnderlyingChainBatch,
)
from web_app.backend.services.freshness import evaluate_freshness
from web_app.backend.services.greeks import compute_option_greeks
from web_app.backend.services.symbol_master import ExpiryChainMeta


def _compute_otm_pct(spot: float, strike: float, side: str) -> float:
    if spot <= 0:
        return 0.0
    if side == "CE":
        return max(0.0, ((strike - spot) / spot) * 100.0)
    return max(0.0, ((spot - strike) / spot) * 100.0)


def _safe_nonneg_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def evaluate_contract_quote(
    symbol: str,
    side: str,
    strike: float,
    spot: float,
    lot_size: int,
    raw_quote: dict[str, Any] | None,
    is_stock: bool,
    dte: float | None = None,
    now_ist: datetime.datetime | None = None,
) -> StrikeContractQuote:
    """Evaluates a single CE/PE contract against liquidity, OTM, spread, and 6K/8K/10K tiers."""
    if not isinstance(raw_quote, dict):
        return StrikeContractQuote(
            symbol=symbol,
            side=side,  # type: ignore[arg-type]
            strike=strike,
            liquid=False,
            reject_reason="Quote unavailable",
            freshness=evaluate_freshness(None, now_ist=now_ist),
        )

    quote_ts = (
        raw_quote.get("timestamp")
        or raw_quote.get("ts")
        or raw_quote.get("last_trade_time")
        or raw_quote.get("ltt")
    )
    freshness = evaluate_freshness(quote_ts, now_ist=now_ist)
    oi = _safe_nonneg_float(raw_quote.get("oi") if raw_quote.get("oi") is not None else raw_quote.get("open_interest"))

    ltp = float(raw_quote.get("ltp") or raw_quote.get("last_price") or raw_quote.get("close") or 0.0)
    if ltp <= 0:
        return StrikeContractQuote(
            symbol=symbol,
            side=side,  # type: ignore[arg-type]
            strike=strike,
            liquid=False,
            reject_reason="Invalid LTP",
            oi=oi,
            freshness=freshness,
        )

    raw_low = raw_quote.get("low") or raw_quote.get("day_low") or raw_quote.get("l")
    day_low = round(float(raw_low), 2) if raw_low and float(raw_low) > 0 else None
    bid = float(raw_quote.get("bid") or 0.0) or None
    ask = float(raw_quote.get("ask") or 0.0) or None
    volume = float(raw_quote.get("volume") or 0.0)
    lot_cost = round(ltp * lot_size, 2)
    otm_pct = round(_compute_otm_pct(spot, strike, side), 2)

    spread_abs: float | None = None
    spread_pct: float | None = None
    if bid and ask and ask >= bid > 0:
        spread_abs = round(ask - bid, 2)
        spread_pct = round(((ask - bid) / ask) * 100.0, 2)

    reject_reason: str | None = None
    if is_stock:
        if otm_pct > STOCK_MAX_OTM_PCT:
            reject_reason = f"OTM {otm_pct:.2f}% > {STOCK_MAX_OTM_PCT:.1f}%"
        elif volume <= 0:
            reject_reason = "Zero volume"
        elif spread_abs is not None and spread_pct is not None:
            if spread_abs > STOCK_MAX_SPREAD_ABS and spread_pct > STOCK_MAX_SPREAD_PCT:
                reject_reason = f"Wide spread ({spread_pct:.2f}% / ₹{spread_abs:.2f})"

    if reject_reason is None and lot_cost > BUDGET_TIERS_INR[-1]:
        reject_reason = f"Exceeds ₹{BUDGET_TIERS_INR[-1]:,} cap (₹{lot_cost:,.0f})"

    liquid = reject_reason is None
    tier_6k = liquid and lot_cost <= BUDGET_TIERS_INR[0]
    tier_8k = liquid and lot_cost <= BUDGET_TIERS_INR[1]
    tier_10k = liquid and lot_cost <= BUDGET_TIERS_INR[2]

    greeks: OptionGreeksInfo | None = None
    if dte is not None and side in ("CE", "PE"):
        opt_side: Literal["CE", "PE"] = "CE" if side == "CE" else "PE"
        greeks = compute_option_greeks(
            option_price=ltp,
            spot=spot,
            strike=strike,
            dte=float(dte),
            side=opt_side,
        )

    return StrikeContractQuote(
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        strike=strike,
        ltp=round(ltp, 2),
        day_low=day_low,
        bid=round(bid, 2) if bid else None,
        ask=round(ask, 2) if ask else None,
        volume=volume,
        lot_cost=lot_cost,
        otm_pct=otm_pct,
        spread_pct=spread_pct,
        spread_abs=spread_abs,
        tier_6k=tier_6k,
        tier_8k=tier_8k,
        tier_10k=tier_10k,
        liquid=liquid,
        reject_reason=reject_reason,
        oi=oi,
        freshness=freshness,
        greeks=greeks,
    )


def select_progressive_tier(
    contracts: list[StrikeContractQuote],
    requested_tier: int | None = None,
) -> int | None:
    """Selects <=6K -> <=8K -> <=10K waterfall tier, or honors explicit tier if valid."""
    if requested_tier in BUDGET_TIERS_INR:
        return requested_tier
    if any(c.tier_6k for c in contracts):
        return BUDGET_TIERS_INR[0]
    if any(c.tier_8k for c in contracts):
        return BUDGET_TIERS_INR[1]
    if any(c.tier_10k for c in contracts):
        return BUDGET_TIERS_INR[2]
    return None


def _matches_tier(c: StrikeContractQuote, tier: int | None) -> bool:
    if tier == 6000:
        return c.tier_6k
    if tier == 8000:
        return c.tier_8k
    if tier == 10000:
        return c.tier_10k
    return False


def build_underlying_chain_batch(
    meta: ExpiryChainMeta,
    spot: float,
    raw_quotes: dict[str, dict[str, Any]],
    requested_tier: int | None = None,
    now_ist: datetime.datetime | None = None,
) -> UnderlyingChainBatch:
    """Builds the 11-row ATM±5 chain with progressive <=6K -> <=8K -> <=10K waterfall."""
    is_stock = meta.name not in INDEX_SPECS
    atm_strike = min(meta.strikes, key=lambda st: (abs(st - spot), st))

    rows: list[StrikeRow] = []
    all_contracts: list[StrikeContractQuote] = []

    for st in meta.strikes:
        ce_sym = meta.contracts.get((st, "CE"))
        pe_sym = meta.contracts.get((st, "PE"))

        ce_quote = (
            evaluate_contract_quote(
                symbol=ce_sym,
                side="CE",
                strike=st,
                spot=spot,
                lot_size=meta.lot_size,
                raw_quote=raw_quotes.get(ce_sym) or raw_quotes.get(f"{meta.exchange}:{ce_sym}"),
                is_stock=is_stock,
                dte=meta.dte,
                now_ist=now_ist,
            )
            if ce_sym
            else None
        )
        pe_quote = (
            evaluate_contract_quote(
                symbol=pe_sym,
                side="PE",
                strike=st,
                spot=spot,
                lot_size=meta.lot_size,
                raw_quote=raw_quotes.get(pe_sym) or raw_quotes.get(f"{meta.exchange}:{pe_sym}"),
                is_stock=is_stock,
                dte=meta.dte,
                now_ist=now_ist,
            )
            if pe_sym
            else None
        )

        if ce_quote:
            all_contracts.append(ce_quote)
        if pe_quote:
            all_contracts.append(pe_quote)

        rows.append(
            StrikeRow(
                strike=st,
                is_atm=(st == atm_strike),
                ce=ce_quote,
                pe=pe_quote,
            )
        )

    selected_tier = select_progressive_tier(all_contracts, requested_tier=requested_tier)

    def _pick_best(side: str) -> StrikeContractQuote | None:
        cands = [
            c for c in all_contracts
            if c.side == side and _matches_tier(c, selected_tier)
        ]
        if not cands:
            return None
        return min(cands, key=lambda c: (abs(c.strike - spot), -(c.lot_cost or 0.0)))

    return UnderlyingChainBatch(
        underlying=meta.name,
        exchange=meta.exchange,
        spot=round(spot, 2),
        atm_strike=atm_strike,
        expiry=meta.expiry,
        dte=meta.dte,
        lot_size=meta.lot_size,
        strike_step=meta.strike_step,
        selected_tier=selected_tier,
        rows=rows,
        best_ce=_pick_best("CE"),
        best_pe=_pick_best("PE"),
    )
