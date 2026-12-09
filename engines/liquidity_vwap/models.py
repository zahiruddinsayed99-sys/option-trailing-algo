from dataclasses import dataclass, field
from datetime import datetime, time
from enum import Enum
import os
import sys
from typing import Dict, List, Optional

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import config as root_config


class EngineState(str, Enum):
    IDLE = "IDLE"
    PRE_MARKET_LEVELS_SET = "PRE_MARKET_LEVELS_SET"
    OPENING_COOLDOWN = "OPENING_COOLDOWN"
    SCANNING_LIQUIDITY = "SCANNING_LIQUIDITY"
    SWEEP_DETECTED = "SWEEP_DETECTED"
    AWAITING_1M_CONFIRMATION = "AWAITING_1M_CONFIRMATION"
    IN_POSITION = "IN_POSITION"
    BREAKEVEN_ARMED = "BREAKEVEN_ARMED"
    EXIT_SUBMISSION_UNKNOWN = "EXIT_SUBMISSION_UNKNOWN"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    DAILY_HALT = "DAILY_HALT"


class LiquidityType(str, Enum):
    PDH = "PDH"
    PDL = "PDL"
    FRESH_SWING_HIGH = "FRESH_SWING_HIGH"
    FRESH_SWING_LOW = "FRESH_SWING_LOW"


@dataclass
class EngineConfig:
    """Configuration for the 1-Lot Liquidity Sweep + VWAP engine wired to repo root config.py."""

    # OpenAlgo / Broker Connection
    openalgo_host: str = field(
        default_factory=lambda: getattr(root_config, "OPENALGO_HOST", "http://127.0.0.1:5000")
    )
    openalgo_api_key: str = field(
        default_factory=lambda: getattr(root_config, "OPENALGO_API_KEY", "YOUR_OPENALGO_API_KEY_HERE")
    )
    strategy_name: str = "Liquidity_VWAP_1Lot_V1"
    paper_mode: bool = field(
        default_factory=lambda: bool(getattr(root_config, "LIQUIDITY_VWAP_PAPER_MODE", True))
    )

    # Index & Contract Guardrails (>= 2 DTE rotation)
    supported_indices: List[str] = field(
        default_factory=lambda: [
            getattr(root_config, "PRIMARY_INDEX", "SENSEX"),
            getattr(root_config, "FALLBACK_INDEX", "NIFTY"),
        ]
    )
    min_dte: int = field(default_factory=lambda: int(getattr(root_config, "MIN_DTE", 2)))
    auto_index_rotation: bool = field(
        default_factory=lambda: bool(getattr(root_config, "AUTO_INDEX_ROTATION", True))
    )
    lot_sizes: Dict[str, int] = field(default_factory=lambda: {"NIFTY": 65, "SENSEX": 20})
    lots_per_trade: int = 1
    strike_step: Dict[str, int] = field(default_factory=lambda: {"NIFTY": 50, "SENSEX": 100})

    # IST Operating Windows
    pre_market_start: time = time(9, 0)
    market_open: time = time(9, 15)
    morning_window_start: time = time(9, 30)
    morning_window_end: time = time(11, 30)
    midday_marking_end: time = time(13, 30)
    afternoon_window_end: time = time(14, 45)
    hard_squareoff_time: time = time(15, 10)

    # Liquidity & Sweep Detection Parameters
    fractal_lookback_n: int = 5
    sweep_min_points: Dict[str, float] = field(
        default_factory=lambda: {"NIFTY": 5.0, "SENSEX": 15.0}
    )
    sweep_max_points: Dict[str, float] = field(
        default_factory=lambda: {"NIFTY": 45.0, "SENSEX": 130.0}
    )
    sweep_expiry_candles: int = 5
    sweep_expiry_extended_candles: int = 7
    sweep_penetration_pct_threshold: float = 0.0005  # 0.05% penetration extends reclaim to 6-7 bars
    sl_wick_buffer_points: Dict[str, float] = field(
        default_factory=lambda: {"NIFTY": 3.0, "SENSEX": 10.0}
    )

    # Risk Management, Capital Band & Trailing
    min_capital_per_lot: float = field(
        default_factory=lambda: float(getattr(root_config, "MIN_CAPITAL_PER_LOT", 4000.0))
    )
    max_capital_per_lot: float = field(
        default_factory=lambda: float(getattr(root_config, "MAX_CAPITAL_PER_LOT", 5500.0))
    )
    daily_max_loss: float = field(
        default_factory=lambda: float(getattr(root_config, "OPTIONS_DAILY_MAX_LOSS", -1200.0))
    )
    breakeven_trigger_r: float = 1.5
    target_r: float = 3.0
    max_daily_full_sls: int = 2
    max_daily_trades: int = 3
    quote_cooldown_sec: float = 1.5
    max_chase_pct: float = 0.25
    exit_fallback_quote_max_age_sec: float = 3.0
    max_spot_outage_sec: float = 180.0
    quote_freshness_max_age_sec: float = 15.0
    quote_future_skew_max_sec: float = 5.0
    require_quote_timestamp_for_entry: bool = False
    estimated_charges_per_trade: float = field(
        default_factory=lambda: float(getattr(root_config, "ESTIMATED_CHARGES_PER_TRADE", 55.0))
    )
    mss_displacement_pct: float = 0.0005
    enable_1330_mss_pruning: bool = True
    state_path: str = field(
        default_factory=lambda: os.path.join(REPO_ROOT, "logs", "liquidity_vwap_state.json")
    )
    telemetry_log_path: str = field(
        default_factory=lambda: os.path.join(REPO_ROOT, "logs", "liquidity_vwap_telemetry.jsonl")
    )
    telemetry_mode_tag: str = "PAPER"


@dataclass
class Candle:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @property
    def is_green(self) -> bool:
        return self.close > self.open

    @property
    def is_red(self) -> bool:
        return self.close < self.open


@dataclass
class LiquidityLevel:
    level_id: str
    liq_type: LiquidityType
    price: float
    created_at: datetime
    is_high: bool          # True for PDH / Fresh Swing High, False for PDL / Fresh Swing Low
    swept: bool = False
    used: bool = False     # Single-fire guard: once traded/invalidated, never re-trigger
    mss_invalidated: bool = False


@dataclass
class ActiveSweep:
    level: LiquidityLevel
    sweep_candle_time: datetime
    sweep_extreme: float   # Highest wick for high sweep, lowest wick for low sweep
    candles_elapsed: int = 0
    session_window: str = ""  # "MORNING" or "AFTERNOON"


@dataclass
class Position:
    trade_id: str
    index_name: str
    option_symbol: str
    option_type: str       # "CE" or "PE"
    qty: int
    entry_time: datetime
    option_entry: float
    option_sl: float
    option_target: float
    index_stop_level: float
    risk_per_unit: float
    liq_type: LiquidityType
    breakeven_armed: bool = False
    exit_time: Optional[datetime] = None
    option_exit: Optional[float] = None
    exit_reason: Optional[str] = None
    realized_pnl: float = 0.0
    orderid: str = ""
    side: str = "LONG"     # "LONG" (>0 signed broker qty) or "SHORT" (<0 signed broker qty)
    original_qty: int = 0
    realized_gross_accrued: float = 0.0
    exited_qty_accrued: int = 0
    accounted_exit_fills: Dict[str, int] = field(default_factory=dict)
    gross_pnl: float = 0.0
    charges: float = 0.0
    mfe_r: float = 0.0
    mae_r: float = 0.0
    exit_verification_pending: bool = False
    exit_submission_unknown: bool = False
    exit_orderid: str = ""
