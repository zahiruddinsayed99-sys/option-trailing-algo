export interface HealthResponse {
  status: string;
  mode: string;
  symbol_master_available: boolean;
  rate_limited: boolean;
}

export interface IndexRegimeStatus {
  symbol: string;
  spot: number | null;
  expiry: string | null;
  dte: number | null;
  lot_size: number | null;
  blocked: boolean;
  eligible: boolean;
  reason: string;
}

export interface RankedStockSpot {
  symbol: string;
  exchange: string;
  ltp: number;
  prev_close: number | null;
  day_change_pct: number;
  abs_change_pct: number;
}

export interface RegimeResponse {
  timestamp_ist: string;
  vix: number | null;
  vix_regime: 'LOW_VOL_LE_16' | 'HIGH_VOL_GT_16' | 'UNKNOWN';
  routing_mode: 'INDEX_AND_STOCKS' | 'STOCKS_ONLY' | 'STOCKS_PRIORITY_INDEX_IF_LE_10K';
  indices: IndexRegimeStatus[];
  ranked_stocks: RankedStockSpot[];
  total_stock_batches: number;
  cache_hit: boolean;
}

export interface StrikeContractQuote {
  symbol: string;
  side: 'CE' | 'PE';
  strike: number;
  ltp: number | null;
  day_low: number | null;
  bid: number | null;
  ask: number | null;
  volume: number | null;
  lot_cost: number | null;
  otm_pct: number | null;
  spread_pct: number | null;
  spread_abs: number | null;
  tier_6k: boolean;
  tier_8k: boolean;
  tier_10k: boolean;
  liquid: boolean;
  reject_reason: string | null;
}

export interface StrikeRow {
  strike: number;
  is_atm: boolean;
  ce: StrikeContractQuote | null;
  pe: StrikeContractQuote | null;
}

export interface UnderlyingChainBatch {
  underlying: string;
  exchange: string;
  spot: number;
  atm_strike: number;
  expiry: string;
  dte: number;
  lot_size: number;
  strike_step: number;
  selected_tier: number | null;
  rows: StrikeRow[];
  best_ce: StrikeContractQuote | null;
  best_pe: StrikeContractQuote | null;
}

export interface ScreenerBatchResponse {
  batch: number;
  has_next: boolean;
  underlyings: UnderlyingChainBatch[];
  cache_hit: boolean;
}

export interface IndicatorSnapshot {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  prev_low: number;
  prev_high: number;
  vwap: number;
  ema9: number;
  ema21: number;
  ext_pct: number;
  vol_ratio: number | null;
  day_low: number | null;
  bounce_pct: number | null;
  bullish_candle: boolean;
  bearish_candle: boolean;
}

export interface GateCondition {
  name: string;
  passed: boolean;
  detail: string;
}

export interface OrderTicket {
  symbol: string;
  side: 'CE' | 'PE';
  qty: number;
  entry_ref: number;
  stop_loss: number;
  risk_per_unit: number;
  max_risk_inr: number;
  target_1r: number;
  target_2r: number;
  sl_rule: string;
}

export interface SetupEvaluateResponse {
  direction_lock: 'CE' | 'PE' | 'NONE';
  blocked_side: 'CE' | 'PE' | 'BOTH';
  lock_reason: string;
  spot_indicators: IndicatorSnapshot | null;
  ce_indicators: IndicatorSnapshot | null;
  pe_indicators: IndicatorSnapshot | null;
  gate_passed: boolean;
  conditions: GateCondition[];
  ticket: OrderTicket | null;
}

export type LifecycleState =
  | 'NO_SETUP'
  | 'TREND_ALIGNED'
  | 'WAITING_FOR_ENTRY'
  | 'ENTRY_TRIGGERED'
  | 'RUNNING_VIRTUAL'
  | 'RUNNING_PROFIT'
  | 'SL_HIT';

export interface VirtualLifecycle {
  state: LifecycleState;
  trigger_ts: string | null;
  trigger_price: number | null;
  current_ltp: number | null;
  stop_loss: number | null;
  target_1r: number | null;
  target_2r: number | null;
  r_multiple: number | null;
  virtual_pnl_inr: number | null;
  summary: string;
}

export interface EntryPlanOption {
  plan_type: 'PULLBACK_REJECTION' | 'BREAKOUT_CONTINUATION';
  label: string;
  entry_ref: number;
  stop_loss: number;
  risk_per_unit: number;
  max_risk_inr: number;
  target_1r: number;
  target_2r: number;
  note: string;
}

export interface DualEntryPlan {
  pullback_plan: EntryPlanOption | null;
  continuation_plan: EntryPlanOption | null;
}

export interface StrategyScorecard {
  symbol: string;
  side: 'CE' | 'PE';
  ltp: number | null;
  vwap: number | null;
  ema9: number | null;
  ema21: number | null;
  vol_ratio: number | null;
  ext_pct: number | null;
  spot_ltp: number | null;
  spot_vwap: number | null;
  spot_ema9: number | null;
  spot_ema21: number | null;
}

export interface SetupInspectResponse {
  query: string;
  underlying: string;
  underlying_exchange: string;
  option_exchange: string;
  expiry: string;
  dte: number;
  lot_size: number;
  strike: number;
  side: 'CE' | 'PE';
  ce_symbol: string;
  pe_symbol: string;
  selected_symbol: string;
  scorecard: StrategyScorecard;
  lifecycle: VirtualLifecycle;
  dual_plan: DualEntryPlan;
  evaluation: SetupEvaluateResponse;
}

export interface LateEntryResponse {
  late_entry_sl: number;
  risk_per_unit: number;
  max_risk_inr: number;
  lot_cost: number;
  affordable_10k: boolean;
  sl_distance_pct: number;
  reward_to_2r: number;
  reward_risk_ratio: number;
  verdict: 'ACCEPTABLE' | 'SKIP_POOR_RR' | 'OVER_BUDGET_10K' | 'INVALID_SL';
  reason: string;
}
