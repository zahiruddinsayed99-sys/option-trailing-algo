from datetime import date, datetime
import json
import os
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import broker_adapter as root_broker_adapter
import config as root_config
from engines.liquidity_vwap.liquidity_tracker import LiquidityTracker
from engines.liquidity_vwap.models import (
    ActiveSweep,
    Candle,
    EngineConfig,
    EngineState,
    LiquidityType,
    Position,
)
from engines.options_momentum import screener as strike_screener


class SharedBrokerBridge:
    """
    Reuses the repository's shared OpenAlgo BrokerAdapter and strike_screener
    with MIN_DTE=2 dynamic rotation, >= 1.5s REST cooldown, and zero-quote abort guards.
    """

    def __init__(
        self,
        cfg: EngineConfig,
        root_broker: Optional[root_broker_adapter.BrokerAdapter] = None,
        offline_sim: bool = False,
    ):
        self.cfg = cfg
        self.offline_sim = offline_sim
        self._rest_lock = threading.Lock()
        self._last_rest_ts: float = 0.0

        if offline_sim:
            self.root_broker = None
        else:
            self.root_broker = root_broker if root_broker is not None else root_broker_adapter.BrokerAdapter()

    def _respect_rest_cooldown(self) -> None:
        if self.offline_sim or (self.root_broker is not None and self.root_broker.mode == "SIMULATION"):
            return
        now_m = time.monotonic()
        elapsed = now_m - self._last_rest_ts
        if elapsed < self.cfg.quote_cooldown_sec:
            time.sleep(self.cfg.quote_cooldown_sec - elapsed)
        self._last_rest_ts = time.monotonic()

    def ensure_subscribed(self, symbol: str, exchange: str) -> None:
        if self.root_broker is not None and not self.offline_sim:
            self.root_broker.ensure_subscribed(symbol, exchange)

    def select_active_index_and_expiry(
        self,
        expiry_map: Optional[Dict[str, date]] = None,
        today: Optional[date] = None,
        preferred_index: str = "AUTO",
    ) -> Tuple[str, date, int]:
        """
        Selects active index with DTE >= cfg.min_dte (default 2) rotating between SENSEX (BFO) and NIFTY (NFO).
        Uses explicit expiry_map when provided (deterministic testing), else strike_screener.resolve_active_index.
        """
        ref_today = today or date.today()

        if expiry_map is not None:
            for idx in self.cfg.supported_indices:
                exp = expiry_map.get(idx)
                if exp:
                    dte = (exp - ref_today).days
                    if dte >= self.cfg.min_dte:
                        return idx, exp, dte
            raise ValueError(f"No supported index meets MIN_DTE >= {self.cfg.min_dte} on {ref_today}")

        pref = (preferred_index or "AUTO").strip().upper()
        if pref in ("NIFTY", "SENSEX"):
            exch = "BFO" if pref == "SENSEX" else "NFO"
            if os.path.isfile(strike_screener.OPENALGO_DB_PATH):
                conn = strike_screener._open_symtoken_ro(strike_screener.OPENALGO_DB_PATH)
                try:
                    exps = strike_screener._query_index_expiries(conn, pref, exch, ref_today)
                finally:
                    conn.close()
                eligible = [e for e in exps if (e[0] - ref_today).days >= self.cfg.min_dte]
                chosen = eligible[0] if eligible else (exps[0] if exps else None)
                if chosen:
                    exp_dt, _, lot = chosen
                    if lot > 0:
                        self.cfg.lot_sizes[pref] = int(lot)
                    return pref, exp_dt, (exp_dt - ref_today).days

        if self.cfg.auto_index_rotation and os.path.isfile(strike_screener.OPENALGO_DB_PATH):
            resolved = strike_screener.resolve_active_index(
                db_path=strike_screener.OPENALGO_DB_PATH,
                min_dte=self.cfg.min_dte,
                today=ref_today,
            )
            idx = resolved["underlying"]
            exp_dt = resolved.get("expiry_date")
            dte = resolved.get("dte")
            lot = int(resolved.get("lot_size") or 0)
            if lot > 0:
                self.cfg.lot_sizes[idx] = lot
            if exp_dt is not None and dte is not None:
                return idx, exp_dt, int(dte)

        raise ValueError(f"Unable to resolve active index with MIN_DTE >= {self.cfg.min_dte} on {ref_today}")

    def build_atm_option_symbol(
        self, index_name: str, spot_price: float, expiry_str: str, option_type: str
    ) -> str:
        step = self.cfg.strike_step[index_name]
        atm_strike = int(round(spot_price / step) * step)
        candidate = f"{index_name}{expiry_str}{atm_strike}{option_type}"

        if self.offline_sim or not os.path.isfile(strike_screener.OPENALGO_DB_PATH):
            return candidate

        exchange = "BFO" if index_name == "SENSEX" else "NFO"
        try:
            conn = strike_screener._open_symtoken_ro(strike_screener.OPENALGO_DB_PATH)
            try:
                exact = conn.execute(
                    "SELECT symbol FROM symtoken WHERE exchange=? AND symbol=? LIMIT 1",
                    (exchange, candidate),
                ).fetchone()
                if exact:
                    return exact[0]

                rows = conn.execute(
                    """
                    SELECT symbol, strike, expiry
                    FROM symtoken
                    WHERE exchange=? AND name=? AND instrumenttype=?
                    """,
                    (exchange, index_name, option_type),
                ).fetchall()
            finally:
                conn.close()

            matching = []
            for sym, strike, exp_s in rows:
                exp_dt = strike_screener._parse_expiry_date(exp_s)
                if exp_dt and exp_dt.strftime("%d%b%y").upper() == expiry_str.upper() and strike is not None:
                    matching.append((abs(float(strike) - spot_price), sym))
            if matching:
                matching.sort(key=lambda x: x[0])
                return matching[0][1]
        except Exception:
            pass
        return candidate

    def is_rate_limited(self) -> bool:
        if self.offline_sim or self.root_broker is None:
            return False
        if hasattr(self.root_broker, "is_rate_limited"):
            return bool(self.root_broker.is_rate_limited())
        return False

    def fetch_ws_ltp(self, symbol: str, exchange: str) -> Optional[float]:
        """Passive in-memory WebSocket-only LTP check (zero REST traffic, no re-subscribe)."""
        if self.offline_sim or self.root_broker is None:
            return None
        if not getattr(self.root_broker, "ws_connected", False):
            return None
        ws_q = self.root_broker._try_ws_quote(symbol, exchange)
        if ws_q and float(ws_q.get("ltp", 0.0) or 0.0) > 0.0:
            return float(ws_q["ltp"])
        return None

    def fetch_live_ltp(
        self,
        symbol: str,
        exchange: str,
        fallback_sim_ltp: Optional[float] = None,
        for_order_entry: bool = False,
    ) -> float:
        """
        Fetches live LTP via WebSocket cache first, falling back to REST with >= 1.5s cooldown.
        Enforces zero-quote abort guard. Never uses stale cache when for_order_entry=True.
        """
        if self.offline_sim or self.root_broker is None or self.root_broker.mode == "SIMULATION":
            if fallback_sim_ltp is not None:
                ltp = float(fallback_sim_ltp or 0.0)
            elif self.root_broker is not None:
                q = self.root_broker.get_quote(
                    symbol, exchange, advance_sim=False, for_order_entry=for_order_entry
                )
                ltp = float((q or {}).get("ltp", 0.0) or 0.0)
            else:
                ltp = 0.0
            if ltp <= 0.0:
                raise ValueError(f"ABORT_ZERO_QUOTE: Invalid LTP ({ltp}) for {exchange}:{symbol}")
            return ltp

        # Primary: zero-REST OpenAlgo WebSocket cache
        self.root_broker.ensure_subscribed(symbol, exchange)
        ws_q = self.root_broker.get_quote(
            symbol, exchange, advance_sim=False, allow_rest=False, for_order_entry=for_order_entry
        )
        if ws_q and float(ws_q.get("ltp", 0.0) or 0.0) > 0.0:
            return float(ws_q["ltp"])

        # Fallback: strictly cooldown-guarded REST quote
        with self._rest_lock:
            self._respect_rest_cooldown()
            rest_q = self.root_broker.get_quote(
                symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=for_order_entry
            )

        ltp = float((rest_q or {}).get("ltp", 0.0) or 0.0)
        if ltp <= 0.0:
            raise ValueError(f"ABORT_ZERO_QUOTE: Invalid LTP ({ltp}) for {exchange}:{symbol}")
        return ltp

    def fetch_history_throttled(
        self, symbol: str, exchange: str, interval: str, start_date: str, end_date: str
    ) -> List[Dict]:
        """Fetches OpenAlgo historical candles while honoring the shared 1.5s REST cooldown."""
        if self.offline_sim or self.root_broker is None:
            return []
        with self._rest_lock:
            self._respect_rest_cooldown()
            return self.root_broker.fetch_intraday_history(
                symbol=symbol,
                exchange=exchange,
                interval=interval,
                start_date=start_date,
                end_date=end_date,
            )

    def place_entry_order(self, symbol: str, exchange: str, qty: int, ltp: float) -> Dict:
        if self.cfg.paper_mode or self.offline_sim or self.root_broker is None or self.root_broker.mode == "SIMULATION":
            return {
                "status": "PAPER_FILLED",
                "orderid": f"PAPER_{int(datetime.now().timestamp())}",
                "symbol": symbol,
                "qty": qty,
                "fill_price": ltp,
            }
        with self._rest_lock:
            self._respect_rest_cooldown()
            resp = self.root_broker.place_market_order(
                symbol, exchange, "BUY", qty, strategy=self.cfg.strategy_name, ltp=ltp
            )
        if not resp or resp.get("status") != "success":
            raise RuntimeError(f"Entry order failed for {exchange}:{symbol}: {resp}")
        return resp

    def place_exit_order(self, symbol: str, exchange: str, qty: int, ltp: float) -> Dict:
        if self.cfg.paper_mode or self.offline_sim or self.root_broker is None or self.root_broker.mode == "SIMULATION":
            return {
                "status": "PAPER_EXITED",
                "orderid": f"PAPER_EXIT_{int(datetime.now().timestamp())}",
                "symbol": symbol,
                "qty": qty,
                "fill_price": ltp,
            }
        with self._rest_lock:
            self._respect_rest_cooldown()
            resp = self.root_broker.place_market_order(
                symbol, exchange, "SELL", qty, strategy=self.cfg.strategy_name, ltp=ltp
            )
        if not resp or resp.get("status") != "success":
            raise RuntimeError(f"Exit order failed for {exchange}:{symbol}: {resp}")
        return resp

    def shutdown(self) -> None:
        if self.root_broker is not None:
            self.root_broker.shutdown()


class LiquidityVWAPEngine:
    """
    9-State Deterministic Engine for 1-Lot Liquidity Sweep + VWAP Strategy.
    States:
      IDLE -> PRE_MARKET_LEVELS_SET -> OPENING_COOLDOWN -> SCANNING_LIQUIDITY
      -> SWEEP_DETECTED -> AWAITING_1M_CONFIRMATION -> IN_POSITION -> BREAKEVEN_ARMED -> DAILY_HALT
    """

    def __init__(
        self,
        cfg: EngineConfig,
        broker: SharedBrokerBridge,
        index_name: str,
        expiry_str: str,
    ):
        self.cfg = cfg
        self.broker = broker
        self.index_name = index_name
        self.expiry_str = expiry_str
        self.opt_exchange = "NFO" if index_name == "NIFTY" else "BFO"

        self.state = EngineState.IDLE
        self.tracker = LiquidityTracker(
            index_name=index_name,
            fractal_n=cfg.fractal_lookback_n,
            min_sweep=cfg.sweep_min_points[index_name],
            max_sweep=cfg.sweep_max_points[index_name],
        )

        self.active_sweep: Optional[ActiveSweep] = None
        self.position: Optional[Position] = None
        self.closed_positions: List[Position] = []
        self.daily_full_sls: int = 0
        self.trade_counter: int = 0

        log_dir = os.path.dirname(cfg.telemetry_log_path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)

    def _log_event(self, event_type: str, payload: dict) -> None:
        record = {
            "ts": datetime.now().isoformat(),
            "mode": self.cfg.telemetry_mode_tag,
            "state": self.state.value,
            "index": self.index_name,
            "event": event_type,
            **payload,
        }
        with open(self.cfg.telemetry_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def initialize_pre_market(self, pdh: float, pdl: float, ts: datetime) -> None:
        self.tracker.set_previous_day_levels(pdh=pdh, pdl=pdl, ts=ts)
        self.state = EngineState.PRE_MARKET_LEVELS_SET
        self._log_event("PRE_MARKET_SET", {"pdh": pdh, "pdl": pdl})

    def on_1m_bar(self, candle: Candle, sim_option_ltp: Optional[float] = None) -> None:
        t = candle.timestamp.time()

        if self.state == EngineState.DAILY_HALT:
            return

        # Hard square-off at 15:15 IST
        if t >= self.cfg.hard_squareoff_time:
            if self.position is not None:
                self._exit_position(candle, "HARD_SQUAREOFF_1515", sim_option_ltp)
            self.state = EngineState.DAILY_HALT
            self._log_event("DAILY_HALT", {"reason": "SESSION_END"})
            return

        # Opening noise filter (09:15 - 09:30 IST)
        if self.cfg.market_open <= t < self.cfg.morning_window_start:
            self.tracker.on_1m_candle(candle, allow_fresh_marking=False)
            if self.state != EngineState.OPENING_COOLDOWN:
                self.state = EngineState.OPENING_COOLDOWN
                self._log_event("OPENING_COOLDOWN", {"bar": candle.timestamp.isoformat()})
            return

        # Update candles, VWAP, and Fresh Swing levels (allowed 09:30 - 13:30 IST)
        allow_fresh = self.cfg.morning_window_start <= t <= self.cfg.midday_marking_end
        is_new_bar = self.tracker.on_1m_candle(candle, allow_fresh_marking=allow_fresh)
        if not is_new_bar:
            return

        # Manage open position first
        if self.position is not None:
            self._manage_open_position(candle, sim_option_ltp)
            return

        # Check daily circuit breakers
        if (
            self.daily_full_sls >= self.cfg.max_daily_full_sls
            or len(self.closed_positions) >= self.cfg.max_daily_trades
        ):
            self.state = EngineState.DAILY_HALT
            self._log_event("CIRCUIT_BREAKER_HALT", {"full_sls": self.daily_full_sls})
            return

        # Determine active session liquidity targets
        if self.cfg.morning_window_start <= t <= self.cfg.morning_window_end:
            allowed_liq = [LiquidityType.PDH, LiquidityType.PDL]
        elif self.cfg.midday_marking_end <= t <= self.cfg.afternoon_window_end:
            allowed_liq = [LiquidityType.FRESH_SWING_HIGH, LiquidityType.FRESH_SWING_LOW]
        else:
            # 11:30 - 13:30 Midday Liquidity Formation Window (Mark only, no new entries)
            self.state = EngineState.SCANNING_LIQUIDITY
            return

        # State: AWAITING_1M_CONFIRMATION after a liquidity sweep
        if self.state == EngineState.AWAITING_1M_CONFIRMATION and self.active_sweep is not None:
            self._evaluate_1m_confirmation(candle, sim_option_ltp)
            return

        # State: SCANNING_LIQUIDITY
        self.state = EngineState.SCANNING_LIQUIDITY
        sweep = self.tracker.scan_for_sweep(candle, allowed_liq)
        if sweep is not None:
            self.active_sweep = sweep
            self.state = EngineState.SWEEP_DETECTED
            self._log_event(
                "SWEEP_DETECTED",
                {
                    "level_id": sweep.level.level_id,
                    "level_price": sweep.level.price,
                    "sweep_extreme": sweep.sweep_extreme,
                },
            )
            self.state = EngineState.AWAITING_1M_CONFIRMATION

    def check_open_position_tick(
        self, now_dt: datetime, spot_ltp: float, sim_option_ltp: Optional[float] = None
    ) -> None:
        """Evaluates open position on live ticks between 1m bar closes."""
        if self.position is None or self.state == EngineState.DAILY_HALT:
            return
        tick_candle = Candle(
            timestamp=now_dt,
            open=spot_ltp,
            high=spot_ltp,
            low=spot_ltp,
            close=spot_ltp,
            volume=0.0,
        )
        if now_dt.time() >= self.cfg.hard_squareoff_time:
            self._exit_position(tick_candle, "HARD_SQUAREOFF_1515", sim_option_ltp)
            self.state = EngineState.DAILY_HALT
            self._log_event("DAILY_HALT", {"reason": "SESSION_END"})
            return
        self._manage_open_position(tick_candle, sim_option_ltp)

    def _evaluate_1m_confirmation(self, candle: Candle, sim_option_ltp: Optional[float]) -> None:
        sweep = self.active_sweep
        assert sweep is not None

        if sweep.level.is_high:
            sweep.sweep_extreme = max(sweep.sweep_extreme, candle.high)
        else:
            sweep.sweep_extreme = min(sweep.sweep_extreme, candle.low)

        sweep.candles_elapsed += 1
        if sweep.candles_elapsed > self.cfg.sweep_expiry_candles:
            sweep.level.used = True
            self.active_sweep = None
            self.state = EngineState.SCANNING_LIQUIDITY
            self._log_event("SWEEP_EXPIRED", {"level_id": sweep.level.level_id})
            return

        if len(self.tracker.candles_1m) < 2 or self.tracker.vwap is None:
            return

        prev_candle = self.tracker.candles_1m[-2]
        vwap = self.tracker.vwap

        # Bearish Reversal (Put Buy): High swept -> Red candle closes below prior Green candle low + Price < VWAP
        if sweep.level.is_high:
            if prev_candle.is_green and candle.is_red and candle.close < prev_candle.low and candle.close < vwap:
                self._enter_trade(candle, option_type="PE", sweep=sweep, sim_option_ltp=sim_option_ltp)
        # Bullish Reversal (Call Buy): Low swept -> Green candle closes above prior Red candle high + Price > VWAP
        else:
            if prev_candle.is_red and candle.is_green and candle.close > prev_candle.high and candle.close > vwap:
                self._enter_trade(candle, option_type="CE", sweep=sweep, sim_option_ltp=sim_option_ltp)

    def _enter_trade(
        self, candle: Candle, option_type: str, sweep: ActiveSweep, sim_option_ltp: Optional[float]
    ) -> None:
        symbol = self.broker.build_atm_option_symbol(
            self.index_name, candle.close, self.expiry_str, option_type
        )
        qty = self.cfg.lot_sizes[self.index_name] * self.cfg.lots_per_trade

        try:
            opt_ltp = self.broker.fetch_live_ltp(
                symbol, self.opt_exchange, fallback_sim_ltp=sim_option_ltp, for_order_entry=True
            )
        except ValueError as exc:
            sweep.level.used = True
            self.active_sweep = None
            self.state = EngineState.SCANNING_LIQUIDITY
            self._log_event("ABORT_ZERO_QUOTE", {"symbol": symbol, "error": str(exc)})
            return

        buf = self.cfg.sl_wick_buffer_points[self.index_name]
        if option_type == "CE":
            idx_stop = sweep.sweep_extreme - buf
            idx_risk = max(candle.close - idx_stop, 5.0)
        else:
            idx_stop = sweep.sweep_extreme + buf
            idx_risk = max(idx_stop - candle.close, 5.0)

        opt_risk = round(idx_risk * 0.5, 2)
        if opt_risk / opt_ltp > self.cfg.max_chase_pct:
            sweep.level.used = True
            self.active_sweep = None
            self.state = EngineState.SCANNING_LIQUIDITY
            self._log_event("ABORT_CHASE_GUARD", {"symbol": symbol, "opt_risk": opt_risk, "opt_ltp": opt_ltp})
            return

        order = self.broker.place_entry_order(symbol, self.opt_exchange, qty, opt_ltp)
        fill_price = float(order.get("fill_price") or opt_ltp)

        self.trade_counter += 1
        self.position = Position(
            trade_id=f"T{self.trade_counter:02d}",
            index_name=self.index_name,
            option_symbol=symbol,
            option_type=option_type,
            qty=qty,
            entry_time=candle.timestamp,
            option_entry=fill_price,
            option_sl=round(fill_price - opt_risk, 2),
            option_target=round(fill_price + (opt_risk * self.cfg.target_r), 2),
            index_stop_level=idx_stop,
            risk_per_unit=opt_risk,
            liq_type=sweep.level.liq_type,
        )

        # Single-fire lock on swept level
        sweep.level.used = True
        self.active_sweep = None
        self.state = EngineState.IN_POSITION
        self._log_event(
            "ENTRY_FILLED",
            {
                "trade_id": self.position.trade_id,
                "symbol": symbol,
                "qty": qty,
                "entry": fill_price,
                "sl": self.position.option_sl,
                "target": self.position.option_target,
                "liq_type": sweep.level.liq_type.value,
            },
        )

    def _manage_open_position(self, candle: Candle, sim_option_ltp: Optional[float]) -> None:
        pos = self.position
        assert pos is not None

        try:
            curr_ltp = self.broker.fetch_live_ltp(
                pos.option_symbol, self.opt_exchange, fallback_sim_ltp=sim_option_ltp
            )
        except ValueError as exc:
            self._log_event("QUOTE_WARN", {"trade_id": pos.trade_id, "error": str(exc)})
            return

        # 1. Check 1:1.5R Cost-to-Cost Breakeven Trigger
        be_trigger_price = pos.option_entry + (pos.risk_per_unit * self.cfg.breakeven_trigger_r)
        if not pos.breakeven_armed and curr_ltp >= be_trigger_price:
            pos.option_sl = pos.option_entry
            pos.breakeven_armed = True
            self.state = EngineState.BREAKEVEN_ARMED
            self._log_event(
                "BREAKEVEN_ARMED_1_5R",
                {"trade_id": pos.trade_id, "new_sl": pos.option_sl, "curr_ltp": curr_ltp},
            )

        # 2. Check Stop-Loss (Option SL or Index Wick Extreme invalidated)
        index_sl_hit = (
            (pos.option_type == "CE" and candle.low <= pos.index_stop_level)
            or (pos.option_type == "PE" and candle.high >= pos.index_stop_level)
        )
        if curr_ltp <= pos.option_sl or index_sl_hit:
            reason = "BREAKEVEN_STOP" if pos.breakeven_armed else "FULL_STOP_LOSS"
            self._exit_position(candle, reason, curr_ltp, pre_fetched_ltp=curr_ltp)
            return

        # 3. Check Target Hit
        if curr_ltp >= pos.option_target:
            self._exit_position(candle, "TARGET_3R_HIT", curr_ltp, pre_fetched_ltp=curr_ltp)

    def _exit_position(
        self,
        candle: Candle,
        reason: str,
        sim_option_ltp: Optional[float],
        pre_fetched_ltp: Optional[float] = None,
    ) -> None:
        pos = self.position
        assert pos is not None

        if pre_fetched_ltp is not None and pre_fetched_ltp > 0:
            exit_ltp = float(pre_fetched_ltp)
        else:
            try:
                exit_ltp = self.broker.fetch_live_ltp(
                    pos.option_symbol, self.opt_exchange, fallback_sim_ltp=sim_option_ltp
                )
            except ValueError:
                exit_ltp = pos.option_entry

        order = self.broker.place_exit_order(pos.option_symbol, self.opt_exchange, pos.qty, exit_ltp)
        fill_exit = float(order.get("fill_price") or exit_ltp)

        pos.exit_time = candle.timestamp
        pos.option_exit = fill_exit
        pos.exit_reason = reason
        pos.realized_pnl = round((fill_exit - pos.option_entry) * pos.qty, 2)

        if reason == "FULL_STOP_LOSS":
            self.daily_full_sls += 1

        self.closed_positions.append(pos)
        self.position = None
        self.state = (
            EngineState.DAILY_HALT
            if self.daily_full_sls >= self.cfg.max_daily_full_sls
            else EngineState.SCANNING_LIQUIDITY
        )
        self._log_event(
            "POSITION_CLOSED",
            {
                "trade_id": pos.trade_id,
                "symbol": pos.option_symbol,
                "reason": reason,
                "entry": pos.option_entry,
                "exit": fill_exit,
                "pnl": pos.realized_pnl,
                "daily_full_sls": self.daily_full_sls,
            },
        )
