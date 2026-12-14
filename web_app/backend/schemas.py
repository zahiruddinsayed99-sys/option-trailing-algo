"""Pydantic v2 API schemas for the V2.4 Pre-Trade Decision Cockpit."""

from __future__ import annotations

from typing import Any, Literal

try:
    from pydantic import BaseModel, Field
except ImportError:  # Offline stdlib fallback when pydantic is not yet installed
    class BaseModel:  # type: ignore[no-redef]
        def __init__(self, **data: Any) -> None:
            for k, v in data.items():
                setattr(self, k, v)

        def model_dump(self) -> dict[str, Any]:
            return dict(self.__dict__)

    def Field(default: Any = None, **_: Any) -> Any:  # type: ignore[no-redef]
        return default


class HealthResponse(BaseModel):
    status: str = "ok"
    mode: str = "READ_ONLY"
    symbol_master_available: bool = False
    rate_limited: bool = False


class IndexRegimeStatus(BaseModel):
    symbol: str
    spot: float | None = None
    expiry: str | None = None
    dte: int | None = None
    lot_size: int | None = None
    blocked: bool = False
    eligible: bool = False
    reason: str = ""


class RankedStockSpot(BaseModel):
    symbol: str
    exchange: str = "NSE"
    ltp: float
    prev_close: float | None = None
    day_change_pct: float = 0.0
    abs_change_pct: float = 0.0


class RegimeResponse(BaseModel):
    timestamp_ist: str
    vix: float | None = None
    vix_regime: Literal["LOW_VOL_LE_16", "HIGH_VOL_GT_16", "UNKNOWN"] = "UNKNOWN"
    routing_mode: Literal[
        "INDEX_AND_STOCKS",
        "STOCKS_ONLY",
        "STOCKS_PRIORITY_INDEX_IF_LE_10K",
    ] = "STOCKS_ONLY"
    indices: list[IndexRegimeStatus] = Field(default_factory=list)
    ranked_stocks: list[RankedStockSpot] = Field(default_factory=list)
    total_stock_batches: int = 0
    cache_hit: bool = False


class StrikeContractQuote(BaseModel):
    symbol: str
    side: Literal["CE", "PE"]
    strike: float
    ltp: float | None = None
    day_low: float | None = None
    bid: float | None = None
    ask: float | None = None
    volume: float | None = None
    lot_cost: float | None = None
    otm_pct: float | None = None
    spread_pct: float | None = None
    spread_abs: float | None = None
    tier_6k: bool = False
    tier_8k: bool = False
    tier_10k: bool = False
    liquid: bool = False
    reject_reason: str | None = None


class StrikeRow(BaseModel):
    strike: float
    is_atm: bool = False
    ce: StrikeContractQuote | None = None
    pe: StrikeContractQuote | None = None


class UnderlyingChainBatch(BaseModel):
    underlying: str
    exchange: str
    spot: float
    atm_strike: float
    expiry: str
    dte: int
    lot_size: int
    strike_step: float
    selected_tier: int | None = None
    rows: list[StrikeRow] = Field(default_factory=list)
    best_ce: StrikeContractQuote | None = None
    best_pe: StrikeContractQuote | None = None


class ScreenerBatchResponse(BaseModel):
    batch: int
    has_next: bool
    underlyings: list[UnderlyingChainBatch] = Field(default_factory=list)
    cache_hit: bool = False


class SetupEvaluateRequest(BaseModel):
    underlying: str
    underlying_exchange: str = "NSE"
    ce_symbol: str
    pe_symbol: str
    option_exchange: str = "NFO"
    lot_size: int
    entry_time_ist: str | None = None


class IndicatorSnapshot(BaseModel):
    ts: str
    open: float
    high: float
    low: float
    close: float
    prev_low: float
    prev_high: float
    vwap: float
    ema9: float
    ema21: float
    ext_pct: float
    vol_ratio: float | None = None
    day_low: float | None = None
    bounce_pct: float | None = None
    bullish_candle: bool = False
    bearish_candle: bool = False


class GateCondition(BaseModel):
    name: str
    passed: bool
    detail: str


class OrderTicket(BaseModel):
    symbol: str
    side: Literal["CE", "PE"]
    qty: int
    entry_ref: float
    stop_loss: float
    risk_per_unit: float
    max_risk_inr: float
    target_1r: float
    target_2r: float
    sl_rule: str


class SetupEvaluateResponse(BaseModel):
    direction_lock: Literal["CE", "PE", "NONE"]
    blocked_side: Literal["CE", "PE", "BOTH"]
    lock_reason: str
    spot_indicators: IndicatorSnapshot | None = None
    ce_indicators: IndicatorSnapshot | None = None
    pe_indicators: IndicatorSnapshot | None = None
    gate_passed: bool = False
    conditions: list[GateCondition] = Field(default_factory=list)
    ticket: OrderTicket | None = None


class LateEntryRequest(BaseModel):
    symbol: str
    trigger_price: float
    current_ltp: float
    structural_sl: float
    lot_size: int
    target_2r: float
    ema9: float | None = None
    latest_higher_low: float | None = None


class LateEntryResponse(BaseModel):
    late_entry_sl: float
    risk_per_unit: float
    max_risk_inr: float
    lot_cost: float = 0.0
    affordable_10k: bool = True
    sl_distance_pct: float
    reward_to_2r: float
    reward_risk_ratio: float
    verdict: Literal["ACCEPTABLE", "SKIP_POOR_RR", "OVER_BUDGET_10K", "INVALID_SL"]
    reason: str


LifecycleState = Literal[
    "NO_SETUP",
    "TREND_ALIGNED",
    "WAITING_FOR_ENTRY",
    "ENTRY_TRIGGERED",
    "RUNNING_VIRTUAL",
    "RUNNING_PROFIT",
    "SL_HIT",
]


class VirtualLifecycle(BaseModel):
    state: LifecycleState
    trigger_ts: str | None = None
    trigger_price: float | None = None
    current_ltp: float | None = None
    stop_loss: float | None = None
    target_1r: float | None = None
    target_2r: float | None = None
    r_multiple: float | None = None
    virtual_pnl_inr: float | None = None
    summary: str = ""


class EntryPlanOption(BaseModel):
    plan_type: Literal["PULLBACK_REJECTION", "BREAKOUT_CONTINUATION"]
    label: str
    entry_ref: float
    stop_loss: float
    risk_per_unit: float
    max_risk_inr: float
    target_1r: float
    target_2r: float
    note: str


class DualEntryPlan(BaseModel):
    pullback_plan: EntryPlanOption | None = None
    continuation_plan: EntryPlanOption | None = None


class StrategyScorecard(BaseModel):
    symbol: str
    side: Literal["CE", "PE"]
    ltp: float | None = None
    vwap: float | None = None
    ema9: float | None = None
    ema21: float | None = None
    vol_ratio: float | None = None
    ext_pct: float | None = None
    spot_ltp: float | None = None
    spot_vwap: float | None = None
    spot_ema9: float | None = None
    spot_ema21: float | None = None


class SetupInspectResponse(BaseModel):
    query: str
    underlying: str
    underlying_exchange: str
    option_exchange: str
    expiry: str
    dte: int
    lot_size: int
    strike: float
    side: Literal["CE", "PE"]
    ce_symbol: str
    pe_symbol: str
    selected_symbol: str
    scorecard: StrategyScorecard
    lifecycle: VirtualLifecycle
    dual_plan: DualEntryPlan
    evaluation: SetupEvaluateResponse


class ShadowReplayRequest(BaseModel):
    underlying: str
    ce_symbol: str
    pe_symbol: str
    lot_size: int
    spot_bars: list[dict[str, Any]]
    ce_bars: list[dict[str, Any]]
    pe_bars: list[dict[str, Any]]
    underlying_exchange: str = "NSE_INDEX"
    option_exchange: str = "NFO"


class ShadowReplayEvent(BaseModel):
    bar_ts: str
    direction_lock: Literal["CE", "PE", "NONE"]
    gate_passed: bool
    entry_ref: float | None = None
    stop_loss: float | None = None
    reason: str


class ShadowReplayResponse(BaseModel):
    events: list[ShadowReplayEvent] = Field(default_factory=list)
    total_bars: int = 0
    triggered_count: int = 0
