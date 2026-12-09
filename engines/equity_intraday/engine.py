"""NSE Cash Equity Liquidity Sweep V2.1 Engine (Paper / Analyze Mode ONLY)."""

from __future__ import annotations

import csv
import datetime
import json
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from broker_adapter import BrokerAdapter
import config
from engines.common.feed_health import (
    EQUITY_FEED_DEAD_TIMEOUT_SEC,
    EQUITY_FEED_STALE_THRESHOLD_SEC,
    FEED_DEAD,
    FEED_DEAD_TIMEOUT_SEC,
    FEED_LIVE,
    FEED_RECOVERING,
    FEED_RECOVERY_COOLDOWN_SEC,
    FEED_STALE,
    FEED_STALE_THRESHOLD_SEC,
    EquityFeedHealthMachine,
    FeedHealthMachine,
    _verify_protective_exit,
    inspect_broker_exposure,
    reconcile_exit_before_submit,
)
from engines.common.lifecycle import (
    EnginePhase,
    EngineSubstate,
    TelemetryWriter,
    recover_daily_stats_from_telemetry,
)
from engines.equity_intraday.levels import (
    Candle3m,
    EquityLevel,
    LevelType,
    MarketRegimePublisher,
    SymbolLevelEngine,
)
from engines.equity_intraday.screener import (
    load_equity_pdh_pdl_cache,
    select_trending_sensex_stocks,
)

IST = ZoneInfo("Asia/Kolkata")
MIN_FREEZE_BOX_BARS = 10
CANDLE_SEC = 180
CHASE_GUARD_LONG = 1.015
CHASE_GUARD_SHORT = 0.985
MAX_STRUCTURAL_STOP_PCT = 0.008
MAX_SPREAD_PCT = 0.10
VOLUME_SURGE_MULTIPLIER = 1.2
VOLUME_SMA_PERIOD = 20
MAX_QUOTE_FAILURES = 10

STRATEGY_NAME = "Equity_Liquidity_Sweep_V2_1"
ENGINE_NAME = "equity_sweep_v2_1"
LOG_FILE = os.path.join(REPO_ROOT, "equity_paper_trades_log.csv")
EXPECTED_HEADER = [
    "Timestamp",
    "Symbol",
    "Direction",
    "Qty",
    "Entry_Price",
    "Exit_Price",
    "Stop_Loss",
    "Highest_Stage",
    "Exit_Reason",
    "Gross_PnL",
    "Net_PnL",
    "Cumulative_Daily_PnL",
]


def _parse_hhmm(hhmm_str, default_time):
    try:
        h, m = map(int, str(hhmm_str).strip().split(":"))
        return datetime.time(h, m)
    except Exception:
        return default_time


def _now_ist() -> datetime.datetime:
    return datetime.datetime.now(IST)


def round_to_tick(price: float, tick_size: float = 0.05) -> float:
    px = float(price or 0.0)
    if px <= 0.0:
        return 0.0
    return round(round(px / tick_size) * tick_size, 2)


def _parse_candle_ts_ist(ts_val):
    if ts_val is None or ts_val == "":
        return None
    if isinstance(ts_val, datetime.datetime):
        return ts_val.replace(tzinfo=IST) if ts_val.tzinfo is None else ts_val.astimezone(IST)
    if isinstance(ts_val, (int, float)):
        try:
            return datetime.datetime.fromtimestamp(float(ts_val), tz=IST)
        except Exception:
            return None
    s = str(ts_val).strip()
    if not s:
        return None
    try:
        iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.datetime.fromisoformat(iso_s)
        return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
        try:
            return datetime.datetime.strptime(s[:19], fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _floor_3m_ist(dt: datetime.datetime) -> datetime.datetime:
    dt_ist = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
    floored_min = (dt_ist.minute // 3) * 3
    return dt_ist.replace(minute=floored_min, second=0, microsecond=0)


def current_candle_bucket(now_ist=None):
    now = now_ist if now_ist is not None else _now_ist()
    return (now.hour * 3600 + now.minute * 60 + now.second) // CANDLE_SEC


def init_csv():
    """Ensures 12-column schema compliance and loads today's realized P&L/trades on restart."""
    needs_header = True
    if os.path.isfile(LOG_FILE):
        try:
            with open(LOG_FILE, mode="r", newline="") as f:
                first_line = f.readline().strip()
                if first_line == ",".join(EXPECTED_HEADER):
                    needs_header = False
                else:
                    backup_file = f"{LOG_FILE}.legacy.{int(time.time())}.bak"
                    print(f"[CSV NOTICE] Legacy header detected. Archiving old log to {backup_file}")
                    os.rename(LOG_FILE, backup_file)
        except Exception as e:
            print(f"[CSV WARNING] Could not inspect {LOG_FILE}: {e}")

    if needs_header:
        with open(LOG_FILE, mode="w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(EXPECTED_HEADER)
            f.flush()
            os.fsync(f.fileno())

    today_prefix = _now_ist().date().strftime("%Y-%m-%d")
    recovered_pnl = 0.0
    recovered_trades = 0
    try:
        with open(LOG_FILE, mode="r", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                ts = str(row.get("Timestamp", ""))
                if ts.startswith(today_prefix):
                    recovered_trades += 1
                    recovered_pnl += float(row.get("Net_PnL", 0) or 0)
    except Exception:
        pass
    return round(recovered_pnl, 2), recovered_trades


def log_trade(row):
    """Atomic CSV append with retry protection against file locks."""
    for _ in range(3):
        try:
            with open(LOG_FILE, mode="a", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(row)
                f.flush()
                os.fsync(f.fileno())
            return
        except PermissionError:
            time.sleep(1.0)
    print(f"[CRITICAL CSV ERROR] Failed to write trade row after 3 attempts: {row}")


def compute_ema(closes, period=9):
    if not closes:
        return 0.0
    k = 2.0 / (period + 1)
    ema = closes[0]
    for c in closes[1:]:
        ema = (c * k) + (ema * (1.0 - k))
    return ema


def check_volume_surge(candles, current_vol, multiplier=VOLUME_SURGE_MULTIPLIER, period=VOLUME_SMA_PERIOD):
    """Checks if candle volume >= multiplier * rolling N-bar Volume SMA."""
    if not candles:
        return False
    prior = candles[-int(period):]
    avg_vol = sum(float(c.get("volume", 0.0) or 0.0) for c in prior) / len(prior) if prior else 0.0
    if avg_vol <= 0:
        return False
    return float(current_vol) >= (float(multiplier) * avg_vol)


def evaluate_breakout_signal(
    c_close: float,
    base_high: float,
    base_low: float,
    session_vwap: float,
    c_volume: float,
    prior_candles: list,
    chase_long: float = CHASE_GUARD_LONG,
    chase_short: float = CHASE_GUARD_SHORT,
    vol_mult: float = VOLUME_SURGE_MULTIPLIER,
    vol_period: int = VOLUME_SMA_PERIOD,
):
    """Legacy V1 helper retained for regression test compatibility."""
    if base_high is None or base_low is None or session_vwap <= 0:
        return None
    if not check_volume_surge(prior_candles, c_volume, multiplier=vol_mult, period=vol_period):
        return None
    if c_close > base_high and c_close > session_vwap and c_close <= (base_high * chase_long):
        return "LONG"
    if c_close < base_low and c_close < session_vwap and c_close >= (base_low * chase_short):
        return "SHORT"
    return None


class FreezeBoxManager:
    """Legacy Freeze Box manager retained for WS-1 test compatibility."""

    def __init__(
        self,
        symbol: str,
        observe_start: datetime.time = datetime.time(10, 15, 0),
        window_start: datetime.time = datetime.time(11, 0, 0),
        min_bars: int = MIN_FREEZE_BOX_BARS,
    ):
        self.symbol = symbol
        self.observe_start = observe_start
        self.window_start = window_start
        self.min_bars = int(min_bars)
        self.base_high = None
        self.base_low = None
        self.locked = False
        self.blocked = False
        self.block_reason = None
        self.seen_candle_ts = set()
        self.freeze_candle_ts = set()

    def lock(self, reason: str = "11:00:00_IST") -> bool:
        if self.locked:
            return not self.blocked
        self.locked = True
        bar_count = len(self.freeze_candle_ts)
        has_bounds = (
            self.base_high is not None
            and self.base_low is not None
            and self.base_high > 0
            and self.base_low > 0
            and self.base_high >= self.base_low
        )
        if not has_bounds or bar_count < self.min_bars:
            self.blocked = True
            self.block_reason = (
                f"Insufficient Freeze Box history ({bar_count}/{self.min_bars} bars in "
                f"[{self.observe_start.strftime('%H:%M:%S')}, {self.window_start.strftime('%H:%M:%S')}) IST) [{reason}]"
            )
            print(f"\n[FREEZE BOX BLOCKED | {self.symbol}] {self.block_reason} — entries blocked.")
            return False
        self.blocked = False
        self.block_reason = None
        print(
            f"\n[FREEZE BOX LOCKED | {self.symbol}] Base [{self.base_low:.2f} - {self.base_high:.2f}] "
            f"locked from {bar_count} finalized 3m bars ({reason})."
        )
        return True

    def process_candle(self, candle: dict, allow_auto_lock: bool = True) -> str:
        candle_ts = _parse_candle_ts_ist(candle.get("timestamp"))
        if candle_ts is None:
            return "INVALID"
        if candle_ts in self.seen_candle_ts:
            return "DUPLICATE"
        h = float(candle.get("high", 0.0) or 0.0)
        l = float(candle.get("low", 0.0) or 0.0)
        if h <= 0 or l <= 0 or h < l:
            return "INVALID"
        self.seen_candle_ts.add(candle_ts)
        c_time = candle_ts.time()
        if self.locked:
            return "IGNORED_LOCKED" if c_time < self.window_start else "POST_LOCK"
        if self.observe_start <= c_time < self.window_start:
            self.base_high = h if self.base_high is None else max(self.base_high, h)
            self.base_low = l if self.base_low is None else min(self.base_low, l)
            self.freeze_candle_ts.add(candle_ts)
            return "ADDED_TO_BOX"
        if c_time >= self.window_start:
            if allow_auto_lock:
                self.lock(reason="11:00:00_IST_BOUNDARY")
            return "POST_LOCK"
        return "PRE_BOX"

    def reconstruct_from_history(self, hist_candles: list, now_ist=None, simulation_mode: bool = False) -> list:
        ref_ist = now_ist if now_ist is not None else _now_ist()
        ref_ist = ref_ist.replace(tzinfo=IST) if ref_ist.tzinfo is None else ref_ist.astimezone(IST)
        parsed_bars = []
        seen_hist = set()
        for c in hist_candles or []:
            c_ts = _parse_candle_ts_ist(c.get("timestamp"))
            if c_ts is None or c_ts.date() != ref_ist.date() or c_ts in seen_hist:
                continue
            seen_hist.add(c_ts)
            parsed_bars.append((c_ts, c))
        parsed_bars.sort(key=lambda item: item[0])
        dedup_candles = []
        for c_ts, c in parsed_bars:
            c_copy = dict(c)
            c_copy["timestamp"] = c_ts.strftime("%Y-%m-%d %H:%M:%S")
            self.process_candle(c_copy, allow_auto_lock=False)
            dedup_candles.append(c_copy)
        if ref_ist.time() >= self.window_start or simulation_mode:
            self.lock(reason="SIMULATION_INIT" if simulation_mode else "POST_1100_RESTART")
        return dedup_candles

    def can_trade(self) -> bool:
        return self.locked and not self.blocked and self.base_high is not None and self.base_low is not None


def hydrate_symbol_history(broker, sym, exchange, now_ist=None, freeze_box=None, simulation_mode=False):
    """Legacy V1.0 Freeze Box hydration retained for WS-1 regression test compatibility."""
    hist_candles = broker.fetch_intraday_history(sym, exchange, interval="3m")
    obs_t = datetime.time(10, 15)
    win_t = datetime.time(11, 0)

    fb = freeze_box or FreezeBoxManager(symbol=sym, observe_start=obs_t, window_start=win_t)
    dedup_candles = fb.reconstruct_from_history(hist_candles, now_ist=now_ist, simulation_mode=simulation_mode)

    sum_pv = 0.0
    sum_vol = 0.0
    for c in dedup_candles:
        typ_px = (c["high"] + c["low"] + c["close"]) / 3.0
        vol = c.get("volume", 0.0)
        sum_pv += typ_px * vol
        sum_vol += vol
    session_vwap = round(sum_pv / sum_vol, 2) if sum_vol > 0 else (dedup_candles[-1]["close"] if dedup_candles else 0.0)
    return dedup_candles, sum_pv, sum_vol, session_vwap, fb.base_high, fb.base_low, fb


# --- V2.1 Pure Gate & Execution Helpers ---


def assert_paper_or_analyze_mode(broker: Any) -> str:
    """Enforces Phase 1 Paper / Analyze Mode ONLY (MODE != LIVE)."""
    cfg_mode = str(getattr(config, "MODE", "OPENALGO")).strip().upper()
    if cfg_mode == "LIVE":
        raise RuntimeError("Phase 1 Equity Liquidity Sweep V2.1 is blocked in LIVE mode (MODE != LIVE).")

    broker_mode = str(getattr(broker, "mode", cfg_mode)).strip().upper()
    if broker_mode == "SIMULATION" or cfg_mode == "SIMULATION":
        return "SIMULATION"

    client = getattr(broker, "client", None)
    if client is not None and hasattr(client, "analyzerstatus"):
        try:
            st = client.analyzerstatus()
            if isinstance(st, dict) and st.get("status") == "success":
                data = st.get("data", {}) if isinstance(st.get("data"), dict) else {}
                if "analyze_mode" in data and not bool(data["analyze_mode"]):
                    raise RuntimeError("OpenAlgo reports LIVE mode (analyze_mode=False); Phase 1 equity engine aborted.")
                if "mode" in data and str(data["mode"]).strip().lower() == "live":
                    raise RuntimeError("OpenAlgo reports LIVE mode; Phase 1 equity engine aborted.")
                return "ANALYZE"
        except RuntimeError:
            raise
        except Exception:
            pass

    if getattr(broker, "is_analyze_or_paper_mode", None) and broker.is_analyze_or_paper_mode(strategy=STRATEGY_NAME):
        return "PAPER"

    raise RuntimeError("Unable to verify Paper/Analyze mode; refusing live execution in Phase 1.")


def check_index_rs_gate(
    direction: str,
    stock_quote: Optional[dict],
    index_quote: Optional[dict],
    min_rs_pct: float = 0.0,
    index_live: bool = True,
) -> Tuple[bool, str, float]:
    """
    Index Relative Strength gate with SHORT inversion and stale-index fallback.
    LONG: stock_pct - index_pct >= min_rs_pct
    SHORT: index_pct - stock_pct >= min_rs_pct
    If index quote is missing/stale/non-live, falls back cleanly (neutral allow).
    """
    if not isinstance(stock_quote, dict):
        return False, "MISSING_STOCK_QUOTE", 0.0
    s_ltp = float(stock_quote.get("ltp", 0.0) or 0.0)
    s_prev = float(stock_quote.get("prev_close") or stock_quote.get("prevclose") or 0.0)
    if s_ltp <= 0.0 or s_prev <= 0.0:
        return True, "STOCK_PREV_CLOSE_UNAVAILABLE_FALLBACK", 0.0

    if (
        not index_live
        or not isinstance(index_quote, dict)
        or index_quote.get("stale_cache")
    ):
        return True, "INDEX_RS_STALE_FALLBACK", 0.0

    i_ltp = float(index_quote.get("ltp", 0.0) or 0.0)
    i_prev = float(index_quote.get("prev_close") or index_quote.get("prevclose") or 0.0)
    if i_ltp <= 0.0 or i_prev <= 0.0:
        return True, "INDEX_RS_STALE_FALLBACK", 0.0

    stock_pct = ((s_ltp - s_prev) / s_prev) * 100.0
    index_pct = ((i_ltp - i_prev) / i_prev) * 100.0
    dir_u = str(direction).strip().upper()
    signed_rs = (stock_pct - index_pct) if dir_u == "LONG" else (index_pct - stock_pct)

    if signed_rs < float(min_rs_pct):
        return False, f"INDEX_RS_REJECT({dir_u}:rs={signed_rs:+.2f}%<min={min_rs_pct:.2f}%)", round(signed_rs, 4)
    return True, f"OK(rs={signed_rs:+.2f}%)", round(signed_rs, 4)


def compute_structural_target(
    direction: str,
    planned_entry: float,
    active_levels: List[EquityLevel],
) -> Optional[float]:
    """
    Symmetrical structural target selection:
      LONG  -> min(opposing HIGH levels strictly above entry)
      SHORT -> max(opposing LOW levels strictly below entry)
    """
    dir_u = str(direction).strip().upper()
    if dir_u == "LONG":
        candidates = [
            lvl.price for lvl in active_levels
            if lvl.is_high and not lvl.used and lvl.price > planned_entry
        ]
        return min(candidates) if candidates else None
    candidates = [
        lvl.price for lvl in active_levels
        if not lvl.is_high and not lvl.used and lvl.price < planned_entry
    ]
    return max(candidates) if candidates else None


def compute_cost_adjusted_sizing(
    planned_entry: float,
    initial_sl: float,
    direction: str,
    daily_pnl: float,
    max_risk_per_trade: float = 400.0,
    max_notional: float = 25000.0,
    max_daily_loss: float = -800.0,
    cost_buffer_pct: float = 0.12,
) -> dict:
    """Computes cost-adjusted (0.12% buffer) position size and remaining daily-loss headroom."""
    dir_u = str(direction).strip().upper()
    risk_per_share = (planned_entry - initial_sl) if dir_u == "LONG" else (initial_sl - planned_entry)
    if planned_entry <= 0.0 or initial_sl <= 0.0 or risk_per_share <= 0.0:
        return {"ok": False, "reason": "INVALID_SL_DISTANCE", "qty": 0}

    cost_rate = float(cost_buffer_pct) / 100.0
    cost_per_share = planned_entry * cost_rate
    effective_risk_per_share = risk_per_share + cost_per_share

    # Positive daily P&L never expands daily loss cap beyond |max_daily_loss|
    remaining_headroom = max(0.0, abs(float(max_daily_loss)) + min(0.0, float(daily_pnl)))
    if remaining_headroom < effective_risk_per_share:
        return {
            "ok": False,
            "reason": f"RISK_HEADROOM_REJECT(rem=₹{remaining_headroom:.2f}<1sh=₹{effective_risk_per_share:.2f})",
            "qty": 0,
            "remaining_headroom": round(remaining_headroom, 2),
        }

    risk_budget = min(float(max_risk_per_trade), remaining_headroom)
    risk_qty = int(risk_budget // effective_risk_per_share)
    notional_qty = int(float(max_notional) // planned_entry)
    qty = min(risk_qty, notional_qty)
    if qty < 1:
        return {
            "ok": False,
            "reason": f"INSUFFICIENT_BUDGET(risk_q={risk_qty},notional_q={notional_qty})",
            "qty": 0,
            "remaining_headroom": round(remaining_headroom, 2),
        }

    planned_risk = round(qty * effective_risk_per_share, 2)
    if planned_risk > remaining_headroom + 1e-6:
        return {
            "ok": False,
            "reason": f"RISK_HEADROOM_REJECT(risk=₹{planned_risk:.2f}>rem=₹{remaining_headroom:.2f})",
            "qty": 0,
            "remaining_headroom": round(remaining_headroom, 2),
        }

    return {
        "ok": True,
        "qty": qty,
        "risk_per_share": round(risk_per_share, 4),
        "cost_per_share": round(cost_per_share, 4),
        "effective_risk_per_share": round(effective_risk_per_share, 4),
        "planned_risk": planned_risk,
        "planned_notional": round(qty * planned_entry, 2),
        "remaining_headroom": round(remaining_headroom, 2),
    }


class EquitySweepEngine:
    """V2.1 Institutional-Grade Cash Equity Liquidity Sweep Engine."""

    def __init__(
        self,
        broker: Any,
        watchlist: List[str],
        exchange: str = "NSE",
        index_symbol: str = "SENSEX",
        index_exchange: str = "BSE_INDEX",
        state_path: Optional[str] = None,
        regime_path: Optional[str] = None,
        telemetry_path: Optional[str] = None,
        pdh_pdl_cache_path: Optional[str] = None,
        simulation_clock: Optional[bool] = None,
    ):
        self.broker = broker
        self.mode_tag = assert_paper_or_analyze_mode(broker)
        self.watchlist = [str(s).strip().upper() for s in watchlist if str(s).strip()][:4]
        self.exchange = str(exchange).upper()
        self.index_symbol = str(index_symbol).upper()
        self.index_exchange = str(index_exchange).upper()
        self.simulation_clock = (self.mode_tag == "SIMULATION") if simulation_clock is None else bool(simulation_clock)

        self.state_path = state_path or getattr(
            config, "EQUITY_STATE_PATH", os.path.join(REPO_ROOT, "logs", "equity_sweep_state.json")
        )
        self.regime_path = regime_path or getattr(
            config, "MARKET_REGIME_STATE_PATH", os.path.join(REPO_ROOT, "logs", "market_regime_state.json")
        )
        self.telemetry_path = telemetry_path or getattr(
            config, "EQUITY_TELEMETRY_PATH", os.path.join(REPO_ROOT, "logs", "equity_sweep_telemetry.jsonl")
        )
        self.pdh_pdl_cache_path = pdh_pdl_cache_path or getattr(
            config, "EQUITY_PDH_PDL_CACHE_PATH", os.path.join(REPO_ROOT, "logs", "equity_pdh_pdl_cache.json")
        )

        # V2.1 Parameters from config.py
        self.or_start = _parse_hhmm(getattr(config, "EQUITY_OBSERVE_START", "09:15"), datetime.time(9, 15))
        self.window_start = _parse_hhmm(getattr(config, "EQUITY_WINDOW_START", "09:30"), datetime.time(9, 30))
        self.window_end = _parse_hhmm(getattr(config, "EQUITY_WINDOW_END", "14:45"), datetime.time(14, 45))
        self.hard_exit_time = _parse_hhmm(getattr(config, "EQUITY_HARD_EXIT", "15:10"), datetime.time(15, 10))

        self.max_trades = int(getattr(config, "EQUITY_MAX_TRADES_PER_DAY", 2))
        self.max_daily_loss = float(getattr(config, "EQUITY_MAX_DAILY_LOSS", -800.0))
        self.max_risk_per_trade = float(getattr(config, "EQUITY_MAX_RISK_PER_TRADE", 400.0))
        self.max_notional = float(getattr(config, "EQUITY_MAX_NOTIONAL", 25000.0))
        self.cost_buffer_pct = float(getattr(config, "EQUITY_COST_BUFFER_PCT", 0.12))
        self.max_spread_pct = float(getattr(config, "EQUITY_MAX_SPREAD_PCT", 0.10))
        self.sweep_min_pct = float(getattr(config, "EQUITY_SWEEP_MIN_PCT", 0.10))
        self.sweep_max_pct = float(getattr(config, "EQUITY_SWEEP_MAX_PCT", 0.60))
        self.mss_invalidate_pct = float(getattr(config, "EQUITY_MSS_INVALIDATE_PCT", 0.60))
        self.eq_cluster_pct = float(getattr(config, "EQUITY_EQ_CLUSTER_PCT", 0.05))
        self.level_cluster_pct = float(getattr(config, "EQUITY_LEVEL_CLUSTER_PCT", 0.08))
        self.vol_sma_mult = float(getattr(config, "EQUITY_VOL_SMA_MULT", 1.0))
        self.climactic_vol_mult = float(getattr(config, "EQUITY_CLIMACTIC_VOL_MULT", 2.5))
        self.min_rr = float(getattr(config, "EQUITY_MIN_RR", 1.5))
        self.limit_ttl_bars = int(getattr(config, "EQUITY_LIMIT_TTL_BARS", 2))
        self.min_rs_pct = float(getattr(config, "EQUITY_MIN_RS_PCT", 0.0))

        self.telemetry = TelemetryWriter(
            log_path=self.telemetry_path,
            engine=ENGINE_NAME,
            mode=self.mode_tag,
        )
        self.regime_publisher = MarketRegimePublisher(path=self.regime_path)
        self.feed_health = FeedHealthMachine(
            symbols=self.watchlist + [self.index_symbol],
            stale_threshold_sec=EQUITY_FEED_STALE_THRESHOLD_SEC,
            dead_timeout_sec=EQUITY_FEED_DEAD_TIMEOUT_SEC,
        )

        self.phase: EnginePhase = EnginePhase.PRE_MARKET_INIT
        self.substate: Optional[EngineSubstate] = None
        self.daily_pnl: float = 0.0
        self.trades_today: int = 0

        self.level_engines: Dict[str, SymbolLevelEngine] = {}
        self.candles_by_sym: Dict[str, List[dict]] = {}
        self.last_quotes: Dict[str, dict] = {}
        self.armed_setups: Dict[str, dict] = {}
        self.pending_limit: Optional[dict] = None
        self.active_position: Optional[dict] = None
        self.entry_blocked_unreconciled: bool = False
        self.exit_submission_unknown: bool = False
        self.reconcile_required_after_outage: bool = False
        self.startup_history_pending: bool = False
        self._hydrate_history_enabled: bool = False
        self._outage_reconcile_lock = threading.Lock()
        self._outage_reconcile_in_progress: bool = False
        self._pending_outage_sec: float = 0.0
        self._backfilled_outage_syms: set = set()
        self._saved_used_levels: Dict[str, List[str]] = {}
        self._last_reconcile_attempt_mono: float = -999.0
        self._reconcile_backoff_sec: float = 0.0
        self._last_reconcile_success_mono: float = -999.0
        self._last_reconcile_outage_sec: float = 0.0
        self._outage_coalesce_window_sec: float = 5.0
        self._history_pace_sec: float = 0.35
        self._restored_outage_reconcile: bool = False
        self._startup_api_error: bool = False
        self._last_failsafe_exit_mono: float = -999.0

        for sym in self.watchlist:
            self.level_engines[sym] = SymbolLevelEngine(
                symbol=sym,
                or_start=self.or_start,
                or_end=self.window_start,
                eq_cluster_pct=self.eq_cluster_pct,
                level_cluster_pct=self.level_cluster_pct,
                mss_invalidate_pct=self.mss_invalidate_pct,
                regime_publisher=self.regime_publisher,
            )
            self.candles_by_sym[sym] = []

    def _has_valid_opening_range(self, sym: str) -> bool:
        """Return True only when the symbol's ORH/ORL were built from at least one OR candle."""
        le = self.level_engines.get(sym)
        return bool(
            le is not None
            and le.orh is not None
            and le.orl is not None
            and int(getattr(le, "or_bar_count", 0) or 0) > 0
        )

    @property
    def has_unresolved_exposure(self) -> bool:
        return bool(
            self.active_position is not None
            or self.pending_limit is not None
            or self.exit_submission_unknown
        )

    def _emit(
        self,
        event: str,
        *,
        symbol: Optional[str] = None,
        direction: Optional[str] = None,
        reject_reason: Optional[str] = None,
        mfe_r: float = 0.0,
        mae_r: float = 0.0,
        pnl_net: float = 0.0,
        ts: Optional[datetime.datetime] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> dict:
        return self.telemetry.emit(
            state=self.phase,
            substate=self.substate,
            event=event,
            symbol=symbol,
            direction=direction,
            daily_pnl=self.daily_pnl,
            reject_reason=reject_reason,
            mfe_r=mfe_r,
            mae_r=mae_r,
            pnl_net=pnl_net,
            ts=ts,
            extra=extra,
        )

    def save_state(self, now_dt: Optional[datetime.datetime] = None) -> None:
        ref = now_dt or _now_ist()
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=IST)
        else:
            ref = ref.astimezone(IST)

        used_levels = {}
        mss_invalidated_levels = {}
        or_levels = {}
        for sym, le in self.level_engines.items():
            used_levels[sym] = sorted(lid for lid, lvl in le.levels.items() if lvl.used)
            mss_inv = sorted(
                set(getattr(le, "_mss_invalidated_levels", set()))
                | {lid for lid, lvl in le.levels.items() if getattr(lvl, "mss_invalidated", False)}
            )
            mss_invalidated_levels[sym] = mss_inv
            or_levels[sym] = {
                "orh": le.orh,
                "orl": le.orl,
                "or_locked": le.or_locked,
                "or_bar_count": le.or_bar_count,
            }

        payload = {
            "date": ref.date().strftime("%Y-%m-%d"),
            "updated_at": ref.isoformat(),
            "engine": ENGINE_NAME,
            "mode": self.mode_tag,
            "phase": self.phase.value,
            "substate": self.substate.value if self.substate else None,
            "daily_pnl": round(self.daily_pnl, 2),
            "trades_today": int(self.trades_today),
            "watchlist": self.watchlist,
            "pending_limit": self.pending_limit,
            "active_position": self.active_position,
            "used_levels": used_levels,
            "mss_invalidated_levels": mss_invalidated_levels,
            "or_levels": or_levels,
            "entry_blocked_unreconciled": bool(self.entry_blocked_unreconciled),
            "reconcile_required_after_outage": bool(self.reconcile_required_after_outage),
            "startup_history_pending": bool(self.startup_history_pending),
            "hydrate_history_enabled": bool(self._hydrate_history_enabled),
            "pending_outage_sec": round(float(self._pending_outage_sec or 0.0), 1),
            "backfilled_outage_syms": sorted(self._backfilled_outage_syms),
        }
        parent = os.path.dirname(self.state_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.state_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, self.state_path)

    def load_and_reconcile_state(self, now_dt: Optional[datetime.datetime] = None) -> None:
        """Restores state from logs/equity_sweep_state.json and reconciles with broker books."""
        ref = now_dt or _now_ist()
        today_str = ref.date().strftime("%Y-%m-%d")

        # Recover authoritative daily stats from CSV + JSONL telemetry
        csv_pnl, csv_trades = init_csv()
        tel_pnl, tel_trades = recover_daily_stats_from_telemetry(
            self.telemetry_path,
            ref.date(),
            engine=ENGINE_NAME,
            allowed_modes=(self.mode_tag,),
        )
        if tel_trades >= csv_trades:
            self.daily_pnl = tel_pnl
            self.trades_today = tel_trades
        else:
            self.daily_pnl = csv_pnl
            self.trades_today = csv_trades

        saved = {}
        if self.state_path and os.path.isfile(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and loaded.get("date") == today_str:
                    saved = loaded
            except Exception:
                saved = {}

        self._restored_outage_reconcile = False
        self._startup_api_error = False
        self.startup_history_pending = False
        self._saved_used_levels = {}
        if saved:
            if int(saved.get("trades_today", 0) or 0) > self.trades_today:
                self.trades_today = int(saved["trades_today"])
                self.daily_pnl = float(saved.get("daily_pnl", self.daily_pnl) or self.daily_pnl)
            for sym, used_ids in (saved.get("used_levels") or {}).items():
                le = self.level_engines.get(sym)
                if le and isinstance(used_ids, list):
                    self._saved_used_levels[sym] = [str(lid) for lid in used_ids]
                    for lid in used_ids:
                        le.mark_level_used(lid)
            for sym, inv_ids in (saved.get("mss_invalidated_levels") or {}).items():
                le = self.level_engines.get(sym)
                if le and isinstance(inv_ids, list) and hasattr(le, "mark_level_mss_invalidated"):
                    for lid in inv_ids:
                        le.mark_level_mss_invalidated(lid)
            if "hydrate_history_enabled" in saved:
                self._hydrate_history_enabled = bool(saved.get("hydrate_history_enabled", False))
            if (
                saved.get("reconcile_required_after_outage")
                or saved.get("entry_blocked_unreconciled")
                or saved.get("startup_history_pending")
            ):
                self._restored_outage_reconcile = True
                self.startup_history_pending = bool(saved.get("startup_history_pending", False))
                self.reconcile_required_after_outage = bool(
                    saved.get("reconcile_required_after_outage", False) or self.startup_history_pending
                )
                self.entry_blocked_unreconciled = True
                self._pending_outage_sec = max(
                    float(self._pending_outage_sec or 0.0),
                    float(saved.get("pending_outage_sec", 0.0) or 0.0),
                )
                bf_saved = saved.get("backfilled_outage_syms")
                if isinstance(bf_saved, list):
                    self._backfilled_outage_syms.update(str(s).strip().upper() for s in bf_saved if s)

        positions = self.broker.get_positions() if hasattr(self.broker, "get_positions") else None
        orders = self.broker.get_orderbook() if hasattr(self.broker, "get_orderbook") else None
        is_live_broker = (not self.simulation_clock) and getattr(self.broker, "mode", "").upper() != "SIMULATION"
        if is_live_broker and (not isinstance(positions, list) or not isinstance(orders, list)):
            self._startup_api_error = True
            self.entry_blocked_unreconciled = True
            self.reconcile_required_after_outage = True
            self._emit("STARTUP_RECONCILIATION_API_ERROR", reject_reason="broker_books_unavailable", ts=ref)
        elif not is_live_broker:
            self.entry_blocked_unreconciled = False
            self.reconcile_required_after_outage = False

        saved_pos = saved.get("active_position") if saved else None
        saved_pending = saved.get("pending_limit") if saved else None

        pos_map = {}
        if isinstance(positions, list):
            for p in positions:
                if str(p.get("exchange", self.exchange)).upper() == self.exchange and str(p.get("product", "MIS")).upper() == "MIS":
                    qty_val = int(p.get("quantity", 0) or 0)
                    if qty_val != 0:
                        pos_map[str(p.get("symbol", "")).upper()] = p

        # 1. Reconcile saved pending LIMIT order
        if isinstance(saved_pending, dict) and saved_pending.get("orderid"):
            oid = str(saved_pending["orderid"])
            sym = str(saved_pending["symbol"]).upper()
            matched_order = None
            if isinstance(orders, list):
                for o in orders:
                    if str(o.get("orderid", "")) == oid:
                        matched_order = o
                        break
            if matched_order:
                st = matched_order.get("order_status", "")
                filled_qty = int(matched_order.get("filled_quantity", 0) or 0)
                if st in ("complete", "completed", "filled", "executed", "traded") or (
                    st in ("cancelled", "canceled", "rejected") and filled_qty > 0
                ):
                    fill_px = float(matched_order.get("average_price") or saved_pending["limit_price"])
                    self._activate_position_from_fill(
                        symbol=sym,
                        direction=saved_pending["direction"],
                        qty=filled_qty or int(saved_pending["qty"]),
                        entry_price=fill_px,
                        initial_sl=float(saved_pending["initial_sl"]),
                        target_price=saved_pending.get("target_price"),
                        level_id=saved_pending.get("level_id", ""),
                        level_tier=int(saved_pending.get("level_tier", 1)),
                        orderid=oid,
                        ts=ref,
                    )
                elif st in ("open", "pending", "partial", "trigger pending"):
                    self.pending_limit = saved_pending
                    self.phase = EnginePhase.SETUP_ARMED
                    self.substate = EngineSubstate.PENDING_LIMIT
                    self._emit("RESTART_RECONCILED_PENDING_LIMIT", symbol=sym, direction=saved_pending["direction"], ts=ref)
            else:
                # Could not inspect orderbook (e.g. rate-limited) -> keep pending safely
                if orders is None:
                    self.pending_limit = saved_pending
                    self.phase = EnginePhase.SETUP_ARMED
                    self.substate = EngineSubstate.PENDING_LIMIT

        # 2. Reconcile saved active position
        if self.active_position is None and isinstance(saved_pos, dict) and saved_pos.get("symbol"):
            sym = str(saved_pos["symbol"]).upper()
            if isinstance(positions, list):
                broker_pos = pos_map.get(sym)
                if broker_pos and int(broker_pos.get("quantity", 0)) != 0:
                    restored = dict(saved_pos)
                    restored["qty"] = abs(int(broker_pos["quantity"]))
                    self.active_position = restored
                    self.phase = EnginePhase.IN_POSITION
                    self.substate = EngineSubstate(restored.get("substate", EngineSubstate.INITIAL_SL.value))
                    self._emit("RESTART_RECONCILED_POSITION", symbol=sym, direction=restored["direction"], ts=ref)
                else:
                    self._emit(
                        "RESTART_POSITION_CLOSED_EXTERNALLY",
                        symbol=sym,
                        direction=saved_pos.get("direction"),
                        ts=ref,
                    )
            else:
                self.active_position = dict(saved_pos)
                self.phase = EnginePhase.IN_POSITION
                self.substate = EngineSubstate(saved_pos.get("substate", EngineSubstate.INITIAL_SL.value))

        # 3. Reconcile orphan open MIS position on watchlist symbols
        if self.active_position is None and pos_map:
            for sym in self.watchlist:
                if sym in pos_map:
                    bp = pos_map[sym]
                    raw_qty = int(bp["quantity"])
                    dir_u = "LONG" if raw_qty > 0 else "SHORT"
                    avg_px = float(bp.get("average_price") or 0.0)
                    if avg_px > 0.0:
                        sl_px = round_to_tick(avg_px * (0.994 if dir_u == "LONG" else 1.006))
                        self._activate_position_from_fill(
                            symbol=sym,
                            direction=dir_u,
                            qty=abs(raw_qty),
                            entry_price=avg_px,
                            initial_sl=sl_px,
                            target_price=None,
                            level_id="ORPHAN_RECONCILED",
                            level_tier=1,
                            orderid="RECONCILED",
                            ts=ref,
                        )
                        self._emit("RESTART_ADOPTED_ORPHAN_POSITION", symbol=sym, direction=dir_u, ts=ref)
                    break

        self.save_state(now_dt=ref)

    def _is_broker_rate_limited(self) -> bool:
        return bool(getattr(self.broker, "is_rate_limited", None) and self.broker.is_rate_limited())

    def initialize_session(
        self,
        pdh_pdl_override: Optional[Dict[str, dict]] = None,
        now_dt: Optional[datetime.datetime] = None,
        hydrate_history: bool = True,
    ) -> bool:
        """PRE_MARKET_INIT: reconciles restart state, seeds PDH/PDL, subscribes WS, hydrates history."""
        ref = now_dt or _now_ist()
        self.phase = EnginePhase.PRE_MARKET_INIT
        self.load_and_reconcile_state(now_dt=ref)

        if self.trades_today >= self.max_trades or self.daily_pnl <= self.max_daily_loss:
            self.phase = EnginePhase.SESSION_HANDOVER
            self.substate = EngineSubstate.DAILY_HALT
            self._emit("DAILY_HALT_ON_INIT", reject_reason="DAILY_LIMIT_OR_LOSS_CAP", ts=ref)
            self.save_state(now_dt=ref)
            return False

        # Load PDH/PDL from override or disk cache (zero extra REST burst)
        pd_map = dict(pdh_pdl_override or {})
        if not pd_map:
            pd_map = load_equity_pdh_pdl_cache(ref.date(), cache_path=self.pdh_pdl_cache_path)
        for sym, le in self.level_engines.items():
            entry = pd_map.get(sym)
            if isinstance(entry, dict):
                pdh = float(entry.get("pdh", 0.0) or 0.0)
                pdl = float(entry.get("pdl", 0.0) or 0.0)
                if pdh > 0.0 and pdl > 0.0:
                    le.set_pdh_pdl(pdh, pdl, ts=ref)

        # Upfront mixed-exchange WebSocket batch subscription
        sub_tuples = [(sym, self.exchange) for sym in self.watchlist]
        if self.index_symbol and self.index_exchange:
            sub_tuples.append((self.index_symbol, self.index_exchange))
        if hasattr(self.broker, "subscribe_batch"):
            self.broker.subscribe_batch(sub_tuples)

        # Hydrate 3m candles if requested and not rate-limited
        self._hydrate_history_enabled = bool(hydrate_history)
        is_live_broker = (not self.simulation_clock) and getattr(self.broker, "mode", "").upper() != "SIMULATION"
        expect_bars_today = is_live_broker and ref.time() >= datetime.time(9, 20)
        history_ok = False
        if hydrate_history:
            if not self._is_broker_rate_limited():
                history_ok = True
                remaining_init = [
                    s
                    for s in self.watchlist
                    if (s not in self._backfilled_outage_syms)
                    or (self.startup_history_pending and not self._has_valid_opening_range(s) and len(self.candles_by_sym.get(s, [])) == 0)
                ]
                for idx_h, sym in enumerate(remaining_init):
                    if idx_h > 0 and is_live_broker and self._history_pace_sec > 0.0:
                        time.sleep(self._history_pace_sec)
                    if self._is_broker_rate_limited():
                        history_ok = False
                        break
                    try:
                        raw_bars = self.broker.fetch_intraday_history(sym, self.exchange, interval="3m")
                        if self._is_broker_rate_limited() or raw_bars is None or (expect_bars_today and len(raw_bars) == 0):
                            history_ok = False
                            break
                        self._replay_historical_bars(sym, raw_bars, ref)
                        self._backfilled_outage_syms.add(sym)
                    except Exception:
                        history_ok = False
                        break

        if hydrate_history and is_live_broker:
            or_ready = (ref.time() < self.window_start) or all(self._has_valid_opening_range(s) for s in self.watchlist)
            if history_ok and set(self.watchlist).issubset(self._backfilled_outage_syms) and or_ready:
                self.startup_history_pending = False
            else:
                self.startup_history_pending = True
                self.reconcile_required_after_outage = True
                self.entry_blocked_unreconciled = True
                defer_reason = (
                    "rate_limit_cooldown_active"
                    if self._is_broker_rate_limited()
                    else ("incomplete_opening_range" if history_ok and not or_ready else "history_hydration_incomplete")
                )
                self._emit("STARTUP_HISTORY_HYDRATION_DEFERRED", reject_reason=defer_reason, ts=ref)

        if self._restored_outage_reconcile or self._startup_api_error:
            if (not self._startup_api_error) and (not self.startup_history_pending) and (
                not is_live_broker
                or (hydrate_history and history_ok and set(self.watchlist).issubset(self._backfilled_outage_syms))
            ):
                self.reconcile_required_after_outage = False
                self.entry_blocked_unreconciled = False
                self._pending_outage_sec = 0.0
                self._backfilled_outage_syms.clear()
                self._reconcile_backoff_sec = 0.0
                self._restored_outage_reconcile = False
                self._emit("OUTAGE_RECONCILED_OK", ts=ref, extra={"via": "restart_recovery"})
            else:
                self.entry_blocked_unreconciled = True
                self.reconcile_required_after_outage = True
        elif not self.startup_history_pending:
            self._backfilled_outage_syms.clear()

        # Transition to appropriate operational phase if not already restoring an open position/order
        if self.active_position is None and self.pending_limit is None:
            if not self.simulation_clock and ref.time() < self.window_start:
                self.phase = EnginePhase.STRUCTURE_OBSERVE
            elif self.startup_history_pending:
                # Preserve unlocked/pending OR until delayed startup historical backfill finishes.
                self.phase = EnginePhase.HUNTING_SETUP
            else:
                for sym, le in self.level_engines.items():
                    if not le.or_locked and (self.simulation_clock or ref.time() >= self.window_start):
                        if self.simulation_clock or (not is_live_broker) or (not self._hydrate_history_enabled) or self._has_valid_opening_range(sym):
                            le.lock_opening_range(reason="INIT_BOUNDARY")
                        else:
                            self.startup_history_pending = True
                            self.reconcile_required_after_outage = True
                            self.entry_blocked_unreconciled = True
                self.phase = EnginePhase.HUNTING_SETUP

        self._emit("PRE_MARKET_INITIALIZED", ts=ref)
        self.save_state(now_dt=ref)
        return True

    def reconcile_after_outage(
        self,
        now_dt: Optional[datetime.datetime] = None,
        outage_sec: float = 0.0,
        now_mono: Optional[float] = None,
    ) -> bool:
        """Single-flight reconciliation of broker books and missing 3m history on recovery."""
        ref = now_dt or _now_ist()
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        with self._outage_reconcile_lock:
            if self._outage_reconcile_in_progress:
                return False
            self._outage_reconcile_in_progress = True
        try:
            eff_outage = max(float(outage_sec or 0.0), float(self._pending_outage_sec or 0.0))
            self._pending_outage_sec = eff_outage

            if self.simulation_clock or getattr(self.broker, "mode", "").upper() == "SIMULATION":
                self.feed_health.mark_reconciled()
                self.startup_history_pending = False
                self.reconcile_required_after_outage = False
                self.entry_blocked_unreconciled = False
                self._pending_outage_sec = 0.0
                self._backfilled_outage_syms.clear()
                self._reconcile_backoff_sec = 0.0
                self._last_reconcile_success_mono = now_m
                self._last_reconcile_outage_sec = eff_outage
                return True

            if self._is_broker_rate_limited():
                self.entry_blocked_unreconciled = True
                self.reconcile_required_after_outage = True
                self._emit("OUTAGE_RECONCILE_FAILED", reject_reason="rate_limit_cooldown_active", ts=ref)
                self.save_state(now_dt=ref)
                return False

            pos_status, _, _, all_positions = inspect_broker_exposure(self.broker)
            try:
                orders = self.broker.get_orderbook() if hasattr(self.broker, "get_orderbook") else None
            except Exception:
                orders = None

            if (
                pos_status == "API_ERROR"
                or not isinstance(all_positions, list)
                or not isinstance(orders, list)
                or self._is_broker_rate_limited()
            ):
                self.entry_blocked_unreconciled = True
                self.reconcile_required_after_outage = True
                self._emit("OUTAGE_RECONCILE_FAILED", reject_reason="broker_api_unavailable", ts=ref)
                self.save_state(now_dt=ref)
                return False

            if self.pending_limit is not None:
                self.check_pending_limit_order(ref, bar_closed=False)

            pos_map = {}
            for p in all_positions:
                if str(p.get("exchange", self.exchange)).upper() == self.exchange and str(p.get("product", "MIS")).upper() == "MIS":
                    q_val = int(float(p.get("quantity") or p.get("netqty") or p.get("net_quantity") or 0))
                    if q_val != 0:
                        pos_map[str(p.get("symbol", "")).upper()] = p

            if self.active_position is not None:
                sym = self.active_position["symbol"].upper()
                bp = pos_map.get(sym)
                if bp is None or int(bp.get("quantity", 0) or 0) == 0:
                    self._finalize_closed_via_reconcile(ref, reason="RECONCILED_EXTERNAL_CLOSE")
                else:
                    self.active_position["qty"] = abs(int(bp["quantity"]))
                    self.exit_submission_unknown = False
            elif pos_map:
                for sym in self.watchlist:
                    if sym in pos_map:
                        bp = pos_map[sym]
                        raw_qty = int(bp["quantity"])
                        dir_u = "LONG" if raw_qty > 0 else "SHORT"
                        avg_px = float(bp.get("average_price") or 0.0)
                        if avg_px > 0.0:
                            sl_px = round_to_tick(avg_px * (0.994 if dir_u == "LONG" else 1.006))
                            self._activate_position_from_fill(
                                symbol=sym,
                                direction=dir_u,
                                qty=abs(raw_qty),
                                entry_price=avg_px,
                                initial_sl=sl_px,
                                target_price=None,
                                level_id="OUTAGE_RECONCILED",
                                level_tier=1,
                                orderid="RECONCILED",
                                ts=ref,
                            )
                            self._emit("OUTAGE_ADOPTED_BROKER_POSITION", symbol=sym, direction=dir_u, ts=ref)
                        break

            need_history = (eff_outage >= 60.0 or self.startup_history_pending) and hasattr(
                self.broker, "fetch_intraday_history"
            )
            expect_bars_today = self.startup_history_pending and ref.time() >= datetime.time(9, 20)
            if need_history:
                remaining = [
                    s
                    for s in self.watchlist
                    if (s not in self._backfilled_outage_syms)
                    or (self.startup_history_pending and not self._has_valid_opening_range(s) and len(self.candles_by_sym.get(s, [])) == 0)
                ]
                for idx_s, sym in enumerate(remaining):
                    if self._is_broker_rate_limited():
                        self.entry_blocked_unreconciled = True
                        self.reconcile_required_after_outage = True
                        self._emit("OUTAGE_RECONCILE_FAILED", reject_reason="history_backfill_rate_limited", ts=ref)
                        self.save_state(now_dt=ref)
                        return False
                    if idx_s > 0 and self._history_pace_sec > 0.0:
                        time.sleep(self._history_pace_sec)
                    try:
                        raw_bars = self.broker.fetch_intraday_history(sym, self.exchange, interval="3m")
                        if self._is_broker_rate_limited() or raw_bars is None or (expect_bars_today and len(raw_bars) == 0):
                            self.entry_blocked_unreconciled = True
                            self.reconcile_required_after_outage = True
                            self._emit("OUTAGE_RECONCILE_FAILED", reject_reason=f"history_backfill_failed:{sym}", ts=ref)
                            self.save_state(now_dt=ref)
                            return False
                        if raw_bars:
                            self._replay_historical_bars(sym, raw_bars, ref)
                        self._backfilled_outage_syms.add(sym)
                    except Exception:
                        self.entry_blocked_unreconciled = True
                        self.reconcile_required_after_outage = True
                        self._emit("OUTAGE_RECONCILE_FAILED", reject_reason=f"history_backfill_exc:{sym}", ts=ref)
                        self.save_state(now_dt=ref)
                        return False

            if self.startup_history_pending and ref.time() >= self.window_start:
                for sym in self.watchlist:
                    if not self._has_valid_opening_range(sym):
                        self.entry_blocked_unreconciled = True
                        self.reconcile_required_after_outage = True
                        self._emit("OUTAGE_RECONCILE_FAILED", reject_reason=f"incomplete_opening_range:{sym}", ts=ref)
                        self.save_state(now_dt=ref)
                        return False
                    le = self.level_engines[sym]
                    if not le.or_locked:
                        le.lock_opening_range(reason="POST_HYDRATION_OR_LOCK")

            was_startup_hist = bool(self.startup_history_pending)
            self.feed_health.mark_reconciled()
            self.startup_history_pending = False
            self.reconcile_required_after_outage = False
            self.entry_blocked_unreconciled = False
            self._pending_outage_sec = 0.0
            self._backfilled_outage_syms.clear()
            self._reconcile_backoff_sec = 0.0
            self._last_reconcile_success_mono = now_m
            self._last_reconcile_outage_sec = eff_outage
            self._emit(
                "OUTAGE_RECONCILED_OK",
                ts=ref,
                extra={"outage_sec": round(eff_outage, 1), "startup_history_reconciled": was_startup_hist},
            )
            self.save_state(now_dt=ref)
            return True
        finally:
            with self._outage_reconcile_lock:
                self._outage_reconcile_in_progress = False

    def process_pending_reconciliation(
        self,
        now_dt: Optional[datetime.datetime] = None,
        now_mono: Optional[float] = None,
    ) -> bool:
        """Coalesced single-flight retry controller honoring 429 cooldown and backoff."""
        ref = now_dt or _now_ist()
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        with self._outage_reconcile_lock:
            if not (self.reconcile_required_after_outage or self.startup_history_pending):
                return True
            if self._outage_reconcile_in_progress:
                return False
            if self._is_broker_rate_limited():
                return False
            if (now_m - self._last_reconcile_attempt_mono) < self._reconcile_backoff_sec:
                return False
            self._last_reconcile_attempt_mono = now_m
            target_outage = self._pending_outage_sec
        ok = self.reconcile_after_outage(now_dt=ref, outage_sec=target_outage, now_mono=now_m)
        if not ok:
            with self._outage_reconcile_lock:
                self._reconcile_backoff_sec = min(
                    30.0,
                    5.0 if self._reconcile_backoff_sec <= 0.0 else self._reconcile_backoff_sec * 2.0,
                )
        return ok

    def _finalize_closed_via_reconcile(self, now_dt: datetime.datetime, reason: str = "RECONCILED_CLOSE") -> None:
        pos = self.active_position
        if not pos:
            return
        sym = pos["symbol"]
        direction = pos["direction"]
        qty = int(pos["qty"])
        entry_px = float(pos["entry_price"])
        rec = reconcile_exit_before_submit(self.broker, sym, self.exchange, "SELL" if direction == "LONG" else "BUY", qty)
        fill_px = float(rec.get("filled_avg_price") or (self.last_quotes.get(sym) or {}).get("ltp") or entry_px)
        gross = ((fill_px - entry_px) * qty) if direction == "LONG" else ((entry_px - fill_px) * qty)
        est_cost = round((entry_px + fill_px) * qty * (self.cost_buffer_pct / 200.0), 2)
        net = round(gross - est_cost, 2)
        self.daily_pnl = round(self.daily_pnl + net, 2)
        self.trades_today += 1
        self.active_position = None
        self.exit_submission_unknown = False
        if self.trades_today >= self.max_trades or self.daily_pnl <= self.max_daily_loss:
            self.phase = EnginePhase.SESSION_HANDOVER
            self.substate = EngineSubstate.DAILY_HALT
        elif not self.simulation_clock and now_dt.time() >= self.window_end:
            self.phase = EnginePhase.SESSION_HANDOVER
            self.substate = None
        else:
            self.phase = EnginePhase.HUNTING_SETUP
            self.substate = None
        self._emit("POSITION_CLOSED", symbol=sym, direction=direction, pnl_net=net, ts=now_dt, extra={"exit_reason": reason, "exit_price": fill_px})
        self.save_state(now_dt=now_dt)
        return True

    def _replay_historical_bars(self, sym: str, raw_bars: list, ref_dt: datetime.datetime) -> None:
        parsed_by_ts: Dict[datetime.datetime, Candle3m] = {}
        for b in raw_bars or []:
            ts = _parse_candle_ts_ist(b.get("timestamp"))
            if ts is None or ts.date() != ref_dt.date() or ts in parsed_by_ts:
                continue
            parsed_by_ts[ts] = Candle3m(
                timestamp=ts,
                open=float(b["open"]),
                high=float(b["high"]),
                low=float(b["low"]),
                close=float(b["close"]),
                volume=float(b.get("volume", 0.0) or 0.0),
            )
        parsed = [(ts, parsed_by_ts[ts]) for ts in sorted(parsed_by_ts)]
        le = self.level_engines[sym]

        existing_oldest_ts = le.candles[0].timestamp if le.candles else None
        needs_chronological_rebuild = bool(
            (le.or_locked and not self._has_valid_opening_range(sym))
            or (
                existing_oldest_ts is not None
                and any(ts <= existing_oldest_ts and ts not in {c.timestamp for c in le.candles} for ts, _ in parsed)
            )
        )
        if needs_chronological_rebuild:
            merged_by_ts: Dict[datetime.datetime, Candle3m] = {ts: c3 for ts, c3 in parsed}
            for c3 in le.candles:
                merged_by_ts.setdefault(c3.timestamp, c3)
            rebuilt = SymbolLevelEngine(
                symbol=sym,
                or_start=self.or_start,
                or_end=self.window_start,
                eq_cluster_pct=self.eq_cluster_pct,
                level_cluster_pct=self.level_cluster_pct,
                mss_invalidate_pct=self.mss_invalidate_pct,
                regime_publisher=self.regime_publisher,
            )
            pdh_lvl = le.levels.get("PDH")
            pdl_lvl = le.levels.get("PDL")
            if pdh_lvl is not None and pdl_lvl is not None:
                rebuilt.set_pdh_pdl(pdh_lvl.price, pdl_lvl.price, ts=ref_dt)
            saved_used = {
                lid for lid, lvl in le.levels.items() if lvl.used
            } | set(self._saved_used_levels.get(sym, []))
            saved_inv = set(getattr(le, "_mss_invalidated_levels", set()) or set())

            new_candle_dicts: List[dict] = []
            for ts in sorted(merged_by_ts):
                c3 = merged_by_ts[ts]
                can_lock_hist = (not self.simulation_clock) and int(getattr(rebuilt, "or_bar_count", 0) or 0) > 0
                rebuilt.on_3m_candle(c3, allow_auto_lock=can_lock_hist, publish_regime=False)
                new_candle_dicts.append({
                    "timestamp": ts.strftime("%Y-%m-%d %H:%M:%S"),
                    "open": c3.open,
                    "high": c3.high,
                    "low": c3.low,
                    "close": c3.close,
                    "volume": c3.volume,
                })
            for lid in saved_used:
                rebuilt.mark_level_used(lid)
            for lid in saved_inv:
                rebuilt.mark_level_mss_invalidated(lid)
            self.level_engines[sym] = rebuilt
            self.candles_by_sym[sym] = new_candle_dicts
            le = rebuilt
        else:
            existing_ts = {c.get("timestamp") for c in self.candles_by_sym[sym]}
            for ts, c3 in parsed:
                can_lock_hist = (not self.simulation_clock) and int(getattr(le, "or_bar_count", 0) or 0) > 0
                res = le.on_3m_candle(c3, allow_auto_lock=can_lock_hist, publish_regime=False)
                ts_fmt = ts.strftime("%Y-%m-%d %H:%M:%S")
                if res.get("added") and ts_fmt not in existing_ts:
                    existing_ts.add(ts_fmt)
                    self.candles_by_sym[sym].append({
                        "timestamp": ts_fmt,
                        "open": c3.open,
                        "high": c3.high,
                        "low": c3.low,
                        "close": c3.close,
                        "volume": c3.volume,
                    })
            self.candles_by_sym[sym].sort(key=lambda c: c.get("timestamp", ""))
            for lid in self._saved_used_levels.get(sym, []):
                le.mark_level_used(lid)

        if (not self.simulation_clock) and ref_dt.time() >= self.window_start and not le.or_locked and self._has_valid_opening_range(sym):
            le.lock_opening_range(reason="POST_HYDRATION_OR_LOCK")
        if self.simulation_clock and not le.or_locked and le.or_bar_count > 0:
            le.lock_opening_range(reason="SIMULATION_INIT")
        le.publish_regime_state(write=True)

    def _check_reclaim_candle(self, direction: str, bar: Candle3m, level_price: float, prior_candles: list) -> Tuple[bool, str]:
        if not check_volume_surge(prior_candles, bar.volume, multiplier=self.vol_sma_mult, period=VOLUME_SMA_PERIOD):
            return False, "VOLUME_BELOW_1X_SMA20"
        if direction == "SHORT":
            if bar.close < level_price:
                return True, "RECLAIM_CONFIRMED"
            return False, "CLOSE_NOT_BELOW_LEVEL"
        if bar.close > level_price:
            return True, "RECLAIM_CONFIRMED"
        return False, "CLOSE_NOT_ABOVE_LEVEL"

    def _plan_execution_and_gates(
        self,
        sym: str,
        direction: str,
        lvl: EquityLevel,
        sweep_extreme: float,
        reclaim_bar: Candle3m,
        now_dt: datetime.datetime,
    ) -> Tuple[bool, Optional[dict], str]:
        """Runs PRE_TRADE_GATE: RS gate, smart MARKET vs LIMIT pricing, 1.5R target room, cost-adjusted sizing."""
        prev_phase = self.phase
        self.phase = EnginePhase.PRE_TRADE_GATE

        # Window gate
        if not self.simulation_clock:
            if not (self.window_start <= now_dt.time() < self.window_end):
                self.phase = prev_phase
                return False, None, "OUTSIDE_ENTRY_WINDOW"

        # Daily caps
        if self.trades_today >= self.max_trades or self.daily_pnl <= self.max_daily_loss:
            self.phase = EnginePhase.SESSION_HANDOVER
            self.substate = EngineSubstate.DAILY_HALT
            return False, None, "DAILY_LIMIT_OR_LOSS_CAP"

        # Reconciliation & feed-health guards
        if (
            self.entry_blocked_unreconciled
            or self.reconcile_required_after_outage
            or self.startup_history_pending
            or self.exit_submission_unknown
            or self.feed_health.needs_reconciliation()
        ):
            self.phase = prev_phase
            return False, None, "RECONCILIATION_REQUIRED"

        # Feed health & depth/spread check
        if not self.feed_health.is_live(sym):
            return False, None, "FEED_NOT_LIVE"

        if (
            (not self.simulation_clock)
            and getattr(self.broker, "mode", "").upper() != "SIMULATION"
            and self._hydrate_history_enabled
            and now_dt.time() >= self.window_start
        ):
            le_guard = self.level_engines.get(sym)
            if le_guard is None or (not le_guard.or_locked) or (not self._has_valid_opening_range(sym)):
                self.startup_history_pending = True
                self.reconcile_required_after_outage = True
                self.entry_blocked_unreconciled = True
                self.phase = prev_phase
                return False, None, "INCOMPLETE_OPENING_RANGE"

        if (not self.simulation_clock) and getattr(self.broker, "mode", "").upper() != "SIMULATION":
            pos_st, signed_q, _, _ = inspect_broker_exposure(self.broker, symbol=sym, exchange=self.exchange)
            if pos_st == "API_ERROR":
                self.entry_blocked_unreconciled = True
                return False, None, "BROKER_POSITION_API_UNAVAILABLE"
            if pos_st == "OPEN" or signed_q != 0:
                self.entry_blocked_unreconciled = True
                return False, None, "BROKER_POSITION_ALREADY_OPEN"
        q = self.last_quotes.get(sym)
        if not isinstance(q, dict) or not q.get("valid_depth", False):
            if hasattr(self.broker, "fetch_on_demand_depth") and not (
                getattr(self.broker, "is_rate_limited", None) and self.broker.is_rate_limited()
            ):
                dq = self.broker.fetch_on_demand_depth(sym, self.exchange)
                if isinstance(dq, dict) and dq.get("valid_depth", False):
                    q = dq
                    self.last_quotes[sym] = dq
        if not isinstance(q, dict) or not q.get("valid_depth", False):
            return False, None, "INVALID_OR_MISSING_DEPTH"

        ltp = float(q.get("ltp", 0.0) or 0.0)
        spread_pct = (float(q.get("spread", 999.0)) / ltp) * 100.0 if ltp > 0.0 else 999.0
        if ltp <= 0.0 or spread_pct > self.max_spread_pct:
            return False, None, f"SPREAD_REJECT({spread_pct:.3f}%)"

        # Index RS Gate (with SHORT inversion and stale-index fallback)
        idx_q = self.last_quotes.get(self.index_symbol)
        idx_live = self.feed_health.is_live(self.index_symbol)
        rs_ok, rs_reason, _ = check_index_rs_gate(
            direction=direction,
            stock_quote=q,
            index_quote=idx_q,
            min_rs_pct=self.min_rs_pct,
            index_live=idx_live,
        )
        if not rs_ok:
            return False, None, rs_reason

        is_long = direction == "LONG"
        initial_sl = round_to_tick(sweep_extreme - 0.05) if is_long else round_to_tick(sweep_extreme + 0.05)

        # Decide MARKET vs tick-clamped body midpoint (Open + Close)/2 LIMIT
        raw_mid = (reclaim_bar.open + reclaim_bar.close) / 2.0
        mid_px = round_to_tick(raw_mid)
        body_pct = (abs(reclaim_bar.close - reclaim_bar.open) / reclaim_bar.close) * 100.0 if reclaim_bar.close > 0 else 0.0
        ext_pct = (abs(reclaim_bar.close - lvl.price) / lvl.price) * 100.0 if lvl.price > 0 else 0.0

        active_levels = self.level_engines[sym].get_active_clustered_levels()
        target_at_mkt = compute_structural_target(direction, ltp, active_levels)
        risk_at_mkt = (ltp - initial_sl) if is_long else (initial_sl - ltp)
        room_r_mkt = (abs(target_at_mkt - ltp) / risk_at_mkt) if (target_at_mkt and risk_at_mkt > 0) else 0.0

        use_limit = False
        limit_px = mid_px
        if is_long and mid_px < ltp and (body_pct > 0.15 or ext_pct > 0.20 or room_r_mkt < self.min_rr):
            use_limit = True
            limit_px = min(mid_px, round_to_tick(ltp - 0.05))
        elif (not is_long) and mid_px > ltp and (body_pct > 0.15 or ext_pct > 0.20 or room_r_mkt < self.min_rr):
            use_limit = True
            limit_px = max(mid_px, round_to_tick(ltp + 0.05))

        planned_entry = limit_px if use_limit else ltp
        target_px = compute_structural_target(direction, planned_entry, active_levels)
        if target_px is None:
            return False, None, "NO_STRUCTURAL_TARGET"

        risk_per_share = (planned_entry - initial_sl) if is_long else (initial_sl - planned_entry)
        if risk_per_share <= 0.0:
            return False, None, "INVALID_SL_BEYOND_ENTRY"

        target_room = abs(target_px - planned_entry)
        room_r = target_room / risk_per_share
        if room_r < self.min_rr:
            return False, None, f"INSUFFICIENT_TARGET_ROOM({room_r:.2f}R<{self.min_rr:.2f}R)"

        sizing = compute_cost_adjusted_sizing(
            planned_entry=planned_entry,
            initial_sl=initial_sl,
            direction=direction,
            daily_pnl=self.daily_pnl,
            max_risk_per_trade=self.max_risk_per_trade,
            max_notional=self.max_notional,
            max_daily_loss=self.max_daily_loss,
            cost_buffer_pct=self.cost_buffer_pct,
        )
        if not sizing["ok"]:
            return False, None, sizing["reason"]

        plan = {
            "symbol": sym,
            "direction": direction,
            "order_type": "LIMIT" if use_limit else "MARKET",
            "planned_entry": planned_entry,
            "limit_price": limit_px if use_limit else None,
            "initial_sl": initial_sl,
            "target_price": target_px,
            "qty": sizing["qty"],
            "risk_per_share": sizing["risk_per_share"],
            "level_id": lvl.level_id,
            "level_tier": lvl.tier,
            "rs_note": rs_reason,
            "room_r": round(room_r, 2),
        }
        return True, plan, "APPROVED"

    def _activate_position_from_fill(
        self,
        *,
        symbol: str,
        direction: str,
        qty: int,
        entry_price: float,
        initial_sl: float,
        target_price: Optional[float],
        level_id: str,
        level_tier: int,
        orderid: str,
        ts: datetime.datetime,
    ) -> None:
        is_long = direction == "LONG"
        risk_sh = max(0.05, (entry_price - initial_sl) if is_long else (initial_sl - entry_price))
        self.active_position = {
            "symbol": symbol,
            "direction": direction,
            "qty": int(qty),
            "entry_price": round(float(entry_price), 2),
            "initial_sl": round(float(initial_sl), 2),
            "stop_loss": round(float(initial_sl), 2),
            "risk_per_share": round(risk_sh, 4),
            "target_price": round(float(target_price), 2) if target_price else None,
            "level_id": level_id,
            "level_tier": int(level_tier),
            "substate": EngineSubstate.INITIAL_SL.value,
            "mfe_r": 0.0,
            "mae_r": 0.0,
            "entry_ts": ts.isoformat(),
            "orderid": orderid,
        }
        self.pending_limit = None
        self.armed_setups.clear()
        self.phase = EnginePhase.IN_POSITION
        self.substate = EngineSubstate.INITIAL_SL
        if symbol in self.level_engines and level_id:
            self.level_engines[symbol].mark_level_used(level_id)
        self._emit("ENTRY_CONFIRMED", symbol=symbol, direction=direction, ts=ts)
        self.save_state(now_dt=ts)

    def _execute_entry_plan(self, plan: dict, now_dt: datetime.datetime) -> bool:
        sym = plan["symbol"]
        direction = plan["direction"]
        action = "BUY" if direction == "LONG" else "SELL"
        qty = int(plan["qty"])

        if plan["order_type"] == "LIMIT":
            try:
                resp = self.broker.place_limit_order(
                    sym,
                    self.exchange,
                    action,
                    qty,
                    plan["limit_price"],
                    strategy=STRATEGY_NAME,
                )
            except Exception:
                resp = None
            if not resp or resp.get("status") != "success":
                # Reconcile broker books in case LIMIT order actually reached broker despite dropped response
                if (not self.simulation_clock) and getattr(self.broker, "mode", "").upper() != "SIMULATION":
                    pos_st, signed_q, avg_px, _ = inspect_broker_exposure(self.broker, symbol=sym, exchange=self.exchange)
                    try:
                        ob = self.broker.get_orderbook() if hasattr(self.broker, "get_orderbook") else None
                    except Exception:
                        ob = None
                    if pos_st == "OPEN" and signed_q != 0:
                        self._activate_position_from_fill(
                            symbol=sym, direction=direction, qty=abs(signed_q),
                            entry_price=(avg_px or plan["limit_price"]), initial_sl=plan["initial_sl"],
                            target_price=plan["target_price"], level_id=plan["level_id"],
                            level_tier=plan["level_tier"], orderid="RECONCILED_LIMIT_FILL", ts=now_dt,
                        )
                        return True
                    if isinstance(ob, list):
                        for o in ob:
                            if (
                                str(o.get("symbol") or "").upper() == sym.upper()
                                and str(o.get("action") or "").upper() == action
                                and str(o.get("order_status") or "").lower() in ("open", "pending", "partial", "trigger pending")
                            ):
                                self.pending_limit = {
                                    "orderid": str(o.get("orderid", "")),
                                    "symbol": sym, "direction": direction, "qty": qty,
                                    "limit_price": float(plan["limit_price"]), "initial_sl": float(plan["initial_sl"]),
                                    "target_price": plan["target_price"], "level_id": plan["level_id"],
                                    "level_tier": int(plan["level_tier"]), "bars_elapsed": 0,
                                    "ttl_bars": self.limit_ttl_bars, "created_ts": now_dt.isoformat(),
                                }
                                self.phase = EnginePhase.SETUP_ARMED
                                self.substate = EngineSubstate.PENDING_LIMIT
                                self._emit("RECONCILED_PENDING_LIMIT_FROM_LOST_RESP", symbol=sym, direction=direction, ts=now_dt)
                                self.save_state(now_dt=now_dt)
                                return True
                    if pos_st == "API_ERROR" or not isinstance(ob, list):
                        self.entry_blocked_unreconciled = True
                        self._emit("ENTRY_RECONCILE_REQUIRED", symbol=sym, direction=direction, reject_reason="lost_limit_resp_api_unavailable", ts=now_dt)
                        self.save_state(now_dt=now_dt)
                        return False
                self.phase = EnginePhase.HUNTING_SETUP
                self.substate = None
                self._emit("ENTRY_ORDER_REJECTED", symbol=sym, direction=direction, reject_reason="LIMIT_ORDER_REJECTED", ts=now_dt)
                return False

            filled_qty = int(resp.get("filled_quantity", 0) or 0)
            if resp.get("order_status") == "complete" or filled_qty >= qty:
                fill_px = float(resp.get("fill_price") or plan["limit_price"])
                self._activate_position_from_fill(
                    symbol=sym,
                    direction=direction,
                    qty=filled_qty or qty,
                    entry_price=fill_px,
                    initial_sl=plan["initial_sl"],
                    target_price=plan["target_price"],
                    level_id=plan["level_id"],
                    level_tier=plan["level_tier"],
                    orderid=str(resp.get("orderid", "")),
                    ts=now_dt,
                )
                return True

            self.pending_limit = {
                "orderid": str(resp.get("orderid", "")),
                "symbol": sym,
                "direction": direction,
                "qty": qty,
                "limit_price": float(plan["limit_price"]),
                "initial_sl": float(plan["initial_sl"]),
                "target_price": plan["target_price"],
                "level_id": plan["level_id"],
                "level_tier": int(plan["level_tier"]),
                "bars_elapsed": 0,
                "ttl_bars": self.limit_ttl_bars,
                "created_ts": now_dt.isoformat(),
            }
            self.phase = EnginePhase.SETUP_ARMED
            self.substate = EngineSubstate.PENDING_LIMIT
            self._emit("PENDING_LIMIT_PLACED", symbol=sym, direction=direction, ts=now_dt)
            self.save_state(now_dt=now_dt)
            return True

        try:
            resp = self.broker.place_market_order(
                sym,
                self.exchange,
                action,
                qty,
                strategy=STRATEGY_NAME,
                ltp=plan["planned_entry"],
            )
        except Exception:
            resp = None
        if not resp or resp.get("status") != "success":
            if (not self.simulation_clock) and getattr(self.broker, "mode", "").upper() != "SIMULATION":
                pos_st, signed_q, avg_px, _ = inspect_broker_exposure(self.broker, symbol=sym, exchange=self.exchange)
                if pos_st == "OPEN" and signed_q != 0:
                    self._activate_position_from_fill(
                        symbol=sym, direction=direction, qty=abs(signed_q),
                        entry_price=(avg_px or plan["planned_entry"]), initial_sl=plan["initial_sl"],
                        target_price=plan["target_price"], level_id=plan["level_id"],
                        level_tier=plan["level_tier"], orderid="RECONCILED_MARKET_FILL", ts=now_dt,
                    )
                    return True
                if pos_st == "API_ERROR":
                    self.entry_blocked_unreconciled = True
                    self._emit("ENTRY_RECONCILE_REQUIRED", symbol=sym, direction=direction, reject_reason="lost_market_resp_api_unavailable", ts=now_dt)
                    self.save_state(now_dt=now_dt)
                    return False
            self.phase = EnginePhase.HUNTING_SETUP
            self.substate = None
            self._emit("ENTRY_ORDER_REJECTED", symbol=sym, direction=direction, reject_reason="MARKET_ORDER_REJECTED", ts=now_dt)
            return False

        fill_px = float(resp.get("fill_price") or plan["planned_entry"])
        self._activate_position_from_fill(
            symbol=sym,
            direction=direction,
            qty=qty,
            entry_price=fill_px,
            initial_sl=plan["initial_sl"],
            target_price=plan["target_price"],
            level_id=plan["level_id"],
            level_tier=plan["level_tier"],
            orderid=str(resp.get("orderid", "")),
            ts=now_dt,
        )
        return True

    def _close_active_position(self, reason: str, exit_ltp: float, now_dt: datetime.datetime) -> bool:
        pos = self.active_position
        if not pos:
            return False
        sym = pos["symbol"]
        direction = pos["direction"]
        qty = int(pos["qty"])
        entry_px = float(pos["entry_price"])
        exit_action = "SELL" if direction == "LONG" else "BUY"

        rec = reconcile_exit_before_submit(self.broker, sym, self.exchange, exit_action, qty)
        decision = rec["decision"]
        if decision == "API_ERROR":
            self.exit_submission_unknown = True
            self._emit("EXIT_RECONCILE_DEFERRED", symbol=sym, direction=direction, reject_reason="broker_api_unavailable", mfe_r=pos["mfe_r"], mae_r=pos["mae_r"], ts=now_dt)
            self.save_state(now_dt=now_dt)
            return False
        if decision == "WAIT_OPEN_EXIT":
            oid_open = (rec.get("open_exit_order") or {}).get("orderid", "OPEN")
            self.exit_submission_unknown = True
            self._emit("EXIT_VERIFICATION_PENDING", symbol=sym, direction=direction, reject_reason=f"existing_open_exit_order:{oid_open}", mfe_r=pos["mfe_r"], mae_r=pos["mae_r"], ts=now_dt)
            self.save_state(now_dt=now_dt)
            return False
        if decision == "ALREADY_FLAT":
            fill_px = float(rec.get("filled_avg_price") or exit_ltp or entry_px)
            verify_msg = "RECONCILED_BROKER_FLAT"
        else:
            eff_action = rec["effective_action"]
            eff_qty = int(rec["effective_qty"] or qty)
            try:
                exit_resp = self.broker.place_market_order(
                    sym, self.exchange, eff_action, eff_qty, strategy=STRATEGY_NAME, ltp=exit_ltp
                )
            except Exception as exc:
                exit_resp = None
                verify_msg = f"place_exception:{exc}"
            if not exit_resp or exit_resp.get("status") != "success":
                self.exit_submission_unknown = True
                self._emit("EXIT_SUBMISSION_UNKNOWN", symbol=sym, direction=direction, reject_reason="exit_order_response_missing_or_rejected", mfe_r=pos["mfe_r"], mae_r=pos["mae_r"], ts=now_dt)
                self.save_state(now_dt=now_dt)
                return False
            try:
                ok_verified, verify_msg = _verify_protective_exit(
                    self.broker, sym, self.exchange, exit_resp, strategy=STRATEGY_NAME
                )
            except Exception as exc:
                ok_verified, verify_msg = False, f"verify_exception:{exc}"
            if not ok_verified:
                self.exit_submission_unknown = True
                self._emit(
                    "EXIT_VERIFICATION_PENDING",
                    symbol=sym,
                    direction=direction,
                    reject_reason=verify_msg,
                    mfe_r=pos["mfe_r"],
                    mae_r=pos["mae_r"],
                    ts=now_dt,
                )
                self.save_state(now_dt=now_dt)
                return False
            qty = eff_qty
            fill_px = float((exit_resp or {}).get("fill_price") or exit_ltp or entry_px)
        self.exit_submission_unknown = False
        gross = ((fill_px - entry_px) * qty) if direction == "LONG" else ((entry_px - fill_px) * qty)
        est_cost = round((entry_px + fill_px) * qty * (self.cost_buffer_pct / 200.0), 2)
        net = round(gross - est_cost, 2)
        self.daily_pnl = round(self.daily_pnl + net, 2)
        self.trades_today += 1

        ts_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        log_trade([
            ts_str, sym, direction, qty, entry_px, fill_px, pos["stop_loss"],
            pos["substate"], reason, round(gross, 2), net, self.daily_pnl,
        ])

        mfe_r = pos["mfe_r"]
        mae_r = pos["mae_r"]
        self.active_position = None

        if self.trades_today >= self.max_trades or self.daily_pnl <= self.max_daily_loss:
            self.phase = EnginePhase.SESSION_HANDOVER
            self.substate = EngineSubstate.DAILY_HALT
        elif not self.simulation_clock and now_dt.time() >= self.window_end:
            self.phase = EnginePhase.SESSION_HANDOVER
            self.substate = None
        else:
            self.phase = EnginePhase.HUNTING_SETUP
            self.substate = None

        self._emit(
            "POSITION_CLOSED",
            symbol=sym,
            direction=direction,
            mfe_r=mfe_r,
            mae_r=mae_r,
            pnl_net=net,
            ts=now_dt,
            extra={"exit_reason": reason, "exit_price": fill_px, "verify": verify_msg},
        )
        self.save_state(now_dt=now_dt)
        return True

    def check_pending_limit_order(self, now_dt: datetime.datetime, bar_closed: bool = False) -> None:
        """Monitors resting LIMIT order, enforces 2-bar TTL / 13:15 cancel, and handles partial fills."""
        pl = self.pending_limit
        if not pl:
            return
        oid = pl["orderid"]
        sym = pl["symbol"]

        if bar_closed:
            pl["bars_elapsed"] = int(pl.get("bars_elapsed", 0)) + 1

        orders = self.broker.get_orderbook() if hasattr(self.broker, "get_orderbook") else None
        matched = None
        if isinstance(orders, list):
            for o in orders:
                if str(o.get("orderid", "")) == oid:
                    matched = o
                    break

        if matched:
            st = matched.get("order_status", "")
            filled_qty = int(matched.get("filled_quantity", 0) or 0)
            avg_px = float(matched.get("average_price") or pl["limit_price"])
            if st in ("complete", "completed", "filled", "executed", "traded") or filled_qty >= int(pl["qty"]):
                self._activate_position_from_fill(
                    symbol=sym,
                    direction=pl["direction"],
                    qty=filled_qty or int(pl["qty"]),
                    entry_price=avg_px,
                    initial_sl=pl["initial_sl"],
                    target_price=pl["target_price"],
                    level_id=pl["level_id"],
                    level_tier=pl["level_tier"],
                    orderid=oid,
                    ts=now_dt,
                )
                return
            if st in ("cancelled", "canceled", "rejected", "failed"):
                if filled_qty > 0:
                    self._activate_position_from_fill(
                        symbol=sym,
                        direction=pl["direction"],
                        qty=filled_qty,
                        entry_price=avg_px,
                        initial_sl=pl["initial_sl"],
                        target_price=pl["target_price"],
                        level_id=pl["level_id"],
                        level_tier=pl["level_tier"],
                        orderid=oid,
                        ts=now_dt,
                    )
                else:
                    self.pending_limit = None
                    self.phase = EnginePhase.HUNTING_SETUP
                    self.substate = None
                    self._emit("LIMIT_ORDER_CANCELLED_OR_REJECTED", symbol=sym, direction=pl["direction"], ts=now_dt)
                    self.save_state(now_dt=now_dt)
                return

        ttl_expired = int(pl.get("bars_elapsed", 0)) >= int(pl.get("ttl_bars", self.limit_ttl_bars))
        cutoff_expired = (not self.simulation_clock) and (now_dt.time() >= self.window_end)
        if ttl_expired or cutoff_expired:
            cancel_resp = self.broker.cancel_order(oid, strategy=STRATEGY_NAME) if hasattr(self.broker, "cancel_order") else {}
            # Re-query orderbook for authoritative partial fill or cancellation status before clearing pending_limit
            cancel_ok = isinstance(cancel_resp, dict) and cancel_resp.get("status") == "success"
            final_filled = int((cancel_resp or {}).get("filled_quantity", 0) or 0)
            final_avg = float((cancel_resp or {}).get("average_price") or pl["limit_price"])
            post_orders = self.broker.get_orderbook() if hasattr(self.broker, "get_orderbook") else None
            post_status = ""
            if isinstance(post_orders, list):
                for o in post_orders:
                    if str(o.get("orderid", "")) == oid:
                        post_status = str(o.get("order_status", "") or "").lower()
                        final_filled = max(final_filled, int(o.get("filled_quantity", 0) or 0))
                        if float(o.get("average_price") or 0.0) > 0.0:
                            final_avg = float(o["average_price"])
                        break

            if final_filled > 0:
                self._activate_position_from_fill(
                    symbol=sym,
                    direction=pl["direction"],
                    qty=final_filled,
                    entry_price=final_avg,
                    initial_sl=pl["initial_sl"],
                    target_price=pl["target_price"],
                    level_id=pl["level_id"],
                    level_tier=pl["level_tier"],
                    orderid=oid,
                    ts=now_dt,
                )
            else:
                cancel_confirmed = (
                    (cancel_ok and post_status in ("", "cancelled", "canceled", "rejected", "failed"))
                    or (post_status in ("cancelled", "canceled", "rejected", "failed"))
                ) and (isinstance(post_orders, list) or self.simulation_clock or getattr(self.broker, "mode", "").upper() == "SIMULATION")
                if not cancel_confirmed or post_status in ("open", "pending", "partial", "trigger pending"):
                    pl["cancel_requested"] = True
                    self.phase = EnginePhase.SETUP_ARMED
                    self.substate = EngineSubstate.PENDING_LIMIT
                    self._emit(
                        "LIMIT_CANCEL_UNCERTAIN_PRESERVED",
                        symbol=sym,
                        direction=pl["direction"],
                        reject_reason=f"cancel_ok={cancel_ok},post_orders={'list' if isinstance(post_orders, list) else 'None'},post_status={post_status}",
                        ts=now_dt,
                    )
                    self.save_state(now_dt=now_dt)
                    return

                self.pending_limit = None
                self.phase = EnginePhase.SESSION_HANDOVER if cutoff_expired else EnginePhase.HUNTING_SETUP
                self.substate = None
                self._emit(
                    "LIMIT_TTL_EXPIRED" if ttl_expired else "LIMIT_WINDOW_END_CANCELLED",
                    symbol=sym,
                    direction=pl["direction"],
                    ts=now_dt,
                )
                self.save_state(now_dt=now_dt)

    def on_live_tick(
        self,
        sym: str,
        quote: Optional[dict],
        now_dt: datetime.datetime,
        now_mono: Optional[float] = None,
        defer_reconcile: bool = False,
    ) -> None:
        """Processes a passive quote tick for feed health and live SL/BE/MFE/MAE monitoring."""
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        exch = self.index_exchange if sym == self.index_symbol else self.exchange
        ws_age = None
        if hasattr(self.broker, "get_ws_tick_age"):
            try:
                ws_age = self.broker.get_ws_tick_age(sym, exch, now_mono=now_m)
            except TypeError:
                ws_age = self.broker.get_ws_tick_age(sym, exch)
        f_state = self.feed_health.process_quote(
            sym,
            quote,
            now_ist=now_dt,
            now_mono=now_m,
            allow_rest=False,
            quote_age_sec=ws_age,
        )
        if f_state != FEED_LIVE:
            f_state = self.feed_health.attempt_recovery(
                sym, self.broker, exch, now_ist=now_dt, now_mono=now_m
            )
            if f_state == FEED_LIVE:
                rec = self.feed_health.get_record(sym)
                quote = {"ltp": rec["last_valid_ltp"], "valid_depth": False, "spread": 999.0}

        if f_state == FEED_LIVE and isinstance(quote, dict) and float(quote.get("ltp", 0.0) or 0.0) > 0.0:
            self.last_quotes[sym] = quote
            if self.feed_health.needs_reconciliation(sym):
                sym_outage = float(self.feed_health.get_record(sym).get("last_outage_sec", 0.0) or 0.0)
                with self._outage_reconcile_lock:
                    within_coalesce = (
                        (not self.reconcile_required_after_outage)
                        and (now_m - self._last_reconcile_success_mono) <= self._outage_coalesce_window_sec
                        and (sym_outage < 60.0 or self._last_reconcile_outage_sec >= 60.0)
                    )
                if within_coalesce:
                    self.feed_health.mark_reconciled(sym)
                elif not self.simulation_clock and getattr(self.broker, "mode", "").upper() != "SIMULATION":
                    self.reconcile_required_after_outage = True
                    self.entry_blocked_unreconciled = True
                    self._pending_outage_sec = max(float(self._pending_outage_sec or 0.0), sym_outage)
                else:
                    self.feed_health.mark_reconciled(sym)

            if (not defer_reconcile) and (self.reconcile_required_after_outage or self.startup_history_pending):
                self.process_pending_reconciliation(now_dt, now_mono=now_m)

        if self.active_position and sym == self.active_position["symbol"]:
            if f_state == FEED_DEAD:
                if (now_m - self._last_failsafe_exit_mono) >= 15.0:
                    self._last_failsafe_exit_mono = now_m
                    self._close_active_position("FAILSAFE_DEAD_FEED", float(self.active_position["entry_price"]), now_dt)
                return
            if self.feed_health.is_live(sym) and isinstance(quote, dict):
                self._manage_position_tick(float(quote["ltp"]), now_dt)

    def _manage_position_tick(self, ltp: float, now_dt: datetime.datetime) -> None:
        pos = self.active_position
        if not pos:
            return
        is_long = pos["direction"] == "LONG"
        entry_px = float(pos["entry_price"])
        risk_sh = float(pos["risk_per_share"])
        curr_r = ((ltp - entry_px) / risk_sh) if is_long else ((entry_px - ltp) / risk_sh)

        pos["mfe_r"] = round(max(float(pos["mfe_r"]), curr_r), 3)
        pos["mae_r"] = round(max(float(pos["mae_r"]), -curr_r), 3)

        # 1. Stop loss check
        if (is_long and ltp <= pos["stop_loss"]) or ((not is_long) and ltp >= pos["stop_loss"]):
            reason_map = {
                EngineSubstate.PROFIT_TRAIL.value: "PROFIT_TRAIL_STOP",
                EngineSubstate.BREAKEVEN.value: "BREAKEVEN_STOP",
            }
            reason = reason_map.get(pos["substate"], "INITIAL_STOP_LOSS")
            self._close_active_position(reason, ltp, now_dt)
            return

        # 2. +1.0R Cost-Adjusted Breakeven (Entry ± 0.12%)
        cost_rate = self.cost_buffer_pct / 100.0
        if curr_r >= 1.0 and pos["substate"] == EngineSubstate.INITIAL_SL.value:
            be_sl = round_to_tick(entry_px * (1.0 + cost_rate)) if is_long else round_to_tick(entry_px * (1.0 - cost_rate))
            pos["stop_loss"] = max(pos["stop_loss"], be_sl) if is_long else min(pos["stop_loss"], be_sl)
            pos["substate"] = EngineSubstate.BREAKEVEN.value
            self.substate = EngineSubstate.BREAKEVEN
            self._emit("BREAKEVEN_ARMED", symbol=pos["symbol"], direction=pos["direction"], mfe_r=pos["mfe_r"], mae_r=pos["mae_r"], ts=now_dt)
            self.save_state(now_dt=now_dt)

        # 3. +1.5R Profit Trail arming
        if curr_r >= 1.5 and pos["substate"] in (EngineSubstate.INITIAL_SL.value, EngineSubstate.BREAKEVEN.value):
            pos["substate"] = EngineSubstate.PROFIT_TRAIL.value
            self.substate = EngineSubstate.PROFIT_TRAIL
            self._emit("PROFIT_TRAIL_ARMED", symbol=pos["symbol"], direction=pos["direction"], mfe_r=pos["mfe_r"], mae_r=pos["mae_r"], ts=now_dt)
            self.save_state(now_dt=now_dt)

    def on_3m_bar_close(self, sym: str, bar: Candle3m, now_dt: Optional[datetime.datetime] = None) -> None:
        """Finalizes a 3m bar for a watchlist symbol: updates levels, trailing, pending limits, and sweeps."""
        ref = now_dt or bar.timestamp
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=IST)
        else:
            ref = ref.astimezone(IST)

        le = self.level_engines[sym]
        prior_candles = list(self.candles_by_sym[sym])
        can_auto_lock = (
            (not self.simulation_clock)
            and (not self.startup_history_pending)
            and (
                (not self._hydrate_history_enabled)
                or getattr(self.broker, "mode", "").upper() == "SIMULATION"
                or self._has_valid_opening_range(sym)
            )
        )
        bar_res = le.on_3m_candle(bar, allow_auto_lock=can_auto_lock, publish_regime=True)
        if not bar_res.get("added"):
            return

        self.candles_by_sym[sym].append({
            "timestamp": bar.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
        })

        for ev in bar_res.get("mss_events", []):
            self._emit(
                "MSS_INVALIDATED",
                symbol=sym,
                direction=ev["blocked_direction"],
                reject_reason=ev["reason"],
                ts=ref,
                extra={"level_id": ev["level_id"], "level_price": ev["level_price"]},
            )
            # Cancel armed setups invalidated by MSS
            armed = self.armed_setups.get(sym)
            if armed and armed["direction"] == ev["blocked_direction"]:
                self.armed_setups.pop(sym, None)
                if self.active_position is None and self.pending_limit is None:
                    self.phase = EnginePhase.HUNTING_SETUP
                    self.substate = None

        # Pending LIMIT 2-bar TTL check
        if self.pending_limit and self.pending_limit["symbol"] == sym:
            self.check_pending_limit_order(ref, bar_closed=True)

        # In-position bar close trailing & climactic exhaustion exit
        if self.active_position and self.active_position["symbol"] == sym:
            self._manage_position_bar_close(sym, bar, prior_candles, ref)
            return

        # Do not hunt/enter if already in position, pending limit, or outside entry window
        if self.active_position is not None or self.pending_limit is not None:
            return
        if self.trades_today >= self.max_trades or self.daily_pnl <= self.max_daily_loss:
            return
        if not self.simulation_clock:
            if ref.time() < self.window_start:
                self.phase = EnginePhase.STRUCTURE_OBSERVE
                return
            if ref.time() >= self.window_end:
                return
            if not le.or_locked:
                if self.startup_history_pending:
                    return
                if self._hydrate_history_enabled and getattr(self.broker, "mode", "").upper() != "SIMULATION" and not self._has_valid_opening_range(sym):
                    self.startup_history_pending = True
                    self.reconcile_required_after_outage = True
                    self.entry_blocked_unreconciled = True
                    return
                le.lock_opening_range(reason=f"{self.window_start.strftime('%H:%M:%S')}_IST_BOUNDARY")


        if self.phase == EnginePhase.STRUCTURE_OBSERVE:
            self.phase = EnginePhase.HUNTING_SETUP

        # 1. Check armed setup waiting for Bars 1..4 reclaim
        armed = self.armed_setups.get(sym)
        if armed:
            armed["bars_elapsed"] += 1
            lvl = armed["level"]
            direction = armed["direction"]
            if direction == "SHORT":
                armed["sweep_extreme"] = max(armed["sweep_extreme"], bar.high)
                ext_pct = ((armed["sweep_extreme"] - lvl.price) / lvl.price) * 100.0
            else:
                armed["sweep_extreme"] = min(armed["sweep_extreme"], bar.low)
                ext_pct = ((lvl.price - armed["sweep_extreme"]) / lvl.price) * 100.0

            if ext_pct > self.sweep_max_pct:
                le.mark_level_used(lvl.level_id)
                self.armed_setups.pop(sym, None)
                self.phase = EnginePhase.HUNTING_SETUP
                self.substate = None
                self._emit("SWEEP_OVEREXTENDED_ABORT", symbol=sym, direction=direction, reject_reason=f"ext={ext_pct:.2f}%", ts=ref)
                return

            reclaimed, rec_reason = self._check_reclaim_candle(direction, bar, lvl.price, prior_candles)
            if reclaimed:
                self.armed_setups.pop(sym, None)
                ok, plan, gate_reason = self._plan_execution_and_gates(sym, direction, lvl, armed["sweep_extreme"], bar, ref)
                if ok and plan:
                    self._execute_entry_plan(plan, ref)
                else:
                    le.mark_level_used(lvl.level_id)
                    self.phase = EnginePhase.HUNTING_SETUP
                    self.substate = None
                    self._emit("PRE_TRADE_GATE_REJECTED", symbol=sym, direction=direction, reject_reason=gate_reason, ts=ref)
                return

            if armed["bars_elapsed"] >= 4:
                le.mark_level_used(lvl.level_id)
                self.armed_setups.pop(sym, None)
                self.phase = EnginePhase.HUNTING_SETUP
                self.substate = None
                self._emit("RECLAIM_WINDOW_EXPIRED", symbol=sym, direction=direction, reject_reason=rec_reason, ts=ref)
            return

        # 2. Scan active clustered levels for a new Bar-0 sweep
        clustered = le.get_active_clustered_levels()
        for lvl in clustered:
            if lvl.used or le.is_side_invalidated(lvl.is_high):
                continue

            if lvl.is_high:
                overshoot_pct = ((bar.high - lvl.price) / lvl.price) * 100.0
                direction = "SHORT"
                sweep_extreme = bar.high
            else:
                overshoot_pct = ((lvl.price - bar.low) / lvl.price) * 100.0
                direction = "LONG"
                sweep_extreme = bar.low

            if overshoot_pct > self.sweep_max_pct:
                le.mark_level_used(lvl.level_id)
                continue
            if overshoot_pct < self.sweep_min_pct:
                continue

            # Bar 0 sweep detected! Check same-bar reclaim first
            reclaimed, _ = self._check_reclaim_candle(direction, bar, lvl.price, prior_candles)
            if reclaimed:
                ok, plan, gate_reason = self._plan_execution_and_gates(sym, direction, lvl, sweep_extreme, bar, ref)
                if ok and plan:
                    self._execute_entry_plan(plan, ref)
                else:
                    le.mark_level_used(lvl.level_id)
                    self.phase = EnginePhase.HUNTING_SETUP
                    self.substate = None
                    self._emit("PRE_TRADE_GATE_REJECTED", symbol=sym, direction=direction, reject_reason=gate_reason, ts=ref)
                return

            # Arm for up to 4 subsequent finalized 3m bars
            self.armed_setups[sym] = {
                "level": lvl,
                "direction": direction,
                "sweep_extreme": sweep_extreme,
                "bars_elapsed": 0,
                "armed_ts": ref.isoformat(),
            }
            self.phase = EnginePhase.SETUP_ARMED
            self.substate = EngineSubstate.AWAITING_RECLAIM
            self._emit("SWEEP_ARMED", symbol=sym, direction=direction, ts=ref, extra={"level_id": lvl.level_id, "level_price": lvl.price})
            return

    def _manage_position_bar_close(self, sym: str, bar: Candle3m, prior_candles: list, now_dt: datetime.datetime) -> None:
        pos = self.active_position
        if not pos:
            return
        is_long = pos["direction"] == "LONG"
        entry_px = float(pos["entry_price"])
        risk_sh = float(pos["risk_per_share"])
        curr_r = ((bar.close - entry_px) / risk_sh) if is_long else ((entry_px - bar.close) / risk_sh)

        # +1.5R Climactic Exhaustion Exit: >=2.5x Vol SMA20 into a Tier-1 opposing level
        if curr_r >= 1.5 and check_volume_surge(prior_candles, bar.volume, multiplier=self.climactic_vol_mult, period=VOLUME_SMA_PERIOD):
            le = self.level_engines[sym]
            tier1_opposing = [
                lvl for lvl in le.levels.values()
                if lvl.tier == 1 and not lvl.superseded_by and (lvl.is_high is is_long)
            ]
            hit_tier1 = False
            for lvl in tier1_opposing:
                if is_long and bar.high >= lvl.price * (1.0 - 0.0005):
                    hit_tier1 = True
                    break
                if (not is_long) and bar.low <= lvl.price * (1.0 + 0.0005):
                    hit_tier1 = True
                    break
            if hit_tier1:
                self._close_active_position("CLIMACTIC_EXHAUSTION_EXIT", bar.close, now_dt)
                return

        # Tighter-of (9 EMA vs prior 3m swing) trailing once +1.5R PROFIT_TRAIL is active
        if pos["substate"] == EngineSubstate.PROFIT_TRAIL.value or curr_r >= 1.5:
            if pos["substate"] != EngineSubstate.PROFIT_TRAIL.value:
                pos["substate"] = EngineSubstate.PROFIT_TRAIL.value
                self.substate = EngineSubstate.PROFIT_TRAIL
            candles = self.candles_by_sym[sym]
            closes = [c["close"] for c in candles]
            ema9 = compute_ema(closes, period=9)
            if is_long:
                swing_low = min(c["low"] for c in candles[-2:]) if len(candles) >= 2 else bar.low
                tighter = round_to_tick(max(ema9, swing_low))
                if bar.close < ema9 or bar.close < swing_low:
                    self._close_active_position("PROFIT_TRAIL_9EMA_OR_SWING_BREAK", bar.close, now_dt)
                    return
                pos["stop_loss"] = max(pos["stop_loss"], tighter)
            else:
                swing_high = max(c["high"] for c in candles[-2:]) if len(candles) >= 2 else bar.high
                tighter = round_to_tick(min(ema9, swing_high))
                if bar.close > ema9 or bar.close > swing_high:
                    self._close_active_position("PROFIT_TRAIL_9EMA_OR_SWING_BREAK", bar.close, now_dt)
                    return
                pos["stop_loss"] = min(pos["stop_loss"], tighter)
            self.save_state(now_dt=now_dt)

    def check_session_handover(self, now_dt: datetime.datetime) -> bool:
        """Enforces 13:15 pending-limit cancel + 13:30 hard flatten. Returns True when engine should stop."""
        if self.simulation_clock:
            return False
        now_t = now_dt.time()

        if now_t >= self.window_end and self.pending_limit is not None:
            self.check_pending_limit_order(now_dt, bar_closed=False)

        if now_t >= self.hard_exit_time:
            if self.pending_limit is not None:
                self.check_pending_limit_order(now_dt, bar_closed=False)
                if self.pending_limit is not None:
                    return False
            if self.active_position is not None:
                sym = self.active_position["symbol"]
                last_q = self.last_quotes.get(sym)
                exit_ltp = float((last_q or {}).get("ltp") or self.active_position["entry_price"])
                closed = self._close_active_position("HARD_FLATTEN_1330", exit_ltp, now_dt)
                if not closed:
                    return False
            if self.has_unresolved_exposure:
                return False
            self.phase = EnginePhase.SESSION_HANDOVER
            self._emit("SESSION_HANDOVER_1330", ts=now_dt)
            self.save_state(now_dt=now_dt)
            return True

        if now_t >= self.window_end and not self.has_unresolved_exposure and not self.entry_blocked_unreconciled:
            self.phase = EnginePhase.SESSION_HANDOVER
            self._emit("SESSION_HANDOVER_1315_NO_POSITION", ts=now_dt)
            self.save_state(now_dt=now_dt)
            return True

        return False


def run_equity_engine(custom_symbols=None, custom_direction=None, headless=False, max_sim_loops: int = 80):
    """Main entry runner for Equity Liquidity Sweep V2.1 (Paper / Analyze / Simulation only)."""
    broker = BrokerAdapter()
    try:
        if custom_symbols:
            watch_symbols = [str(s).strip().upper() for s in custom_symbols if str(s).strip()][:4]
            pd_map = {}
        else:
            details = select_trending_sensex_stocks(broker, return_details=True)
            watch_symbols = details.get("watchlist", [])
            pd_map = details.get("pdh_pdl", {})
            if not watch_symbols:
                print("[ENGINE] Screener returned no valid watchlist stocks. Standing down.")
                return

        engine = EquitySweepEngine(
            broker=broker,
            watchlist=watch_symbols,
            exchange=getattr(config, "EQUITY_EXCHANGE", "NSE"),
            index_symbol=getattr(config, "EQUITY_INDEX_SYMBOL", "SENSEX"),
            index_exchange=getattr(config, "EQUITY_INDEX_EXCHANGE", "BSE_INDEX"),
        )
        print("\n" + "=" * 80)
        print(f"   V2.1 EQUITY LIQUIDITY SWEEP ENGINE [{engine.mode_tag} | {config.MODE}]")
        print(f"   Watchlist ({len(engine.watchlist)}): {engine.watchlist}")
        print(
            f"   Windows: OR [{engine.or_start.strftime('%H:%M')}-{engine.window_start.strftime('%H:%M')}]"
            f" | Entry [{engine.window_start.strftime('%H:%M')}-{engine.window_end.strftime('%H:%M')}]"
            f" | Flatten {engine.hard_exit_time.strftime('%H:%M')} IST"
        )
        print(f"   Risk: ₹{engine.max_risk_per_trade:.0f}/trade | Notional: ₹{engine.max_notional:.0f} | Daily Cap: ₹{engine.max_daily_loss:.0f}")
        print("=" * 80 + "\n")

        if not engine.initialize_session(pdh_pdl_override=pd_map):
            print("[ENGINE] Session halted during PRE_MARKET_INIT (daily cap or mode guard).")
            return

        startup_ist = _now_ist()
        last_bucket = current_candle_bucket(startup_ist)
        bucket_start_ist = _floor_3m_ist(startup_ist)
        discard_first_partial_bucket = config.MODE.upper() != "SIMULATION"
        ticks_by_sym: Dict[str, List[float]] = {s: [] for s in engine.watchlist}
        candle_start_vol: Dict[str, float] = {s: 0.0 for s in engine.watchlist}
        sim_ticks_in_bucket = 0
        loops = 0

        while True:
          try:
            now = _now_ist()
            now_m = time.monotonic()

            if engine.check_session_handover(now):
                break
            if engine.phase == EnginePhase.SESSION_HANDOVER and engine.substate == EngineSubstate.DAILY_HALT and not engine.has_unresolved_exposure:
                break

            # Passive quote streaming (allow_rest=False)
            if engine.index_symbol:
                idx_q = broker.get_quote(engine.index_symbol, engine.index_exchange, allow_rest=False)
                engine.on_live_tick(engine.index_symbol, idx_q, now, now_mono=now_m, defer_reconcile=True)

            poll_syms = [engine.active_position["symbol"]] if engine.active_position else engine.watchlist
            for sym in poll_syms:
                q = broker.get_quote(sym, engine.exchange, allow_rest=False)
                engine.on_live_tick(sym, q, now, now_mono=now_m, defer_reconcile=True)
                lq = engine.last_quotes.get(sym)
                if engine.feed_health.is_live(sym) and isinstance(lq, dict):
                    ltp = float(lq["ltp"])
                    ticks_by_sym[sym].append(ltp)
                    if candle_start_vol[sym] == 0.0:
                        candle_start_vol[sym] = float(lq.get("volume", 0.0) or 0.0)

            if engine.reconcile_required_after_outage or engine.startup_history_pending:
                engine.process_pending_reconciliation(now, now_mono=now_m)

            if engine.pending_limit is not None:
                engine.check_pending_limit_order(now, bar_closed=False)

            curr_bucket = current_candle_bucket(now)
            candle_closed = False
            closed_candle_ist = None

            if config.MODE.upper() == "SIMULATION":
                sim_ticks_in_bucket += 1
                if sim_ticks_in_bucket >= 4:
                    candle_closed = True
                    sim_ticks_in_bucket = 0
                    closed_candle_ist = _floor_3m_ist(now) + datetime.timedelta(minutes=3 * (loops // 4))
            elif curr_bucket != last_bucket:
                last_bucket = curr_bucket
                closed_candle_ist = bucket_start_ist
                bucket_start_ist = _floor_3m_ist(now)
                if discard_first_partial_bucket:
                    discard_first_partial_bucket = False
                    for s in engine.watchlist:
                        ticks_by_sym[s] = []
                else:
                    candle_closed = True

            if candle_closed:
                for sym in poll_syms:
                    tks = ticks_by_sym[sym]
                    if not tks:
                        continue
                    ticks_by_sym[sym] = []
                    lq = engine.last_quotes.get(sym) or {}
                    cur_vol = float(lq.get("volume", 0.0) or 0.0)
                    c_vol = max(100.0, cur_vol - candle_start_vol[sym]) if cur_vol > candle_start_vol[sym] else 35000.0
                    candle_start_vol[sym] = cur_vol
                    bar = Candle3m(
                        timestamp=closed_candle_ist or _floor_3m_ist(now),
                        open=tks[0],
                        high=max(tks),
                        low=min(tks),
                        close=tks[-1],
                        volume=c_vol,
                    )
                    engine.on_3m_bar_close(sym, bar, now_dt=now)

            loops += 1
            if config.MODE.upper() == "SIMULATION" and loops >= max_sim_loops:
                print(f"\n[SIMULATION COMPLETE] Ran {loops} simulation ticks cleanly.")
                break

            time.sleep(0.02 if config.MODE.upper() == "SIMULATION" else 1.5)
          except Exception as loop_exc:
            print(f"\n[LOOP EXCEPTION GUARD] Equity iteration error: {loop_exc} — preserving exposure & retrying in 5s.")
            try:
                engine._emit("LOOP_TRANSIENT_EXCEPTION", reject_reason=str(loop_exc), ts=_now_ist())
                engine.save_state(now_dt=_now_ist())
            except Exception:
                pass
            time.sleep(5.0)
    except KeyboardInterrupt:
        print("\n[USER INTERRUPT] Stopping Equity Sweep V2.1 Engine safely...")
    finally:
        broker.shutdown()


if __name__ == "__main__":
    is_headless = (
        "--headless" in sys.argv
        or "--auto" in sys.argv
        or "--sim" in sys.argv
        or os.getenv("HEADLESS") == "1"
        or getattr(config, "AUTO_START", False)
    )
    if is_headless and getattr(config, "DAILY_EQUITY_LOADED", False) and getattr(config, "EQUITY_WATCHLIST", None):
        run_equity_engine(
            custom_symbols=list(config.EQUITY_WATCHLIST),
            custom_direction=config.EQUITY_DIRECTION,
            headless=True,
        )
    else:
        run_equity_engine(headless=is_headless)
