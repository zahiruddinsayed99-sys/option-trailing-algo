from datetime import date, datetime, timedelta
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
from engines.common.feed_health import (
    _parse_ts_ist,
    _verify_protective_exit,
    is_cross_process_rate_limited,
)
from engines.common.lifecycle import IST, EnginePhase, EngineSubstate, TelemetryWriter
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
        self.sim_strike_quotes: Dict[str, float] = {}
        self.sim_option_candles: Dict[str, List[Dict]] = {}
        self.sim_option_vwap: Optional[float] = None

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
                        self.cfg.lot_sizes[idx] = root_config.get_lot_size(
                            idx,
                            expiry_date=exp,
                            db_lotsize=self.cfg.lot_sizes.get(idx),
                            ref_today=ref_today,
                        )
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
                    self.cfg.lot_sizes[pref] = root_config.get_lot_size(
                        pref, expiry_date=exp_dt, db_lotsize=lot, ref_today=ref_today
                    )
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
            if exp_dt is not None:
                self.cfg.lot_sizes[idx] = root_config.get_lot_size(
                    idx, expiry_date=exp_dt, db_lotsize=lot, ref_today=ref_today
                )
            elif lot > 0:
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

    def list_option_strikes_near_atm(
        self,
        index_name: str,
        spot_price: float,
        expiry_str: str,
        option_type: str,
        max_strikes: int = 12,
    ) -> List[Tuple[float, str]]:
        """Returns [(strike, symbol), ...] sorted closest-to-ATM first."""
        step = self.cfg.strike_step[index_name]
        atm_strike = int(round(spot_price / step) * step)
        exchange = "BFO" if index_name == "SENSEX" else "NFO"

        if not self.offline_sim and os.path.isfile(strike_screener.OPENALGO_DB_PATH):
            try:
                conn = strike_screener._open_symtoken_ro(strike_screener.OPENALGO_DB_PATH)
                try:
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
                        matching.append((abs(float(strike) - spot_price), float(strike), sym))
                if matching:
                    matching.sort(key=lambda x: x[0])
                    return [(st, sym) for _, st, sym in matching[:max_strikes]]
            except Exception:
                pass

        # Fallback / offline_sim strike ladder around ATM sorted closest-to-ATM first
        offsets = [0]
        for k in range(1, max_strikes):
            offsets.extend([k, -k])
        candidates = []
        seen = set()
        for off in offsets:
            st = float(atm_strike + off * step)
            if st <= 0 or st in seen:
                continue
            seen.add(st)
            sym = f"{index_name}{expiry_str}{int(st)}{option_type}"
            candidates.append((abs(st - spot_price), st, sym))
            if len(candidates) >= max_strikes:
                break
        candidates.sort(key=lambda x: x[0])
        return [(st, sym) for _, st, sym in candidates]

    def select_option_strike_in_capital_band(
        self,
        index_name: str,
        spot_price: float,
        expiry_str: str,
        option_type: str,
        qty: int,
        min_cap: float = 4000.0,
        max_cap: float = 5500.0,
        sim_option_ltp: Optional[float] = None,
    ) -> Optional[Tuple[str, float]]:
        """
        Selects the closest-to-ATM option strike whose capital/lot (`ltp * qty`)
        lies strictly inside `[min_cap, max_cap]` (default ₹4,000-₹5,500/lot).
        """
        opt_exchange = "BFO" if index_name == "SENSEX" else "NFO"
        candidates = self.list_option_strikes_near_atm(
            index_name=index_name,
            spot_price=spot_price,
            expiry_str=expiry_str,
            option_type=option_type,
        )
        if not candidates:
            return None

        if self.offline_sim or self.root_broker is None or self.root_broker.mode == "SIMULATION":
            if self.sim_strike_quotes:
                for _, sym in candidates:
                    ltp = float(self.sim_strike_quotes.get(sym, 0.0) or 0.0)
                    if ltp > 0.0 and float(min_cap) <= (ltp * qty) <= float(max_cap):
                        return sym, ltp
                return None
            if sim_option_ltp is not None:
                ltp = float(sim_option_ltp or 0.0)
                if ltp > 0.0 and float(min_cap) <= (ltp * qty) <= float(max_cap):
                    return candidates[0][1], ltp
                return None
            for _, sym in candidates:
                try:
                    ltp = self.fetch_live_ltp(sym, opt_exchange, for_order_entry=True)
                    if float(min_cap) <= (ltp * qty) <= float(max_cap):
                        return sym, ltp
                except ValueError:
                    continue
            return None

        # Live/Paper OpenAlgo mode: single batched multiquotes lookup (respecting cooldown & 429 guard)
        sym_list = [sym for _, sym in candidates]
        mq_map = {}
        if not self.is_rate_limited():
            with self._rest_lock:
                self._respect_rest_cooldown()
                mq_map = self.root_broker.get_multiquotes(sym_list, exchange=opt_exchange) or {}

        is_analyze = bool(
            getattr(self.root_broker, "is_analyze_or_paper_mode", None)
            and self.root_broker.is_analyze_or_paper_mode(strategy=self.cfg.strategy_name)
        )

        for _, sym in candidates:
            q = mq_map.get(sym)
            if not q:
                q = self.root_broker.get_quote(
                    sym, opt_exchange, advance_sim=False, allow_rest=False, for_order_entry=True
                )
            if not isinstance(q, dict) or q.get("stale_cache"):
                continue
            ltp = float(q.get("ltp", 0.0) or 0.0)
            if ltp <= 0.0:
                continue
            valid_depth = bool(q.get("valid_depth", False))
            if not valid_depth and not is_analyze:
                continue
            cap_val = ltp * qty
            if float(min_cap) <= cap_val <= float(max_cap):
                return sym, ltp
        return None

    def fetch_option_vwap(
        self,
        symbol: str,
        exchange: str,
        today_date: date,
        fallback_ltp: Optional[float] = None,
    ) -> Tuple[Optional[float], Optional[float]]:
        """
        Computes real volume-weighted Option VWAP on the chosen strike chart and returns (opt_close, opt_vwap).
        """
        candles = self.sim_option_candles.get(symbol)
        if candles is None and self.offline_sim:
            if self.sim_option_vwap is not None:
                return fallback_ltp, float(self.sim_option_vwap)
            return None, None

        if candles is None:
            today_str = today_date.strftime("%Y-%m-%d")
            if self.is_rate_limited():
                return None, None
            candles = self.fetch_history_throttled(
                symbol=symbol,
                exchange=exchange,
                interval="1m",
                start_date=today_str,
                end_date=today_str,
            )
            if not candles and not self.is_rate_limited():
                candles = self.fetch_history_throttled(
                    symbol=symbol,
                    exchange=exchange,
                    interval="3m",
                    start_date=today_str,
                    end_date=today_str,
                )

        if not candles:
            return None, None

        today_str = today_date.strftime("%Y-%m-%d")
        sum_pv = 0.0
        sum_vol = 0.0
        last_close = None
        for c in candles:
            ts_s = str(c.get("timestamp", ""))
            if ts_s and not (ts_s.startswith(today_str) or ts_s.startswith(today_date.strftime("%d-%m-%Y"))):
                continue
            h = float(c.get("high", 0.0) or 0.0)
            l = float(c.get("low", 0.0) or 0.0)
            cl = float(c.get("close", 0.0) or 0.0)
            vol = float(c.get("volume", 0.0) or 0.0)
            if cl <= 0.0:
                continue
            last_close = cl
            if vol > 0.0 and h > 0.0 and l > 0.0:
                typ_px = (h + l + cl) / 3.0
                sum_pv += typ_px * vol
                sum_vol += vol

        if sum_vol <= 0.0 or last_close is None:
            return None, None
        opt_vwap = round(sum_pv / sum_vol, 2)
        eff_close = float(fallback_ltp) if (fallback_ltp is not None and fallback_ltp > 0) else last_close
        return eff_close, opt_vwap

    def is_rate_limited(self) -> bool:
        if self.offline_sim or self.root_broker is None:
            return False
        if getattr(self.root_broker, "mode", "").upper() != "SIMULATION" and is_cross_process_rate_limited():
            return True
        if hasattr(self.root_broker, "is_rate_limited"):
            return bool(self.root_broker.is_rate_limited())
        return False

    def get_orderbook(self) -> Optional[List[Dict]]:
        if self.offline_sim or self.root_broker is None or not hasattr(self.root_broker, "get_orderbook"):
            return None
        with self._rest_lock:
            self._respect_rest_cooldown()
            return self.root_broker.get_orderbook()

    def get_positions(self) -> Optional[List[Dict]]:
        if self.offline_sim or self.root_broker is None or not hasattr(self.root_broker, "get_positions"):
            return None
        with self._rest_lock:
            self._respect_rest_cooldown()
            return self.root_broker.get_positions()

    def cancel_order(self, orderid: str) -> Dict:
        if self.offline_sim or self.root_broker is None or not hasattr(self.root_broker, "cancel_order"):
            return {"status": "error", "message": "cancel_order unavailable"}
        with self._rest_lock:
            self._respect_rest_cooldown()
            return self.root_broker.cancel_order(orderid, strategy=self.cfg.strategy_name)

    def _find_open_order(self, symbol: str, exchange: str, action: str) -> Optional[Dict]:
        orders = self.get_orderbook()
        if not isinstance(orders, list):
            return None
        sym_u = symbol.strip().upper()
        exch_u = exchange.strip().upper()
        act_u = action.strip().upper()
        for o in orders:
            if not isinstance(o, dict):
                continue
            st = str(o.get("order_status") or "").strip().lower()
            if st not in ("open", "pending", "partial", "trigger pending"):
                continue
            if (
                str(o.get("symbol") or "").strip().upper() == sym_u
                and str(o.get("exchange") or exch_u).strip().upper() == exch_u
                and str(o.get("action") or "").strip().upper() == act_u
            ):
                return o
        return None

    def fetch_ws_ltp(self, symbol: str, exchange: str) -> Optional[float]:
        """Passive in-memory WebSocket-only LTP check (zero REST traffic, no re-subscribe)."""
        if self.offline_sim or self.root_broker is None:
            return None
        ws_ok = (
            self.root_broker.is_ws_healthy()
            if hasattr(self.root_broker, "is_ws_healthy")
            else bool(getattr(self.root_broker, "ws_connected", False))
        )
        if not ws_ok:
            return None
        ws_q = self.root_broker._try_ws_quote(symbol, exchange)
        if ws_q and float(ws_q.get("ltp", 0.0) or 0.0) > 0.0:
            return float(ws_q["ltp"])
        return None

    def _validate_live_quote(
        self,
        q: Optional[Dict],
        *,
        for_order_entry: bool = False,
        now_dt: Optional[datetime] = None,
    ) -> Tuple[bool, float, str]:
        if not isinstance(q, dict):
            return False, 0.0, "non_dict"
        raw_ltp = q.get("ltp")
        if isinstance(raw_ltp, bool) or raw_ltp is None:
            return False, 0.0, "missing_ltp"
        try:
            ltp = float(raw_ltp)
        except (TypeError, ValueError):
            return False, 0.0, "non_numeric_ltp"
        if ltp <= 0.0 or ltp != ltp or ltp == float("inf"):
            return False, 0.0, f"invalid_ltp({ltp})"

        if for_order_entry:
            if q.get("stale_cache"):
                return False, 0.0, "stale_cache"
            if q.get("quote_age_sec") is not None:
                try:
                    if float(q["quote_age_sec"]) >= self.cfg.quote_freshness_max_age_sec:
                        return False, 0.0, "stale_quote_age"
                except (TypeError, ValueError):
                    return False, 0.0, "invalid_quote_age"
            raw_ts = q.get("exchange_ts") or q.get("timestamp") or q.get("ltt")
            if raw_ts not in (None, ""):
                ref_ist = now_dt if now_dt is not None else datetime.now(IST)
                ref_ist = ref_ist.replace(tzinfo=IST) if ref_ist.tzinfo is None else ref_ist.astimezone(IST)
                ex_ts = _parse_ts_ist(raw_ts, ref_ist=ref_ist)
                if ex_ts is None:
                    return False, 0.0, "invalid_timestamp"
                age = (ref_ist - ex_ts).total_seconds()
                if age < -self.cfg.quote_future_skew_max_sec:
                    return False, 0.0, f"future_timestamp({age:.1f}s)"
                if age >= self.cfg.quote_freshness_max_age_sec:
                    return False, 0.0, f"stale_timestamp({age:.1f}s)"
            elif self.cfg.require_quote_timestamp_for_entry:
                return False, 0.0, "missing_timestamp"

        return True, ltp, "ok"

    def fetch_live_ltp(
        self,
        symbol: str,
        exchange: str,
        fallback_sim_ltp: Optional[float] = None,
        for_order_entry: bool = False,
        now_dt: Optional[datetime] = None,
    ) -> float:
        """
        Fetches live LTP via WebSocket cache first, falling back to REST with >= 1.5s cooldown.
        Enforces zero-quote, stale-cache, and timestamp freshness guards when for_order_entry=True.
        """
        if self.offline_sim or self.root_broker is None or self.root_broker.mode == "SIMULATION":
            if fallback_sim_ltp is not None:
                ltp = float(fallback_sim_ltp or 0.0)
                ok = ltp > 0.0
                reason = "ok" if ok else f"invalid_ltp({ltp})"
            elif self.root_broker is not None:
                q = self.root_broker.get_quote(
                    symbol, exchange, advance_sim=False, for_order_entry=for_order_entry
                )
                ok, ltp, reason = self._validate_live_quote(
                    q, for_order_entry=for_order_entry, now_dt=now_dt
                )
            else:
                ok, ltp, reason = False, 0.0, "no_broker"
            if not ok or ltp <= 0.0:
                raise ValueError(f"ABORT_ZERO_QUOTE: Invalid LTP ({ltp}, {reason}) for {exchange}:{symbol}")
            return ltp

        # Primary: zero-REST OpenAlgo WebSocket cache
        self.root_broker.ensure_subscribed(symbol, exchange)
        ws_q = self.root_broker.get_quote(
            symbol, exchange, advance_sim=False, allow_rest=False, for_order_entry=for_order_entry
        )
        ok_ws, ws_ltp, _ = self._validate_live_quote(
            ws_q, for_order_entry=for_order_entry, now_dt=now_dt
        )
        if ok_ws and ws_ltp > 0.0:
            return ws_ltp

        # Fallback: strictly cooldown-guarded REST quote
        if self.is_rate_limited():
            raise ValueError(f"ABORT_ZERO_QUOTE: Rate-limited with stale/missing quote for {exchange}:{symbol}")

        with self._rest_lock:
            self._respect_rest_cooldown()
            rest_q = self.root_broker.get_quote(
                symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=for_order_entry
            )

        ok_rest, ltp, reason = self._validate_live_quote(
            rest_q, for_order_entry=for_order_entry, now_dt=now_dt
        )
        if not ok_rest or ltp <= 0.0:
            raise ValueError(f"ABORT_ZERO_QUOTE: Invalid LTP ({ltp}, {reason}) for {exchange}:{symbol}")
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
        existing = self._find_open_order(symbol, exchange, "BUY")
        if existing is not None:
            return {
                "status": "duplicate_blocked",
                "orderid": str(existing.get("orderid") or ""),
                "symbol": symbol,
                "existing_order": existing,
            }
        with self._rest_lock:
            self._respect_rest_cooldown()
            resp = self.root_broker.place_market_order(
                symbol, exchange, "BUY", qty, strategy=self.cfg.strategy_name, ltp=ltp
            )
        if not resp or resp.get("status") != "success":
            return {
                "status": "submission_unknown",
                "orderid": str((resp or {}).get("orderid") or "") if isinstance(resp, dict) else "",
                "symbol": symbol,
                "qty": qty,
                "fill_price": 0.0,
                "raw_resp": resp,
            }
        return resp

    def reconcile_entry_order(
        self, order_resp: Dict, symbol: str, exchange: str, requested_qty: int, fallback_ltp: float
    ) -> Tuple[str, int, float, str]:
        """Reconciles entry order against broker orderbook and positionbook (handles lost responses & partial fills)."""
        oid = str(order_resp.get("orderid") or "").strip()
        if order_resp.get("status") == "duplicate_blocked":
            return "DUPLICATE", 0, 0.0, oid

        default_px = float(order_resp.get("fill_price") or fallback_ltp)
        if (
            self.cfg.paper_mode
            or self.offline_sim
            or self.root_broker is None
            or self.root_broker.mode == "SIMULATION"
        ):
            if order_resp.get("status") == "submission_unknown":
                return "UNKNOWN", 0, 0.0, oid
            return "FILLED", int(order_resp.get("qty") or requested_qty), default_px, oid

        if not hasattr(self.root_broker, "get_orderbook"):
            return "UNKNOWN", 0, 0.0, oid

        orders = self.get_orderbook()
        if not isinstance(orders, list):
            return "UNKNOWN", 0, 0.0, oid

        if not oid:
            # Ambiguous response without orderid: check positions + recent BUY orderbook rows
            sym_u = symbol.strip().upper()
            exch_u = exchange.strip().upper()
            positions = self.get_positions()
            if isinstance(positions, list):
                for p in positions:
                    if (
                        isinstance(p, dict)
                        and str(p.get("symbol") or "").strip().upper() == sym_u
                        and str(p.get("exchange") or exch_u).strip().upper() == exch_u
                    ):
                        p_qty = int(float(p.get("quantity") or p.get("netqty") or p.get("net_quantity") or 0))
                        if p_qty > 0:
                            p_px = float(p.get("average_price") or p.get("avg_price") or fallback_ltp)
                            return ("PARTIAL_FILLED" if p_qty < requested_qty else "FILLED"), p_qty, p_px, "RECONCILED_POS"
            matched = next(
                (
                    o for o in orders
                    if isinstance(o, dict)
                    and str(o.get("symbol") or "").strip().upper() == sym_u
                    and str(o.get("exchange") or exch_u).strip().upper() == exch_u
                    and str(o.get("action") or "").strip().upper() == "BUY"
                ),
                None,
            )
            if matched is None:
                return "UNKNOWN", 0, 0.0, oid
            oid = str(matched.get("orderid") or "")
        else:
            matched = next((o for o in orders if isinstance(o, dict) and str(o.get("orderid", "")) == oid), None)
            if matched is None:
                return "UNKNOWN", 0, 0.0, oid

        st = str(matched.get("order_status") or "").strip().lower()
        filled = int(matched.get("filled_quantity", 0) or 0)
        avg_px = float(matched.get("average_price") or default_px)

        if st in ("complete", "completed", "filled", "executed", "traded"):
            eff_qty = filled if filled > 0 else requested_qty
            tag = "PARTIAL_FILLED" if eff_qty < requested_qty else "FILLED"
            return tag, eff_qty, avg_px, oid

        if st in ("open", "pending", "partial", "trigger pending"):
            cancel_resp = self.cancel_order(oid)
            orders2 = self.get_orderbook()
            if isinstance(orders2, list):
                matched2 = next((o for o in orders2 if isinstance(o, dict) and str(o.get("orderid", "")) == oid), None)
                if matched2:
                    filled = int(matched2.get("filled_quantity", filled) or filled)
                    avg_px = float(matched2.get("average_price") or avg_px)
            elif isinstance(cancel_resp, dict) and cancel_resp.get("filled_quantity") is not None:
                filled = int(cancel_resp.get("filled_quantity") or filled)
                avg_px = float(cancel_resp.get("average_price") or avg_px)
            if filled > 0:
                return "PARTIAL_FILLED", filled, avg_px, oid
            return "UNFILLED", 0, 0.0, oid

        if filled > 0:
            return "PARTIAL_FILLED", filled, avg_px, oid
        return "UNFILLED", 0, 0.0, oid

    def place_exit_order(
        self, symbol: str, exchange: str, qty: int, ltp: float, action: str = "SELL"
    ) -> Dict:
        act_u = str(action or "SELL").strip().upper()
        if self.cfg.paper_mode or self.offline_sim or self.root_broker is None or self.root_broker.mode == "SIMULATION":
            return {
                "status": "PAPER_EXITED",
                "orderid": f"PAPER_EXIT_{int(datetime.now().timestamp())}",
                "symbol": symbol,
                "qty": qty,
                "fill_price": ltp,
            }
        existing = self._find_open_order(symbol, exchange, act_u)
        if existing is not None:
            return {
                "status": "success",
                "orderid": str(existing.get("orderid") or ""),
                "symbol": symbol,
                "qty": qty,
                "fill_price": float(existing.get("average_price") or ltp or 0.0),
                "duplicate_existing": True,
            }
        with self._rest_lock:
            self._respect_rest_cooldown()
            resp = self.root_broker.place_market_order(
                symbol,
                exchange,
                act_u,
                qty,
                strategy=self.cfg.strategy_name,
                ltp=(ltp if ltp and ltp > 0 else None),
            )
        if not isinstance(resp, dict) or resp.get("status") != "success" or not str(resp.get("orderid") or "").strip():
            raise RuntimeError(f"AMBIGUOUS_SUBMISSION: Exit order response unclear/failed for {exchange}:{symbol}: {resp}")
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
            mss_displacement_pct=cfg.mss_displacement_pct,
        )

        self.active_sweep: Optional[ActiveSweep] = None
        self.position: Optional[Position] = None
        self.recovered_positions: List[Position] = []
        self.closed_positions: List[Position] = []
        self.daily_full_sls: int = 0
        self.daily_realized_pnl: float = 0.0
        self.trade_counter: int = 0
        self._last_valid_option_ltp: Optional[float] = None
        self._last_valid_option_quote_ts: Optional[datetime] = None
        self._spot_outage_since: Optional[datetime] = None
        self._spot_outage_warned: bool = False
        self._daily_halt_reason: Optional[str] = None
        self._entry_blocked_unreconciled: bool = False
        self._afternoon_mss_pruned_key: Optional[Tuple[str, str]] = None
        self.telemetry = TelemetryWriter(
            log_path=cfg.telemetry_log_path,
            engine="liquidity_vwap",
            mode=cfg.telemetry_mode_tag,
        )

        log_dir = os.path.dirname(cfg.telemetry_log_path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)

    @staticmethod
    def _as_ist(dt: Optional[datetime]) -> datetime:
        if dt is None:
            return datetime.now(IST)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IST)
        return dt.astimezone(IST)

    def _record_valid_option_quote(self, ltp: float, ts: Optional[datetime] = None) -> None:
        self._last_valid_option_ltp = float(ltp)
        self._last_valid_option_quote_ts = self._as_ist(ts)

    @property
    def has_unresolved_exposure(self) -> bool:
        return bool(self.position is not None or self.recovered_positions)

    def _to_canonical_lifecycle(
        self,
        *,
        phase_override: Optional[EnginePhase] = None,
        substate_override: Optional[EngineSubstate] = None,
        ts: Optional[datetime] = None,
    ) -> Tuple[EnginePhase, Optional[EngineSubstate]]:
        """Maps internal EngineState losslessly onto canonical 7-state EnginePhase + EngineSubstate."""
        if phase_override is not None:
            return phase_override, substate_override

        st = self.state
        if st in (EngineState.IDLE, EngineState.PRE_MARKET_LEVELS_SET):
            return EnginePhase.PRE_MARKET_INIT, None
        if st == EngineState.OPENING_COOLDOWN:
            return EnginePhase.STRUCTURE_OBSERVE, None
        if st == EngineState.SCANNING_LIQUIDITY:
            ref_t = (ts or datetime.now(IST)).time()
            if self.cfg.morning_window_end <= ref_t < self.cfg.midday_marking_end:
                return EnginePhase.STRUCTURE_OBSERVE, None
            return EnginePhase.HUNTING_SETUP, None
        if st in (EngineState.SWEEP_DETECTED, EngineState.AWAITING_1M_CONFIRMATION):
            return EnginePhase.SETUP_ARMED, EngineSubstate.AWAITING_RECLAIM
        if st in (EngineState.IN_POSITION, EngineState.EXIT_SUBMISSION_UNKNOWN):
            return EnginePhase.IN_POSITION, (
                EngineSubstate.BREAKEVEN
                if (self.position is not None and self.position.breakeven_armed)
                else EngineSubstate.INITIAL_SL
            )
        if st == EngineState.BREAKEVEN_ARMED:
            return EnginePhase.IN_POSITION, EngineSubstate.BREAKEVEN
        if st == EngineState.RECOVERY_REQUIRED:
            if self.has_unresolved_exposure:
                return EnginePhase.IN_POSITION, EngineSubstate.INITIAL_SL
            return EnginePhase.SESSION_HANDOVER, EngineSubstate.DAILY_HALT
        # EngineState.DAILY_HALT
        if self._daily_halt_reason == "SESSION_END":
            return EnginePhase.SESSION_HANDOVER, None
        return EnginePhase.SESSION_HANDOVER, EngineSubstate.DAILY_HALT

    def _log_event(
        self,
        event_type: str,
        payload: dict,
        *,
        phase_override: Optional[EnginePhase] = None,
        substate_override: Optional[EngineSubstate] = None,
        reject_reason: Optional[str] = None,
        symbol: Optional[str] = None,
        direction: Optional[str] = None,
        mfe_r: float = 0.0,
        mae_r: float = 0.0,
        pnl_net: float = 0.0,
        ts: Optional[datetime] = None,
    ) -> None:
        phase, substate = self._to_canonical_lifecycle(
            phase_override=phase_override,
            substate_override=substate_override,
            ts=ts,
        )
        eff_symbol = symbol if symbol is not None else payload.get("symbol")
        extra = {
            "index": self.index_name,
            "legacy_state": self.state.value,
            **payload,
        }
        self.telemetry.emit(
            state=phase,
            substate=substate,
            event=event_type,
            symbol=eff_symbol,
            direction=direction,
            daily_pnl=self.daily_realized_pnl,
            reject_reason=reject_reason,
            mfe_r=mfe_r,
            mae_r=mae_r,
            pnl_net=pnl_net,
            ts=ts,
            extra=extra,
        )

    @staticmethod
    def _serialize_position(p: Position, opt_exchange: str) -> Dict:
        return {
            "trade_id": p.trade_id,
            "index_name": p.index_name,
            "option_symbol": p.option_symbol,
            "opt_exchange": opt_exchange,
            "option_type": p.option_type,
            "qty": p.qty,
            "original_qty": p.original_qty if p.original_qty > 0 else p.qty,
            "side": p.side,
            "entry_time": p.entry_time.isoformat(),
            "option_entry": p.option_entry,
            "option_sl": p.option_sl,
            "option_target": p.option_target,
            "index_stop_level": p.index_stop_level,
            "risk_per_unit": p.risk_per_unit,
            "liq_type": p.liq_type.value,
            "breakeven_armed": p.breakeven_armed,
            "orderid": p.orderid,
            "exit_orderid": p.exit_orderid,
            "realized_gross_accrued": p.realized_gross_accrued,
            "exited_qty_accrued": p.exited_qty_accrued,
            "accounted_exit_fills": dict(p.accounted_exit_fills),
            "mfe_r": p.mfe_r,
            "mae_r": p.mae_r,
            "exit_verification_pending": p.exit_verification_pending,
            "exit_submission_unknown": p.exit_submission_unknown,
            "exit_reason": p.exit_reason,
            "option_exit": p.option_exit,
        }

    def _deserialize_position(self, data: Dict, ref: datetime, override_signed_qty: Optional[int] = None) -> Position:
        sym = str(data["option_symbol"]).strip().upper()
        saved_qty = int(data.get("qty", 0) or 0)
        orig_qty = int(data.get("original_qty") or saved_qty or abs(override_signed_qty or 0))
        if override_signed_qty is not None:
            eff_qty = abs(int(override_signed_qty))
            eff_side = "SHORT" if int(override_signed_qty) < 0 else str(data.get("side") or "LONG")
        else:
            eff_qty = saved_qty
            eff_side = str(data.get("side") or "LONG")
        liq_val = str(data.get("liq_type", LiquidityType.PDL.value))
        try:
            liq_t = LiquidityType(liq_val)
        except ValueError:
            liq_t = LiquidityType.PDL
        entry_ts = ref
        try:
            entry_ts = datetime.fromisoformat(str(data.get("entry_time")))
        except Exception:
            pass
        acc_fills = data.get("accounted_exit_fills") or {}
        return Position(
            trade_id=str(data.get("trade_id") or f"T{max(1, self.trade_counter):02d}"),
            index_name=self.index_name,
            option_symbol=sym,
            option_type=str(data.get("option_type") or ("PE" if sym.endswith("PE") else "CE")),
            qty=eff_qty,
            original_qty=orig_qty,
            side=eff_side,
            entry_time=entry_ts,
            option_entry=float(data.get("option_entry", 0.0)),
            option_sl=float(data.get("option_sl", 0.0)),
            option_target=float(data.get("option_target", 0.0)),
            index_stop_level=float(data.get("index_stop_level", 0.0)),
            risk_per_unit=float(data.get("risk_per_unit", 0.0)),
            liq_type=liq_t,
            breakeven_armed=bool(data.get("breakeven_armed", False)),
            orderid=str(data.get("orderid") or ""),
            exit_orderid=str(data.get("exit_orderid") or ""),
            realized_gross_accrued=float(data.get("realized_gross_accrued", 0.0)),
            exited_qty_accrued=int(data.get("exited_qty_accrued", 0) or 0),
            accounted_exit_fills={str(k): int(v) for k, v in acc_fills.items()},
            mfe_r=float(data.get("mfe_r", 0.0)),
            mae_r=float(data.get("mae_r", 0.0)),
            exit_verification_pending=bool(data.get("exit_verification_pending", False)),
            exit_submission_unknown=bool(data.get("exit_submission_unknown", False)),
            exit_reason=data.get("exit_reason"),
            option_exit=data.get("option_exit"),
        )

    def save_state(self, now_dt: Optional[datetime] = None) -> None:
        """Persists daily runtime state atomically for restart recovery and orphan protection."""
        if not self.cfg.state_path:
            return
        ref = now_dt or datetime.now(IST)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=IST)
        else:
            ref = ref.astimezone(IST)

        pos_payload = (
            self._serialize_position(self.position, self.opt_exchange)
            if self.position is not None
            else None
        )
        rec_payload = [
            self._serialize_position(rp, self.opt_exchange)
            for rp in self.recovered_positions
        ]

        payload = {
            "date": ref.date().strftime("%Y-%m-%d"),
            "updated_at": ref.isoformat(),
            "index_name": self.index_name,
            "expiry_str": self.expiry_str,
            "state": self.state.value,
            "daily_halt_reason": self._daily_halt_reason,
            "daily_realized_pnl": round(self.daily_realized_pnl, 2),
            "daily_full_sls": int(self.daily_full_sls),
            "trade_counter": int(self.trade_counter),
            "used_levels": sorted(lid for lid, lvl in self.tracker.levels.items() if lvl.used),
            "mss_invalidated_levels": sorted(
                lid for lid, lvl in self.tracker.levels.items() if lvl.mss_invalidated
            ),
            "active_position": pos_payload,
            "recovered_positions": rec_payload,
        }
        parent = os.path.dirname(self.cfg.state_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.cfg.state_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, self.cfg.state_path)

    def _build_orphan_position(self, sym: str, signed_qty: int, avg_px: float, ref: datetime) -> Position:
        opt_type = "PE" if sym.endswith("PE") else "CE"
        eff_px = avg_px if avg_px > 0.0 else 1.0
        risk_u = round(max(1.0, eff_px * self.cfg.max_chase_pct), 2)
        abs_qty = abs(int(signed_qty))
        side = "SHORT" if signed_qty < 0 else "LONG"
        self.trade_counter += 1
        return Position(
            trade_id=f"T{self.trade_counter:02d}",
            index_name=self.index_name,
            option_symbol=sym,
            option_type=opt_type,
            qty=abs_qty,
            original_qty=abs_qty,
            side=side,
            entry_time=ref,
            option_entry=avg_px,
            option_sl=(round(eff_px + risk_u, 2) if side == "SHORT" else round(eff_px - risk_u, 2)),
            option_target=(round(max(0.05, eff_px - risk_u * self.cfg.target_r), 2) if side == "SHORT" else round(eff_px + risk_u * self.cfg.target_r, 2)),
            index_stop_level=0.0 if opt_type == "CE" else 1e9,
            risk_per_unit=risk_u,
            liq_type=LiquidityType.PDL if opt_type == "CE" else LiquidityType.PDH,
        )

    def reconcile_on_startup(self, now_dt: Optional[datetime] = None) -> None:
        """Restores saved daily counters, consumed levels, and open/orphan broker option positions."""
        ref = now_dt or datetime.now(IST)
        today_str = ref.date().strftime("%Y-%m-%d")

        saved: Dict = {}
        if self.cfg.state_path and os.path.isfile(self.cfg.state_path):
            try:
                with open(self.cfg.state_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if (
                    isinstance(loaded, dict)
                    and loaded.get("date") == today_str
                    and loaded.get("index_name") == self.index_name
                ):
                    saved = loaded
            except Exception:
                saved = {}

        if saved:
            self.trade_counter = max(self.trade_counter, int(saved.get("trade_counter", 0) or 0))
            self.daily_full_sls = max(self.daily_full_sls, int(saved.get("daily_full_sls", 0) or 0))
            if self.daily_realized_pnl == 0.0 and float(saved.get("daily_realized_pnl", 0.0) or 0.0) != 0.0:
                self.daily_realized_pnl = float(saved["daily_realized_pnl"])
            saved_halt_reason = saved.get("daily_halt_reason")
            if saved_halt_reason:
                self._daily_halt_reason = str(saved_halt_reason)
            for lid in saved.get("used_levels") or []:
                lvl = self.tracker.levels.get(lid)
                if lvl is not None:
                    lvl.used = True
            for lid in saved.get("mss_invalidated_levels") or []:
                lvl = self.tracker.levels.get(lid)
                if lvl is not None:
                    lvl.used = True
                    lvl.mss_invalidated = True

        positions = self.broker.get_positions()
        positions_ok = isinstance(positions, list)
        pos_map: Dict[str, Tuple[int, float]] = {}
        if positions_ok:
            for p in positions:
                if not isinstance(p, dict):
                    continue
                exch = str(p.get("exchange") or self.opt_exchange).strip().upper()
                if exch != self.opt_exchange:
                    continue
                qty_val = int(float(p.get("quantity") or p.get("netqty") or p.get("net_quantity") or 0))
                if qty_val != 0:
                    sym = str(p.get("symbol") or "").strip().upper()
                    avg_px = float(p.get("average_price") or p.get("avg_price") or 0.0)
                    prev_q, prev_px = pos_map.get(sym, (0, 0.0))
                    pos_map[sym] = (prev_q + qty_val, avg_px or prev_px)
            pos_map = {k: v for k, v in pos_map.items() if v[0] != 0}
        else:
            self._log_event("RESTART_POSITIONS_UNAVAILABLE", {"error": "get_positions returned None"}, ts=ref)

        saved_pos = saved.get("active_position") if saved else None
        saved_rec = saved.get("recovered_positions") if saved else None
        saved_by_sym: Dict[str, Dict] = {}
        if isinstance(saved_pos, dict) and saved_pos.get("option_symbol"):
            saved_by_sym[str(saved_pos["option_symbol"]).strip().upper()] = saved_pos
        if isinstance(saved_rec, list):
            for sr in saved_rec:
                if isinstance(sr, dict) and sr.get("option_symbol"):
                    saved_by_sym[str(sr["option_symbol"]).strip().upper()] = sr

        self.recovered_positions = []

        # Multiple open broker positions -> RECOVERY_REQUIRED retaining all positions and blocking new entries
        if len(pos_map) > 1:
            syms = sorted(pos_map.keys())
            for sym in syms:
                signed_qty, avg_px = pos_map[sym]
                if sym in saved_by_sym:
                    rp = self._deserialize_position(saved_by_sym[sym], ref, override_signed_qty=signed_qty)
                else:
                    rp = self._build_orphan_position(sym, signed_qty, avg_px, ref)
                self.recovered_positions.append(rp)
                if signed_qty < 0:
                    self._log_event(
                        "RESTART_NEGATIVE_QTY_DETECTED",
                        {"symbol": sym, "signed_qty": signed_qty},
                        symbol=sym,
                        direction=rp.option_type,
                        ts=ref,
                    )
            self.position = self.recovered_positions[0]
            self._daily_halt_reason = "MULTIPLE_ORPHAN_POSITIONS"
            self.state = EngineState.RECOVERY_REQUIRED
            self._log_event(
                "RESTART_MULTIPLE_POSITIONS",
                {"symbols": syms, "count": len(syms), "signed_qtys": {s: pos_map[s][0] for s in syms}},
                reject_reason="MULTIPLE_ORPHAN_POSITIONS",
                ts=ref,
            )
            print(
                f"\n[CRITICAL OPERATIONAL ALERT] Multiple open broker positions retained in RECOVERY_REQUIRED "
                f"({syms}). Blocking new entries; managing exits until flat!"
            )
            self.save_state(ref)
            return

        if not positions_ok:
            self._entry_blocked_unreconciled = True
            if not saved_by_sym:
                self._daily_halt_reason = "STARTUP_POSITIONS_API_ERROR"
                self.state = EngineState.DAILY_HALT
                self.save_state(ref)
                return
            # Never assume flat on broker API error; preserve all saved exposure verbatim
            restored_list = [self._deserialize_position(sr, ref) for sr in saved_by_sym.values()]
            if len(restored_list) > 1:
                self.recovered_positions = restored_list
                self.position = restored_list[0]
                self.state = EngineState.RECOVERY_REQUIRED
            else:
                self.position = restored_list[0]
                if self.position.exit_submission_unknown:
                    self.state = EngineState.EXIT_SUBMISSION_UNKNOWN
                elif self.position.breakeven_armed:
                    self.state = EngineState.BREAKEVEN_ARMED
                else:
                    self.state = EngineState.IN_POSITION
            self.save_state(ref)
            return

        if isinstance(saved_pos, dict) and saved_pos.get("option_symbol"):
            sym = str(saved_pos["option_symbol"]).strip().upper()
            bp_entry = pos_map.get(sym)
            if bp_entry is not None:
                signed_qty, _ = bp_entry
                self.position = self._deserialize_position(saved_pos, ref, override_signed_qty=signed_qty)
                if signed_qty < 0:
                    self.state = EngineState.RECOVERY_REQUIRED
                    self._log_event(
                        "RESTART_NEGATIVE_QTY_DETECTED",
                        {"symbol": sym, "signed_qty": signed_qty},
                        symbol=sym,
                        direction=self.position.option_type,
                        ts=ref,
                    )
                elif self.position.exit_submission_unknown:
                    self.state = EngineState.EXIT_SUBMISSION_UNKNOWN
                elif self.position.breakeven_armed:
                    self.state = EngineState.BREAKEVEN_ARMED
                else:
                    self.state = EngineState.IN_POSITION
                self._log_event(
                    "RESTART_RECONCILED_POSITION",
                    {
                        "trade_id": self.position.trade_id,
                        "symbol": sym,
                        "qty": self.position.qty,
                        "side": self.position.side,
                        "option_sl": self.position.option_sl,
                        "option_target": self.position.option_target,
                    },
                    symbol=sym,
                    direction=self.position.option_type,
                    ts=ref,
                )
            else:
                self._log_event("RESTART_POSITION_CLOSED_EXTERNALLY", {"symbol": sym}, symbol=sym, ts=ref)

        if self.position is None and pos_map:
            for sym, (signed_qty, avg_px) in pos_map.items():
                if not sym.startswith(self.index_name):
                    continue
                if signed_qty != 0 and avg_px > 0.0:
                    orphan = self._build_orphan_position(sym, signed_qty, avg_px, ref)
                    self.position = orphan
                    if signed_qty < 0:
                        self.recovered_positions = [orphan]
                        self.state = EngineState.RECOVERY_REQUIRED
                        self._log_event(
                            "RESTART_NEGATIVE_QTY_DETECTED",
                            {"symbol": sym, "signed_qty": signed_qty},
                            symbol=sym,
                            direction=orphan.option_type,
                            ts=ref,
                        )
                    else:
                        self.state = EngineState.IN_POSITION
                    self._log_event(
                        "RESTART_ADOPTED_ORPHAN_POSITION",
                        {
                            "trade_id": orphan.trade_id,
                            "symbol": sym,
                            "qty": orphan.qty,
                            "side": orphan.side,
                            "entry": avg_px,
                        },
                        symbol=sym,
                        direction=orphan.option_type,
                        ts=ref,
                    )
                    break

        if not self.has_unresolved_exposure and (
            self._daily_halt_reason or (saved and saved.get("state") == EngineState.DAILY_HALT.value)
        ):
            self._daily_halt_reason = self._daily_halt_reason or "PERSISTED_DAILY_HALT"
            self.state = EngineState.DAILY_HALT

        self.save_state(ref)

    def initialize_pre_market(self, pdh: float, pdl: float, ts: datetime) -> None:
        self.tracker.set_previous_day_levels(pdh=pdh, pdl=pdl, ts=ts)
        self.state = EngineState.PRE_MARKET_LEVELS_SET
        self._log_event("PRE_MARKET_SET", {"pdh": pdh, "pdl": pdl}, ts=ts)

    def force_squareoff_eod(
        self,
        now_dt: datetime,
        spot_ltp: Optional[float] = None,
        exit_reason: str = "HARD_SQUAREOFF_1515",
    ) -> None:
        """Deterministically flattens any open/recovered positions and transitions to DAILY_HALT only once flat."""
        tick_candle: Optional[Candle] = None
        if spot_ltp is not None and float(spot_ltp) > 0.0:
            s_px = float(spot_ltp)
            tick_candle = Candle(
                timestamp=now_dt,
                open=s_px,
                high=s_px,
                low=s_px,
                close=s_px,
                volume=0.0,
            )
        targets = list(self.recovered_positions) if self.recovered_positions else (
            [self.position] if self.position is not None else []
        )
        for tgt in targets:
            if tgt.exit_verification_pending or tgt.exit_submission_unknown:
                self._reconcile_exit_state(tgt, tick_candle, now_dt=now_dt)
            else:
                self._exit_position(tick_candle, reason=exit_reason, exit_ts=now_dt, target_pos=tgt)
        if not self.has_unresolved_exposure:
            self._daily_halt_reason = "SESSION_END" if exit_reason == "HARD_SQUAREOFF_1515" else exit_reason
            if self.state != EngineState.DAILY_HALT:
                self.state = EngineState.DAILY_HALT
                self._log_event("DAILY_HALT", {"reason": self._daily_halt_reason}, ts=now_dt)
            self.save_state(now_dt)

    def on_1m_bar(
        self,
        candle: Candle,
        sim_option_ltp: Optional[float] = None,
        eval_dt: Optional[datetime] = None,
    ) -> None:
        t = candle.timestamp.time()

        if self.state == EngineState.DAILY_HALT and not self.has_unresolved_exposure:
            return

        # Hard square-off at 15:15 IST (only halt once all exposure is confirmed flat)
        if t >= self.cfg.hard_squareoff_time:
            self.force_squareoff_eod(candle.timestamp, spot_ltp=candle.close, exit_reason="HARD_SQUAREOFF_1515")
            return

        # Opening noise filter (09:15 - 09:30 IST)
        if self.cfg.market_open <= t < self.cfg.morning_window_start:
            self.tracker.on_1m_candle(candle, allow_fresh_marking=False)
            if self.state == EngineState.IDLE or self.state == EngineState.PRE_MARKET_LEVELS_SET:
                self.state = EngineState.OPENING_COOLDOWN
                self._log_event("OPENING_COOLDOWN", {"bar": candle.timestamp.isoformat()}, ts=candle.timestamp)
            return

        # Update candles, VWAP, and Fresh Swing levels (allowed 09:30 - 13:30 IST)
        allow_fresh = self.cfg.morning_window_start <= t <= self.cfg.midday_marking_end
        is_new_bar = self.tracker.on_1m_candle(candle, allow_fresh_marking=allow_fresh)
        if not is_new_bar:
            return

        # Manage recovered/open positions first (never enter new trades while exposure exists)
        if self.recovered_positions or self.position is not None:
            bar_quote_dt = (
                self._as_ist(eval_dt)
                if eval_dt is not None
                else (self._as_ist(candle.timestamp) + timedelta(minutes=1))
            )
            if self.recovered_positions:
                self._manage_recovered_positions(
                    candle, sim_option_ltp, now_dt=candle.timestamp, quote_dt=bar_quote_dt
                )
                return
            if self.position is not None:
                self._manage_open_position(
                    candle, sim_option_ltp, now_dt=candle.timestamp, quote_dt=bar_quote_dt
                )
                return
        if self.state == EngineState.RECOVERY_REQUIRED:
            return

        # Check daily circuit breakers (max full SLs, max trades including restarts, and ₹1,200 daily loss cap)
        trades_taken = max(self.trade_counter, len(self.closed_positions))
        if (
            self.daily_full_sls >= self.cfg.max_daily_full_sls
            or trades_taken >= self.cfg.max_daily_trades
            or self.daily_realized_pnl <= self.cfg.daily_max_loss
        ):
            self._daily_halt_reason = "CIRCUIT_BREAKER"
            self.state = EngineState.DAILY_HALT
            self._log_event(
                "CIRCUIT_BREAKER_HALT",
                {
                    "full_sls": self.daily_full_sls,
                    "trades": trades_taken,
                    "daily_pnl": self.daily_realized_pnl,
                },
                ts=candle.timestamp,
            )
            self.save_state(candle.timestamp)
            return

        # Determine active session liquidity targets
        if self.cfg.morning_window_start <= t <= self.cfg.morning_window_end:
            allowed_liq = [LiquidityType.PDH, LiquidityType.PDL]
        elif self.cfg.midday_marking_end <= t <= self.cfg.afternoon_window_end:
            allowed_liq = [LiquidityType.FRESH_SWING_HIGH, LiquidityType.FRESH_SWING_LOW]
            if self.cfg.enable_1330_mss_pruning and self.tracker.mss_direction:
                mss_key = (self.tracker.mss_direction, self.tracker.mss_break_level_id or "")
                if mss_key != self._afternoon_mss_pruned_key:
                    self._afternoon_mss_pruned_key = mss_key
                    pruned_ids = self.tracker.prune_opposite_levels_on_mss(candle.timestamp)
                    if pruned_ids:
                        self._log_event(
                            "MSS_LEVELS_PRUNED",
                            {
                                "mss_direction": self.tracker.mss_direction,
                                "break_level_id": self.tracker.mss_break_level_id,
                                "pruned_levels": pruned_ids,
                            },
                            ts=candle.timestamp,
                        )
        else:
            # 11:30 - 13:30 Midday or >14:45 Post-Cutoff: expire any pending sweep cleanly
            self.expire_stale_window_sweep(candle.timestamp)
            self.state = EngineState.SCANNING_LIQUIDITY
            return

        # If an active sweep carried over from an earlier window (e.g. morning -> afternoon), expire it
        if self.active_sweep is not None and self.active_sweep.level.liq_type not in allowed_liq:
            self.expire_stale_window_sweep(candle.timestamp)

        # State: AWAITING_1M_CONFIRMATION after a liquidity sweep
        if self.state == EngineState.AWAITING_1M_CONFIRMATION and self.active_sweep is not None:
            self._evaluate_1m_confirmation(candle, sim_option_ltp)
            return

        # State: SCANNING_LIQUIDITY
        self.state = EngineState.SCANNING_LIQUIDITY
        sweep = self.tracker.scan_for_sweep(candle, allowed_liq)
        if sweep is None and self.tracker.last_sweep_conflict is not None:
            conflict = dict(self.tracker.last_sweep_conflict)
            self.tracker.last_sweep_conflict = None
            self._log_event(
                "CONFLICTING_SIGNALS_REJECT",
                conflict,
                reject_reason="AMBIGUOUS_OPPOSING_SWEEPS",
                ts=candle.timestamp,
            )
            return
        if sweep is not None:
            sweep.session_window = "MORNING" if t <= self.cfg.morning_window_end else "AFTERNOON"
            self.active_sweep = sweep
            self.state = EngineState.SWEEP_DETECTED
            self._log_event(
                "SWEEP_DETECTED",
                {
                    "level_id": sweep.level.level_id,
                    "level_price": sweep.level.price,
                    "sweep_extreme": sweep.sweep_extreme,
                },
                direction=("PE" if sweep.level.is_high else "CE"),
                ts=candle.timestamp,
            )
            self.state = EngineState.AWAITING_1M_CONFIRMATION

    def expire_stale_window_sweep(self, now_dt: datetime) -> bool:
        """Clears pending active_sweep at session window cutoffs (11:30 / 14:45 IST) and emits SWEEP_EXPIRED."""
        if self.active_sweep is None:
            return False
        sweep = self.active_sweep
        sweep.level.used = True
        self.active_sweep = None
        if self.position is None and self.state != EngineState.DAILY_HALT:
            self.state = EngineState.SCANNING_LIQUIDITY
        self._log_event(
            "SWEEP_EXPIRED",
            {
                "level_id": sweep.level.level_id,
                "bars": sweep.candles_elapsed,
                "reason": "SESSION_WINDOW_CUTOFF",
                "ts_cutoff": now_dt.isoformat(),
            },
        )
        return True

    def check_open_position_tick(
        self, now_dt: datetime, spot_ltp: Optional[float] = None, sim_option_ltp: Optional[float] = None
    ) -> None:
        """Evaluates open/recovered positions on live ticks between 1m bar closes (spot_ltp=None pauses index SL)."""
        if not self.has_unresolved_exposure or (
            self.state == EngineState.DAILY_HALT and not self.has_unresolved_exposure
        ):
            return
        if spot_ltp is not None and float(spot_ltp) > 0.0:
            s_px = float(spot_ltp)
            tick_candle: Optional[Candle] = Candle(
                timestamp=now_dt,
                open=s_px,
                high=s_px,
                low=s_px,
                close=s_px,
                volume=0.0,
            )
        else:
            tick_candle = None
        if now_dt.time() >= self.cfg.hard_squareoff_time:
            self.force_squareoff_eod(now_dt, spot_ltp=spot_ltp, exit_reason="HARD_SQUAREOFF_1515")
            return
        if self.recovered_positions:
            self._manage_recovered_positions(tick_candle, sim_option_ltp, now_dt=now_dt)
            return
        self._manage_open_position(tick_candle, sim_option_ltp, now_dt=now_dt)

    def _effective_sweep_expiry_candles(self, sweep: ActiveSweep) -> int:
        if sweep.level.price <= 0:
            return self.cfg.sweep_expiry_candles
        penetration_pct = abs(sweep.sweep_extreme - sweep.level.price) / sweep.level.price
        if penetration_pct >= self.cfg.sweep_penetration_pct_threshold:
            return self.cfg.sweep_expiry_extended_candles
        return self.cfg.sweep_expiry_candles

    def _evaluate_1m_confirmation(self, candle: Candle, sim_option_ltp: Optional[float]) -> None:
        sweep = self.active_sweep
        assert sweep is not None

        if sweep.level.is_high:
            sweep.sweep_extreme = max(sweep.sweep_extreme, candle.high)
        else:
            sweep.sweep_extreme = min(sweep.sweep_extreme, candle.low)

        overshoot = abs(sweep.sweep_extreme - sweep.level.price)
        max_sweep = self.cfg.sweep_max_points[self.index_name]
        if overshoot > max_sweep:
            sweep.level.used = True
            self.active_sweep = None
            self.state = EngineState.SCANNING_LIQUIDITY
            self._log_event(
                "SWEEP_EXPIRED",
                {
                    "level_id": sweep.level.level_id,
                    "bars": sweep.candles_elapsed,
                    "reason": "MAX_SWEEP_EXCEEDED",
                    "overshoot": round(overshoot, 2),
                    "max_sweep": max_sweep,
                },
                reject_reason="MAX_SWEEP_EXCEEDED",
                ts=candle.timestamp,
            )
            return

        sweep.candles_elapsed += 1
        max_bars = self._effective_sweep_expiry_candles(sweep)
        if sweep.candles_elapsed > max_bars:
            sweep.level.used = True
            self.active_sweep = None
            self.state = EngineState.SCANNING_LIQUIDITY
            self._log_event(
                "SWEEP_EXPIRED",
                {"level_id": sweep.level.level_id, "bars": max_bars},
                reject_reason="RECLAIM_TIMEOUT",
                ts=candle.timestamp,
            )
            return

        if len(self.tracker.candles_1m) < 2:
            return

        prev_candle = self.tracker.candles_1m[-2]

        # Pure spot liquidity reclaim on index chart (PDH/PDL/FSH/FSL — no synthetic equal-weight spot VWAP)
        if sweep.level.is_high:
            if prev_candle.is_green and candle.is_red and candle.close < prev_candle.low and candle.close < sweep.level.price:
                self._enter_trade(candle, option_type="PE", sweep=sweep, sim_option_ltp=sim_option_ltp)
        else:
            if prev_candle.is_red and candle.is_green and candle.close > prev_candle.high and candle.close > sweep.level.price:
                self._enter_trade(candle, option_type="CE", sweep=sweep, sim_option_ltp=sim_option_ltp)

    def _abort_setup(
        self,
        sweep: ActiveSweep,
        event_type: str,
        payload: dict,
        *,
        reject_reason: str,
        symbol: Optional[str] = None,
        direction: Optional[str] = None,
        ts: Optional[datetime] = None,
    ) -> None:
        sweep.level.used = True
        self.active_sweep = None
        self.state = EngineState.SCANNING_LIQUIDITY
        self._log_event(
            event_type,
            payload,
            phase_override=EnginePhase.PRE_TRADE_GATE,
            reject_reason=reject_reason,
            symbol=symbol,
            direction=direction,
            ts=ts,
        )

    def _enter_trade(
        self, candle: Candle, option_type: str, sweep: ActiveSweep, sim_option_ltp: Optional[float]
    ) -> None:
        if self.position is not None or self._entry_blocked_unreconciled:
            return
        if self.daily_realized_pnl <= self.cfg.daily_max_loss:
            self._daily_halt_reason = "CIRCUIT_BREAKER"
            self.state = EngineState.DAILY_HALT
            self._log_event("CIRCUIT_BREAKER_HALT", {"daily_pnl": self.daily_realized_pnl}, ts=candle.timestamp)
            return

        qty = self.cfg.lot_sizes[self.index_name] * self.cfg.lots_per_trade

        selected = self.broker.select_option_strike_in_capital_band(
            index_name=self.index_name,
            spot_price=candle.close,
            expiry_str=self.expiry_str,
            option_type=option_type,
            qty=qty,
            min_cap=self.cfg.min_capital_per_lot,
            max_cap=self.cfg.max_capital_per_lot,
            sim_option_ltp=sim_option_ltp,
        )
        if selected is None:
            self._abort_setup(
                sweep,
                "ABORT_CAPITAL_BAND",
                {
                    "spot": candle.close,
                    "option_type": option_type,
                    "qty": qty,
                    "band": [self.cfg.min_capital_per_lot, self.cfg.max_capital_per_lot],
                },
                reject_reason="ABORT_CAPITAL_BAND",
                direction=option_type,
                ts=candle.timestamp,
            )
            return

        symbol, opt_ltp = selected
        if opt_ltp <= 0.0:
            self._abort_setup(
                sweep,
                "ABORT_ZERO_QUOTE",
                {"symbol": symbol, "error": "Invalid LTP"},
                reject_reason="ABORT_ZERO_QUOTE",
                symbol=symbol,
                direction=option_type,
                ts=candle.timestamp,
            )
            return

        # Strike-chart Option VWAP validation (Close > Option VWAP) before entry
        opt_close, opt_vwap = self.broker.fetch_option_vwap(
            symbol=symbol,
            exchange=self.opt_exchange,
            today_date=candle.timestamp.date(),
            fallback_ltp=opt_ltp,
        )
        if opt_vwap is None or opt_vwap <= 0.0 or opt_close is None or opt_close <= opt_vwap:
            self._abort_setup(
                sweep,
                "ABORT_OPTION_VWAP",
                {"symbol": symbol, "opt_close": opt_close, "opt_vwap": opt_vwap},
                reject_reason="ABORT_OPTION_VWAP",
                symbol=symbol,
                direction=option_type,
                ts=candle.timestamp,
            )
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
            self._abort_setup(
                sweep,
                "ABORT_CHASE_GUARD",
                {"symbol": symbol, "opt_risk": opt_risk, "opt_ltp": opt_ltp},
                reject_reason="ABORT_CHASE_GUARD",
                symbol=symbol,
                direction=option_type,
                ts=candle.timestamp,
            )
            return

        charges = float(
            self.cfg.estimated_charges_per_trade
            if getattr(self.cfg, "estimated_charges_per_trade", None) is not None
            else 55.0
        )
        planned_1r_loss = round((opt_risk * qty) + charges, 2)
        remaining_headroom = round(
            abs(self.cfg.daily_max_loss) - abs(min(0.0, self.daily_realized_pnl)),
            2,
        )
        if planned_1r_loss > remaining_headroom:
            self._abort_setup(
                sweep,
                "ABORT_INSUFFICIENT_HEADROOM",
                {
                    "symbol": symbol,
                    "remaining_headroom": remaining_headroom,
                    "planned_1r_loss": planned_1r_loss,
                    "opt_risk": opt_risk,
                    "qty": qty,
                    "charges": charges,
                    "daily_pnl": self.daily_realized_pnl,
                },
                reject_reason="ABORT_INSUFFICIENT_HEADROOM",
                symbol=symbol,
                direction=option_type,
                ts=candle.timestamp,
            )
            return

        order = self.broker.place_entry_order(symbol, self.opt_exchange, qty, opt_ltp)
        fill_state, filled_qty, fill_price, oid = self.broker.reconcile_entry_order(
            order, symbol, self.opt_exchange, qty, opt_ltp
        )
        if fill_state == "UNKNOWN":
            sweep.level.used = True
            self.active_sweep = None
            self._daily_halt_reason = "ENTRY_RECONCILIATION_FAILED"
            self.state = EngineState.DAILY_HALT
            self._log_event(
                "ENTRY_RECONCILIATION_FAILED",
                {"symbol": symbol, "orderid": oid, "requested_qty": qty},
                phase_override=EnginePhase.PRE_TRADE_GATE,
                reject_reason="ENTRY_RECONCILIATION_FAILED",
                symbol=symbol,
                direction=option_type,
                ts=candle.timestamp,
            )
            self.save_state(candle.timestamp)
            return
        if fill_state == "DUPLICATE":
            self._abort_setup(
                sweep,
                "ABORT_DUPLICATE_ORDER",
                {"symbol": symbol, "orderid": oid},
                reject_reason="DUPLICATE_ORDER_BLOCKED",
                symbol=symbol,
                direction=option_type,
                ts=candle.timestamp,
            )
            return
        if fill_state == "UNFILLED" or filled_qty <= 0:
            self._abort_setup(
                sweep,
                "ABORT_ORDER_UNFILLED",
                {"symbol": symbol, "orderid": oid},
                reject_reason="ORDER_UNFILLED",
                symbol=symbol,
                direction=option_type,
                ts=candle.timestamp,
            )
            return

        if fill_state == "PARTIAL_FILLED":
            self._log_event(
                "ENTRY_PARTIAL_RECONCILED",
                {"symbol": symbol, "orderid": oid, "requested_qty": qty, "filled_qty": filled_qty},
                phase_override=EnginePhase.PRE_TRADE_GATE,
                symbol=symbol,
                direction=option_type,
                ts=candle.timestamp,
            )

        self.trade_counter += 1
        self.position = Position(
            trade_id=f"T{self.trade_counter:02d}",
            index_name=self.index_name,
            option_symbol=symbol,
            option_type=option_type,
            qty=filled_qty,
            original_qty=filled_qty,
            side="LONG",
            entry_time=candle.timestamp,
            option_entry=fill_price,
            option_sl=round(fill_price - opt_risk, 2),
            option_target=round(fill_price + (opt_risk * self.cfg.target_r), 2),
            index_stop_level=idx_stop,
            risk_per_unit=opt_risk,
            liq_type=sweep.level.liq_type,
            orderid=oid,
        )

        # Single-fire lock on swept level
        sweep.level.used = True
        self.active_sweep = None
        self._last_valid_option_ltp = None
        self._last_valid_option_quote_ts = None
        self._spot_outage_since = None
        self._spot_outage_warned = False
        self.state = EngineState.IN_POSITION
        self._log_event(
            "ENTRY_FILLED",
            {
                "trade_id": self.position.trade_id,
                "orderid": oid,
                "symbol": symbol,
                "qty": filled_qty,
                "entry": fill_price,
                "sl": self.position.option_sl,
                "target": self.position.option_target,
                "liq_type": sweep.level.liq_type.value,
            },
            symbol=symbol,
            direction=option_type,
            ts=candle.timestamp,
        )
        self.save_state(candle.timestamp)

    @staticmethod
    def _exit_action_for_pos(pos: Position) -> str:
        return "BUY" if pos.side == "SHORT" else "SELL"

    def _inspect_broker_position(self, symbol: str) -> Tuple[str, int, float]:
        """
        Inspects signed broker net quantity cleanly distinguishing zero vs missing vs API error.
        Returns ("OPEN" | "FLAT" | "API_ERROR", signed_qty, avg_price).
        """
        if (
            self.cfg.paper_mode
            or self.broker.offline_sim
            or self.broker.root_broker is None
            or getattr(self.broker.root_broker, "mode", "").upper() == "SIMULATION"
        ):
            return "FLAT", 0, 0.0
        try:
            positions = self.broker.get_positions()
        except Exception:
            return "API_ERROR", 0, 0.0
        if not isinstance(positions, list):
            return "API_ERROR", 0, 0.0
        sym_u = symbol.strip().upper()
        signed_total = 0
        avg_px = 0.0
        for row in positions:
            if not isinstance(row, dict):
                continue
            exch = str(row.get("exchange") or self.opt_exchange).strip().upper()
            if str(row.get("symbol") or "").strip().upper() == sym_u and exch == self.opt_exchange:
                signed_total += int(float(row.get("quantity") or row.get("netqty") or row.get("net_quantity") or 0))
                row_avg = float(row.get("average_price") or row.get("avg_price") or 0.0)
                if row_avg > 0.0:
                    avg_px = row_avg
        if signed_total != 0:
            return "OPEN", signed_total, avg_px
        return "FLAT", 0, 0.0

    def _sync_exit_fills_from_orderbook(self, pos: Position) -> Tuple[Optional[List[Dict]], Optional[Dict]]:
        """Reconciles partial/complete broker exit fills and locates any active residual exit order."""
        if (
            self.cfg.paper_mode
            or self.broker.offline_sim
            or self.broker.root_broker is None
            or getattr(self.broker.root_broker, "mode", "").upper() == "SIMULATION"
        ):
            return [], None
        try:
            orders = self.broker.get_orderbook()
        except Exception:
            return None, None
        if not isinstance(orders, list):
            return None, None

        sym_u = pos.option_symbol.strip().upper()
        exit_act = self._exit_action_for_pos(pos)
        pnl_sign = -1.0 if pos.side == "SHORT" else 1.0
        open_exit_order: Optional[Dict] = None

        for o in orders:
            if not isinstance(o, dict):
                continue
            oid = str(o.get("orderid") or "").strip()
            if not oid or oid == pos.orderid:
                continue
            if str(o.get("symbol") or "").strip().upper() != sym_u:
                continue
            if str(o.get("exchange") or self.opt_exchange).strip().upper() != self.opt_exchange:
                continue
            act_u = str(o.get("action") or exit_act).strip().upper()
            if act_u != exit_act:
                continue

            filled_qty = int(float(o.get("filled_quantity", 0) or 0))
            avg_px = float(o.get("average_price") or o.get("price") or 0.0)
            if filled_qty > 0 and avg_px > 0.0:
                prev_acc = int(pos.accounted_exit_fills.get(oid, 0) or 0)
                if filled_qty > prev_acc:
                    delta = filled_qty - prev_acc
                    pos.realized_gross_accrued = round(
                        pos.realized_gross_accrued + ((avg_px - pos.option_entry) * delta * pnl_sign),
                        4,
                    )
                    pos.exited_qty_accrued += delta
                    pos.accounted_exit_fills[oid] = filled_qty
                    pos.option_exit = avg_px

            st = str(o.get("order_status") or "").strip().lower()
            if st in ("open", "pending", "partial", "trigger pending"):
                open_exit_order = o

        return orders, open_exit_order

    def _reconcile_exit_state(
        self, pos: Position, candle: Optional[Candle], now_dt: Optional[datetime] = None
    ) -> bool:
        """
        Reconciles pending or ambiguous exit submissions against broker books before any retry SELL.
        Returns True if exposure remains open/unresolved, False if confirmed flat & finalized.
        """
        if self.broker.is_rate_limited():
            return True
        ref_ts = candle.timestamp if candle is not None else (now_dt or datetime.now(IST))

        pos_status, signed_qty, _ = self._inspect_broker_position(pos.option_symbol)
        if pos_status == "API_ERROR":
            self._log_event(
                "EXIT_RECONCILE_DEFERRED",
                {"trade_id": pos.trade_id, "reason": "positions_api_unavailable"},
                symbol=pos.option_symbol,
                direction=pos.option_type,
                ts=ref_ts,
            )
            return True

        orders, open_exit_order = self._sync_exit_fills_from_orderbook(pos)

        if pos_status == "FLAT":
            fill_ref = float(pos.option_exit or pos.option_entry)
            self._finalize_closed_position(
                pos=pos,
                fill_exit=fill_ref,
                eff_reason=pos.exit_reason or "EXIT_VERIFIED",
                eff_ts=ref_ts,
            )
            return False

        # Position still open at broker
        if (signed_qty < 0 and pos.side == "LONG") or (signed_qty > 0 and pos.side == "SHORT"):
            pos.side = "SHORT" if signed_qty < 0 else "LONG"
            self.state = EngineState.RECOVERY_REQUIRED
        pos.qty = abs(int(signed_qty))

        if orders is None:
            # Orderbook unavailable -> never submit duplicate exit blindly
            self.save_state(ref_ts)
            return True

        if open_exit_order is not None:
            pos.exit_orderid = str(open_exit_order.get("orderid") or pos.exit_orderid)
            self.save_state(ref_ts)
            return True

        # Broker confirms exposure > 0 AND orderbook confirms zero active exit orders -> safe to submit residual exit
        pos.exit_verification_pending = False
        pos.exit_submission_unknown = False
        self._exit_position(
            candle,
            reason=pos.exit_reason or "RETRY_PROTECTIVE_EXIT",
            exit_ts=ref_ts,
            target_pos=pos,
        )
        return pos is self.position or pos in self.recovered_positions

    def reconcile_after_outage(self, now_dt: Optional[datetime] = None) -> bool:
        """Reconciles broker positions, open exit/entry orders, and partial fills after connectivity resumes."""
        eff_dt = self._as_ist(now_dt)
        if (
            self.cfg.paper_mode
            or self.broker.offline_sim
            or self.broker.root_broker is None
            or getattr(self.broker.root_broker, "mode", "").upper() == "SIMULATION"
        ):
            self._entry_blocked_unreconciled = False
            return True

        try:
            positions = self.broker.get_positions()
            orders = self.broker.get_orderbook()
        except Exception:
            positions = None
            orders = None

        if not isinstance(positions, list) or not isinstance(orders, list):
            self._entry_blocked_unreconciled = True
            self._log_event("OUTAGE_RECONCILE_FAILED", {"reason": "broker_books_unavailable"}, ts=eff_dt)
            self.save_state(eff_dt)
            return False

        # Reconcile active/recovered positions via existing exit reconciliation or live qty sync
        targets = list(self.recovered_positions) if self.recovered_positions else (
            [self.position] if self.position is not None else []
        )
        for tgt in targets:
            if tgt.exit_verification_pending or tgt.exit_submission_unknown:
                self._reconcile_exit_state(tgt, None, now_dt=eff_dt)
            else:
                st, sqty, _ = self._inspect_broker_position(tgt.option_symbol)
                if st == "FLAT":
                    self._sync_exit_fills_from_orderbook(tgt)
                    self._finalize_closed_position(
                        pos=tgt,
                        fill_exit=float(tgt.option_exit or tgt.option_entry),
                        eff_reason="RECONCILED_EXTERNAL_CLOSE",
                        eff_ts=eff_dt,
                    )
                elif st == "OPEN":
                    tgt.qty = abs(int(sqty))

        # Check for any unexpected open option positions not tracked locally
        tracked_syms = {p.option_symbol.upper() for p in (self.recovered_positions or ([self.position] if self.position else []))}
        orphans = []
        for row in positions:
            if not isinstance(row, dict):
                continue
            r_exch = str(row.get("exchange") or self.opt_exchange).strip().upper()
            r_sym = str(row.get("symbol") or "").strip().upper()
            r_qty = int(float(row.get("quantity") or row.get("netqty") or row.get("net_quantity") or 0))
            if r_exch == self.opt_exchange and r_qty != 0 and r_sym not in tracked_syms:
                orphans.append((r_sym, r_qty, float(row.get("average_price") or row.get("avg_price") or 0.0)))

        if orphans:
            for r_sym, r_qty, avg_px in orphans:
                orp = self._build_orphan_position(r_sym, r_qty, avg_px, eff_dt)
                self.recovered_positions.append(orp)
            if self.position is None:
                self.position = self.recovered_positions[0]
            self.state = EngineState.RECOVERY_REQUIRED
            self._entry_blocked_unreconciled = True
            self._log_event(
                "OUTAGE_ORPHAN_RECOVERED",
                {"symbols": [o[0] for o in orphans]},
                ts=eff_dt,
            )
            self.save_state(eff_dt)
            return False

        self._entry_blocked_unreconciled = False
        self._log_event("OUTAGE_RECONCILED_OK", {}, ts=eff_dt)
        self.save_state(eff_dt)
        return True

    def _manage_recovered_positions(
        self,
        candle: Optional[Candle],
        sim_option_ltp: Optional[float],
        now_dt: Optional[datetime] = None,
        quote_dt: Optional[datetime] = None,
    ) -> None:
        eff_dt = candle.timestamp if candle is not None else (now_dt or datetime.now(IST))
        for rp in list(self.recovered_positions):
            self._manage_single_position(
                rp, candle, sim_option_ltp, now_dt=eff_dt, quote_dt=quote_dt, check_stops_only=True
            )

    def _manage_open_position(
        self,
        candle: Optional[Candle],
        sim_option_ltp: Optional[float],
        now_dt: Optional[datetime] = None,
        quote_dt: Optional[datetime] = None,
    ) -> None:
        pos = self.position
        if pos is None:
            return
        self._manage_single_position(
            pos, candle, sim_option_ltp, now_dt=now_dt, quote_dt=quote_dt, check_stops_only=False
        )

    def _manage_single_position(
        self,
        pos: Position,
        candle: Optional[Candle],
        sim_option_ltp: Optional[float],
        *,
        now_dt: Optional[datetime] = None,
        quote_dt: Optional[datetime] = None,
        check_stops_only: bool = False,
    ) -> None:
        if pos.exit_verification_pending or pos.exit_submission_unknown:
            self._reconcile_exit_state(pos, candle, now_dt=now_dt)
            return

        eff_ts = self._as_ist(candle.timestamp if candle is not None else now_dt)
        has_valid_spot = candle is not None and candle.high > 0.0 and candle.low > 0.0
        if not has_valid_spot:
            if self._spot_outage_since is None:
                self._spot_outage_since = eff_ts
            if not self._spot_outage_warned:
                self._spot_outage_warned = True
                self._log_event(
                    "INDEX_PROTECTION_UNAVAILABLE",
                    {"trade_id": pos.trade_id, "spot_outage_since": self._spot_outage_since.isoformat()},
                    symbol=pos.option_symbol,
                    direction=pos.option_type,
                    ts=eff_ts,
                )
            outage_sec = max(0.0, (eff_ts - self._spot_outage_since).total_seconds())
            if outage_sec >= self.cfg.max_spot_outage_sec:
                self._log_event(
                    "SPOT_OUTAGE_EMERGENCY_EXIT",
                    {"trade_id": pos.trade_id, "outage_sec": round(outage_sec, 1)},
                    symbol=pos.option_symbol,
                    direction=pos.option_type,
                    ts=eff_ts,
                )
                self._exit_position(
                    candle,
                    reason="SPOT_OUTAGE_EMERGENCY_EXIT",
                    sim_option_ltp=sim_option_ltp,
                    exit_ts=eff_ts,
                    target_pos=pos,
                )
                return
        else:
            self._spot_outage_since = None
            self._spot_outage_warned = False

        quote_check_ts = (
            self._as_ist(quote_dt)
            if quote_dt is not None
            else (self._as_ist(now_dt) if now_dt is not None else eff_ts)
        )
        try:
            curr_ltp = self.broker.fetch_live_ltp(
                pos.option_symbol,
                self.opt_exchange,
                fallback_sim_ltp=sim_option_ltp,
                for_order_entry=True,
                now_dt=quote_check_ts,
            )
        except ValueError as exc:
            self._log_event(
                "QUOTE_WARN",
                {"trade_id": pos.trade_id, "error": str(exc)},
                symbol=pos.option_symbol,
                direction=pos.option_type,
                ts=eff_ts,
            )
            return
        self._record_valid_option_quote(curr_ltp, quote_check_ts)

        if pos.side == "SHORT":
            if curr_ltp >= pos.option_sl:
                self._exit_position(candle, "RECOVERY_SHORT_STOP", curr_ltp, pre_fetched_ltp=curr_ltp, exit_ts=eff_ts, target_pos=pos)
            elif curr_ltp <= pos.option_target:
                self._exit_position(candle, "RECOVERY_SHORT_TARGET", curr_ltp, pre_fetched_ltp=curr_ltp, exit_ts=eff_ts, target_pos=pos)
            return

        if pos.risk_per_unit > 0.0:
            curr_r = (float(curr_ltp) - pos.option_entry) / pos.risk_per_unit
            pos.mfe_r = max(pos.mfe_r, round(curr_r, 3))
            pos.mae_r = min(pos.mae_r, round(curr_r, 3))

        # 1. Check 1:1.5R Cost-to-Cost Breakeven Trigger
        be_trigger_price = pos.option_entry + (pos.risk_per_unit * self.cfg.breakeven_trigger_r)
        if not check_stops_only and not pos.breakeven_armed and curr_ltp >= be_trigger_price:
            pos.option_sl = pos.option_entry
            pos.breakeven_armed = True
            if self.state != EngineState.RECOVERY_REQUIRED:
                self.state = EngineState.BREAKEVEN_ARMED
            self._log_event(
                "BREAKEVEN_ARMED_1_5R",
                {"trade_id": pos.trade_id, "new_sl": pos.option_sl, "curr_ltp": curr_ltp},
                symbol=pos.option_symbol,
                direction=pos.option_type,
                mfe_r=pos.mfe_r,
                mae_r=pos.mae_r,
                ts=eff_ts,
            )
            self.save_state(eff_ts)

        # 2. Check Stop-Loss (Option SL always active; Index Wick Extreme paused when spot is unavailable)
        index_sl_hit = bool(
            has_valid_spot
            and not check_stops_only
            and (
                (pos.option_type == "CE" and candle.low <= pos.index_stop_level)
                or (pos.option_type == "PE" and candle.high >= pos.index_stop_level)
            )
        )
        if curr_ltp <= pos.option_sl or index_sl_hit:
            reason = "BREAKEVEN_STOP" if pos.breakeven_armed else "FULL_STOP_LOSS"
            self._exit_position(candle, reason, curr_ltp, pre_fetched_ltp=curr_ltp, exit_ts=eff_ts, target_pos=pos)
            return

        # 3. Check Target Hit
        if curr_ltp >= pos.option_target:
            self._exit_position(candle, "TARGET_3R_HIT", curr_ltp, pre_fetched_ltp=curr_ltp, exit_ts=eff_ts, target_pos=pos)

    def _finalize_closed_position(
        self,
        *,
        pos: Position,
        fill_exit: float,
        eff_reason: str,
        eff_ts: datetime,
    ) -> None:
        orig_qty = pos.original_qty if pos.original_qty > 0 else pos.qty
        pnl_sign = -1.0 if pos.side == "SHORT" else 1.0
        charges = float(self.cfg.estimated_charges_per_trade or 0.0)

        if pos.exited_qty_accrued > 0:
            if pos.exited_qty_accrued < orig_qty and fill_exit > 0.0:
                rem = orig_qty - pos.exited_qty_accrued
                pos.realized_gross_accrued = round(
                    pos.realized_gross_accrued + ((fill_exit - pos.option_entry) * rem * pnl_sign),
                    4,
                )
                pos.exited_qty_accrued += rem
            gross_pnl = round(pos.realized_gross_accrued, 2)
            weighted_exit = round(
                pos.option_entry + ((gross_pnl / max(1, orig_qty)) * pnl_sign),
                4,
            )
        else:
            gross_pnl = round((fill_exit - pos.option_entry) * orig_qty * pnl_sign, 2)
            weighted_exit = fill_exit

        pnl_net = round(gross_pnl - charges, 2)

        pos.exit_time = eff_ts
        pos.option_exit = weighted_exit
        pos.exit_reason = eff_reason
        pos.gross_pnl = gross_pnl
        pos.charges = charges
        pos.realized_pnl = pnl_net
        pos.exit_verification_pending = False
        pos.exit_submission_unknown = False
        self.daily_realized_pnl = round(self.daily_realized_pnl + pnl_net, 2)

        if eff_reason == "FULL_STOP_LOSS":
            self.daily_full_sls += 1

        self.closed_positions.append(pos)
        if pos in self.recovered_positions:
            self.recovered_positions.remove(pos)
        self.position = self.recovered_positions[0] if self.recovered_positions else None
        if not self.has_unresolved_exposure:
            self._last_valid_option_ltp = None
            self._last_valid_option_quote_ts = None
            self._spot_outage_since = None
            self._spot_outage_warned = False

        trades_taken = max(self.trade_counter, len(self.closed_positions))
        cb_hit = (
            self.daily_full_sls >= self.cfg.max_daily_full_sls
            or self.daily_realized_pnl <= self.cfg.daily_max_loss
            or trades_taken >= self.cfg.max_daily_trades
        )
        if self.recovered_positions:
            self.state = EngineState.RECOVERY_REQUIRED
        elif self._daily_halt_reason in ("MULTIPLE_ORPHAN_POSITIONS", "ENTRY_RECONCILIATION_FAILED"):
            self.state = EngineState.DAILY_HALT
        elif eff_reason == "HARD_SQUAREOFF_1515":
            self._daily_halt_reason = "SESSION_END"
            self.state = EngineState.DAILY_HALT
        elif cb_hit:
            self._daily_halt_reason = "CIRCUIT_BREAKER"
            self.state = EngineState.DAILY_HALT
        else:
            self.state = EngineState.SCANNING_LIQUIDITY

        self._log_event(
            "POSITION_CLOSED",
            {
                "trade_id": pos.trade_id,
                "symbol": pos.option_symbol,
                "reason": eff_reason,
                "entry": pos.option_entry,
                "exit": weighted_exit,
                "qty": orig_qty,
                "gross_pnl": gross_pnl,
                "charges": charges,
                "pnl": pnl_net,
                "daily_pnl": self.daily_realized_pnl,
                "daily_full_sls": self.daily_full_sls,
            },
            symbol=pos.option_symbol,
            direction=pos.option_type,
            mfe_r=pos.mfe_r,
            mae_r=pos.mae_r,
            pnl_net=pnl_net,
            ts=eff_ts,
        )
        self.save_state(eff_ts)

    def _exit_position(
        self,
        candle: Optional[Candle] = None,
        reason: Optional[str] = None,
        sim_option_ltp: Optional[float] = None,
        pre_fetched_ltp: Optional[float] = None,
        exit_reason: Optional[str] = None,
        exit_ts: Optional[datetime] = None,
        target_pos: Optional[Position] = None,
    ) -> None:
        pos = target_pos if target_pos is not None else self.position
        if pos is None:
            return
        if pos.exit_submission_unknown or pos.exit_verification_pending:
            self._reconcile_exit_state(pos, candle, now_dt=exit_ts)
            return

        eff_reason = exit_reason or reason or "EXIT"
        eff_ts = candle.timestamp if candle is not None else (exit_ts or datetime.now(IST))
        eff_ts_ist = self._as_ist(eff_ts)

        # In live/OpenAlgo mode, reconcile broker position and open exit orders before placing a new exit order
        is_live_broker = (
            not self.cfg.paper_mode
            and not self.broker.offline_sim
            and self.broker.root_broker is not None
            and getattr(self.broker.root_broker, "mode", "").upper() != "SIMULATION"
        )
        exit_act = self._exit_action_for_pos(pos)
        if is_live_broker:
            pos_status, signed_qty, _ = self._inspect_broker_position(pos.option_symbol)
            if pos_status == "FLAT":
                self._sync_exit_fills_from_orderbook(pos)
                self._finalize_closed_position(
                    pos=pos,
                    fill_exit=float(pos.option_exit or pos.option_entry),
                    eff_reason=eff_reason,
                    eff_ts=eff_ts,
                )
                return
            if pos_status == "OPEN":
                pos.qty = abs(int(signed_qty))

        if pre_fetched_ltp is not None and pre_fetched_ltp > 0:
            exit_ltp = float(pre_fetched_ltp)
            self._record_valid_option_quote(exit_ltp, eff_ts_ist)
        else:
            quote_exit_ts = (
                self._as_ist(exit_ts)
                if exit_ts is not None
                else (
                    self._as_ist(candle.timestamp) + timedelta(minutes=1)
                    if candle is not None
                    else eff_ts_ist
                )
            )
            try:
                exit_ltp = self.broker.fetch_live_ltp(
                    pos.option_symbol,
                    self.opt_exchange,
                    fallback_sim_ltp=sim_option_ltp,
                    for_order_entry=True,
                    now_dt=quote_exit_ts,
                )
                self._record_valid_option_quote(exit_ltp, quote_exit_ts)
            except ValueError as exc:
                quote_age = (
                    (eff_ts_ist - self._as_ist(self._last_valid_option_quote_ts)).total_seconds()
                    if self._last_valid_option_quote_ts is not None
                    else None
                )
                if (
                    self._last_valid_option_ltp is not None
                    and self._last_valid_option_ltp > 0.0
                    and quote_age is not None
                    and 0.0 <= quote_age <= self.cfg.exit_fallback_quote_max_age_sec
                ):
                    exit_ltp = float(self._last_valid_option_ltp)
                    self._log_event(
                        "EMERGENCY_EXIT_FALLBACK_LTP",
                        {
                            "trade_id": pos.trade_id,
                            "symbol": pos.option_symbol,
                            "reason": eff_reason,
                            "fallback_ltp": exit_ltp,
                            "quote_age_sec": round(quote_age, 3),
                            "error": str(exc),
                        },
                        symbol=pos.option_symbol,
                        direction=pos.option_type,
                        ts=eff_ts,
                    )
                else:
                    exit_ltp = 0.0
                    self._log_event(
                        "EMERGENCY_MARKET_EXIT",
                        {
                            "trade_id": pos.trade_id,
                            "symbol": pos.option_symbol,
                            "reason": eff_reason,
                            "quote_age_sec": (round(quote_age, 3) if quote_age is not None else None),
                            "error": str(exc),
                        },
                        symbol=pos.option_symbol,
                        direction=pos.option_type,
                        ts=eff_ts,
                    )

        try:
            order = self.broker.place_exit_order(
                pos.option_symbol, self.opt_exchange, pos.qty, exit_ltp, action=exit_act
            )
        except Exception as exc:
            pos.exit_submission_unknown = True
            pos.exit_reason = eff_reason
            if self.state != EngineState.RECOVERY_REQUIRED:
                self.state = EngineState.EXIT_SUBMISSION_UNKNOWN
            self._log_event(
                "EXIT_SUBMISSION_UNKNOWN",
                {
                    "trade_id": pos.trade_id,
                    "symbol": pos.option_symbol,
                    "qty": pos.qty,
                    "action": exit_act,
                    "reason": eff_reason,
                    "error": str(exc),
                },
                symbol=pos.option_symbol,
                direction=pos.option_type,
                reject_reason="EXIT_SUBMISSION_UNKNOWN",
                ts=eff_ts,
            )
            self.save_state(eff_ts)
            return

        pos.exit_orderid = str(order.get("orderid") or pos.exit_orderid or "")
        fill_exit = float(order.get("fill_price") or exit_ltp)
        if is_live_broker:
            verify_exc = False
            try:
                ok_verified, verify_msg = _verify_protective_exit(
                    self.broker.root_broker,
                    pos.option_symbol,
                    self.opt_exchange,
                    order,
                    strategy=self.cfg.strategy_name,
                )
            except Exception as exc:
                ok_verified, verify_msg = False, f"verify_exception: {exc}"
                verify_exc = True

            self._sync_exit_fills_from_orderbook(pos)
            pos_status, signed_qty, _ = self._inspect_broker_position(pos.option_symbol)
            if pos_status == "OPEN":
                pos.qty = abs(int(signed_qty))

            if not ok_verified or pos_status != "FLAT" or verify_exc:
                pos.exit_verification_pending = True
                pos.exit_reason = eff_reason
                if pos.option_exit is None:
                    pos.option_exit = fill_exit
                self._log_event(
                    "EXIT_VERIFICATION_PENDING",
                    {
                        "trade_id": pos.trade_id,
                        "orderid": pos.exit_orderid,
                        "reason": eff_reason,
                        "remaining_qty": pos.qty,
                    },
                    symbol=pos.option_symbol,
                    direction=pos.option_type,
                    reject_reason=verify_msg,
                    mfe_r=pos.mfe_r,
                    mae_r=pos.mae_r,
                    ts=eff_ts,
                )
                self.save_state(eff_ts)
                return

        self._finalize_closed_position(
            pos=pos,
            fill_exit=fill_exit,
            eff_reason=eff_reason,
            eff_ts=eff_ts,
        )
