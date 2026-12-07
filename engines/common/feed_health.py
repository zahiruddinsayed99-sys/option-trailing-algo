"""Shared feed-health state machine, cross-process REST 429 guard, and exit verifier."""

from __future__ import annotations

import datetime
import json
import math
import os
import threading
import time
from typing import Any, Optional, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REST_RATE_LIMIT_LOCK_PATH = os.path.join(REPO_ROOT, "logs", "rest_rate_limit_lock.json")

FEED_LIVE = "FEED_LIVE"
FEED_STALE = "FEED_STALE"
FEED_RECOVERING = "FEED_RECOVERING"
FEED_DEAD = "FEED_DEAD"

FEED_STALE_THRESHOLD_SEC = 15.0
FEED_DEAD_TIMEOUT_SEC = 35.0
EQUITY_FEED_STALE_THRESHOLD_SEC = 30.0
EQUITY_FEED_DEAD_TIMEOUT_SEC = 60.0
FEED_RECOVERY_COOLDOWN_SEC = 5.0
FEED_REST_COOLDOWN_SEC = 60.0
FEED_MAX_RECOVERY_ATTEMPTS = 3

_LOCK_FILE_MUTEX = threading.Lock()


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _is_429_message(msg_or_exc: Any) -> bool:
    s = str(msg_or_exc or "").lower()
    return "429" in s or "too many requests" in s or "rate limit" in s


def _read_lock_payload(lock_path: str) -> dict:
    if not lock_path or not os.path.isfile(lock_path):
        return {}
    try:
        with open(lock_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_cross_process_cooldown_remaining(
    lock_path: str = REST_RATE_LIMIT_LOCK_PATH,
    now_epoch: Optional[float] = None,
) -> float:
    """Returns remaining seconds on the shared cross-process REST 429 cooldown lock."""
    now_t = time.time() if now_epoch is None else float(now_epoch)
    with _LOCK_FILE_MUTEX:
        payload = _read_lock_payload(lock_path)
    until_epoch = float(payload.get("until_epoch", 0.0) or 0.0)
    return max(0.0, until_epoch - now_t)


def is_cross_process_rate_limited(
    lock_path: str = REST_RATE_LIMIT_LOCK_PATH,
    now_epoch: Optional[float] = None,
) -> bool:
    """True when another process (or this process) holds an active REST cooldown lock."""
    return get_cross_process_cooldown_remaining(lock_path=lock_path, now_epoch=now_epoch) > 0.0


def trigger_cross_process_rate_limit(
    cooldown_sec: float = FEED_REST_COOLDOWN_SEC,
    reason: str = "http_429",
    source: str = "",
    lock_path: str = REST_RATE_LIMIT_LOCK_PATH,
    now_epoch: Optional[float] = None,
) -> float:
    """Atomically extends/writes logs/rest_rate_limit_lock.json so all engines pause REST calls."""
    now_t = time.time() if now_epoch is None else float(now_epoch)
    target_until = now_t + max(1.0, float(cooldown_sec))
    parent = os.path.dirname(lock_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _LOCK_FILE_MUTEX:
        existing = _read_lock_payload(lock_path)
        prev_until = float(existing.get("until_epoch", 0.0) or 0.0)
        new_until = max(prev_until, target_until)
        payload = {
            "until_epoch": round(new_until, 3),
            "cooldown_sec": float(cooldown_sec),
            "updated_at": datetime.datetime.now(IST).isoformat(),
            "pid": os.getpid(),
            "source": str(source or ""),
            "reason": str(reason or "http_429"),
        }
        tmp_path = f"{lock_path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, lock_path)
    return max(0.0, new_until - now_t)


def clear_cross_process_rate_limit(lock_path: str = REST_RATE_LIMIT_LOCK_PATH) -> None:
    with _LOCK_FILE_MUTEX:
        if lock_path and os.path.isfile(lock_path):
            try:
                os.remove(lock_path)
            except OSError:
                pass


def _parse_ts_ist(ts_val: Any, ref_ist: Optional[datetime.datetime] = None) -> Optional[datetime.datetime]:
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

    ref = ref_ist or datetime.datetime.now(IST)
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.datetime.strptime(s[:8], fmt).time()
            return datetime.datetime.combine(ref.date(), t, tzinfo=IST)
        except ValueError:
            continue
    return None


class FeedHealthMachine:
    """Per-symbol 4-state feed-health state machine (15s stale, 35s dead, 60s REST cooldown)."""

    def __init__(
        self,
        symbols=None,
        stale_threshold_sec: float = FEED_STALE_THRESHOLD_SEC,
        dead_timeout_sec: float = FEED_DEAD_TIMEOUT_SEC,
        recovery_cooldown_sec: float = FEED_RECOVERY_COOLDOWN_SEC,
        rest_cooldown_sec: float = FEED_REST_COOLDOWN_SEC,
        dead_probe_cooldown_sec: Optional[float] = None,
        max_recovery_attempts: int = FEED_MAX_RECOVERY_ATTEMPTS,
        rate_limit_lock_path: Optional[str] = REST_RATE_LIMIT_LOCK_PATH,
    ):
        self.stale_threshold_sec = float(stale_threshold_sec)
        self.dead_timeout_sec = float(dead_timeout_sec)
        self.recovery_cooldown_sec = float(recovery_cooldown_sec)
        self.rest_cooldown_sec = float(rest_cooldown_sec)
        self.dead_probe_cooldown_sec = float(
            dead_probe_cooldown_sec if dead_probe_cooldown_sec is not None else max(self.rest_cooldown_sec, 60.0)
        )
        self.max_recovery_attempts = int(max_recovery_attempts)
        self.rate_limit_lock_path = rate_limit_lock_path
        self._symbols = {}
        for sym in (symbols or []):
            self._ensure(sym)

    def _ensure(self, sym: str) -> dict:
        if sym not in self._symbols:
            self._symbols[sym] = {
                "state": FEED_LIVE,
                "last_exchange_ts": None,
                "last_local_recv_ts": None,
                "last_local_recv_mono": None,
                "last_valid_ltp": None,
                "stale_since_mono": None,
                "recovery_attempts": 0,
                "last_recovery_mono": None,
                "last_rest_probe_mono": None,
                "last_dead_probe_mono": None,
                "last_reject_reason": None,
                "reconcile_pending": False,
                "last_outage_sec": 0.0,
            }
        return self._symbols[sym]

    def get_record(self, sym: str) -> dict:
        return dict(self._ensure(sym))

    def get_state(self, sym: str) -> str:
        return self._ensure(sym)["state"]

    def is_live(self, sym: str) -> bool:
        rec = self._ensure(sym)
        return rec["state"] == FEED_LIVE and rec["last_valid_ltp"] is not None

    def needs_reconciliation(self, sym: Optional[str] = None) -> bool:
        if sym is not None:
            return bool(self._ensure(sym).get("reconcile_pending", False))
        return any(bool(r.get("reconcile_pending", False)) for r in self._symbols.values())

    def mark_reconciled(self, sym: Optional[str] = None) -> float:
        """Clears post-outage reconciliation flags and returns max resumed outage duration in seconds."""
        max_outage = 0.0
        targets = [self._ensure(sym)] if sym is not None else list(self._symbols.values())
        for rec in targets:
            max_outage = max(max_outage, float(rec.get("last_outage_sec", 0.0) or 0.0))
            rec["reconcile_pending"] = False
            rec["last_outage_sec"] = 0.0
        return max_outage

    def validate_quote(
        self,
        sym: str,
        q,
        now_ist: Optional[datetime.datetime] = None,
        now_mono: Optional[float] = None,
        allow_rest: bool = True,
        quote_age_sec: Optional[float] = None,
    ):
        """Validates quote structure, finite positive LTP, freshness, and monotonic exchange ts."""
        ref_ist = now_ist or datetime.datetime.now(IST)
        if ref_ist.tzinfo is None:
            ref_ist = ref_ist.replace(tzinfo=IST)
        else:
            ref_ist = ref_ist.astimezone(IST)

        if not isinstance(q, dict):
            return False, "empty_or_non_dict_quote", None

        raw_ltp = q.get("ltp")
        if isinstance(raw_ltp, bool) or raw_ltp is None:
            return False, "missing_ltp", None
        try:
            ltp = float(raw_ltp)
        except (TypeError, ValueError):
            return False, "non_numeric_ltp", None
        if math.isnan(ltp) or math.isinf(ltp) or ltp <= 0.0:
            return False, f"invalid_ltp({ltp})", None

        ex_raw = q.get("exchange_ts") or q.get("timestamp") or q.get("ltt")
        ex_ts = _parse_ts_ist(ex_raw, ref_ist=ref_ist)
        ex_age = (ref_ist - ex_ts).total_seconds() if ex_ts is not None else None
        rec = self._ensure(sym)
        if ex_ts is not None:
            if ex_age >= self.stale_threshold_sec:
                return False, f"stale_exchange_ts({ex_age:.1f}s)", ex_ts
            if rec["last_exchange_ts"] is not None and ex_ts < rec["last_exchange_ts"]:
                return False, "out_of_order_exchange_ts", ex_ts

        measured_age: Optional[float] = None
        if quote_age_sec is not None:
            measured_age = max(0.0, float(quote_age_sec))
        elif q.get("quote_age_sec") is not None:
            measured_age = max(0.0, float(q["quote_age_sec"]))
        elif ex_age is not None:
            measured_age = ex_age
        elif q.get("stale_cache") and now_mono is not None and rec["last_local_recv_mono"] is not None:
            measured_age = max(0.0, float(now_mono) - float(rec["last_local_recv_mono"]))

        if measured_age is not None and measured_age >= self.stale_threshold_sec:
            return False, f"stale_quote_age({measured_age:.1f}s)", ex_ts

        if q.get("stale_cache"):
            if allow_rest or measured_age is None:
                return False, "stale_cache_flag", ex_ts

        return True, ltp, ex_ts

    def process_quote(
        self,
        sym: str,
        q,
        now_ist: Optional[datetime.datetime] = None,
        now_mono: Optional[float] = None,
        allow_rest: bool = True,
        quote_age_sec: Optional[float] = None,
    ) -> str:
        """Evaluates incoming quote and transitions per-symbol feed state."""
        ref_ist = now_ist or datetime.datetime.now(IST)
        if ref_ist.tzinfo is None:
            ref_ist = ref_ist.replace(tzinfo=IST)
        else:
            ref_ist = ref_ist.astimezone(IST)
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        rec = self._ensure(sym)

        ok, result, ex_ts = self.validate_quote(
            sym,
            q,
            now_ist=ref_ist,
            now_mono=now_m,
            allow_rest=allow_rest,
            quote_age_sec=quote_age_sec,
        )
        if ok:
            prev_state = rec["state"]
            rec["state"] = FEED_LIVE
            rec["last_local_recv_ts"] = ref_ist
            is_cached = bool(isinstance(q, dict) and q.get("stale_cache"))
            if not is_cached:
                if quote_age_sec is not None:
                    rec["last_local_recv_mono"] = now_m - max(0.0, float(quote_age_sec))
                else:
                    rec["last_local_recv_mono"] = now_m
            elif rec["last_local_recv_mono"] is None:
                age_est = quote_age_sec if quote_age_sec is not None else (
                    q.get("quote_age_sec") if isinstance(q, dict) else None
                )
                rec["last_local_recv_mono"] = now_m - max(0.0, float(age_est or 0.0))
            rec["last_valid_ltp"] = result
            if ex_ts is not None:
                rec["last_exchange_ts"] = ex_ts
            stale_dur = (
                max(0.0, now_m - float(rec["stale_since_mono"]))
                if rec.get("stale_since_mono") is not None
                else 0.0
            )
            rec["stale_since_mono"] = None
            rec["recovery_attempts"] = 0
            rec["last_dead_probe_mono"] = None
            rec["last_reject_reason"] = None
            if prev_state != FEED_LIVE:
                rec["reconcile_pending"] = True
                rec["last_outage_sec"] = max(float(rec.get("last_outage_sec", 0.0) or 0.0), stale_dur)
                print(f"\n[FEED RESUMED | {sym}] {prev_state} -> FEED_LIVE @ ₹{result:.2f}")
            return FEED_LIVE

        rec["last_reject_reason"] = str(result)
        if rec["stale_since_mono"] is None:
            rec["stale_since_mono"] = now_m
        stale_age = now_m - rec["stale_since_mono"]

        if rec["state"] == FEED_LIVE:
            rec["state"] = FEED_STALE
            print(f"\n[FEED STALE | {sym}] FEED_LIVE -> FEED_STALE (reason={result})")
        elif rec["state"] in (FEED_STALE, FEED_RECOVERING):
            if stale_age >= self.dead_timeout_sec and rec["recovery_attempts"] >= self.max_recovery_attempts:
                rec["state"] = FEED_DEAD
                print(
                    f"\n[FEED DEAD | {sym}] Persistent dead feed ({stale_age:.1f}s, "
                    f"{rec['recovery_attempts']} recovery attempts, last={result})"
                )
        return rec["state"]

    def _is_rate_limited(self, broker: Any) -> bool:
        if getattr(broker, "is_rate_limited", None) and broker.is_rate_limited():
            return True
        if (
            self.rate_limit_lock_path
            and getattr(broker, "mode", "").upper() != "SIMULATION"
            and is_cross_process_rate_limited(lock_path=self.rate_limit_lock_path)
        ):
            return True
        return False

    def attempt_recovery(
        self,
        sym: str,
        broker: Any,
        exchange: str,
        now_ist: Optional[datetime.datetime] = None,
        now_mono: Optional[float] = None,
    ) -> str:
        """Controlled WS reconnect/resubscription + cooldown-respecting REST probe (continues slowly in FEED_DEAD)."""
        rec = self._ensure(sym)
        if rec["state"] == FEED_LIVE:
            return FEED_LIVE

        now_m = time.monotonic() if now_mono is None else float(now_mono)
        if rec["state"] == FEED_DEAD:
            last_dead = rec.get("last_dead_probe_mono")
            if last_dead is None:
                rec["last_dead_probe_mono"] = now_m
                return FEED_DEAD
            if (now_m - float(last_dead)) < self.dead_probe_cooldown_sec:
                return FEED_DEAD
            rec["last_dead_probe_mono"] = now_m
        else:
            if rec["state"] == FEED_STALE:
                rec["state"] = FEED_RECOVERING
            if rec["last_recovery_mono"] is not None and (now_m - rec["last_recovery_mono"]) < self.recovery_cooldown_sec:
                return rec["state"]

        rec["last_recovery_mono"] = now_m
        rec["recovery_attempts"] += 1

        if getattr(broker, "client", None):
            try:
                if not getattr(broker, "ws_connected", False) and hasattr(broker, "maybe_reconnect_ws"):
                    broker.maybe_reconnect_ws(now_mono=now_m)
                if getattr(broker, "ws_connected", False):
                    if hasattr(broker, "resubscribe_quote"):
                        try:
                            broker.resubscribe_quote(sym, exchange, now_mono=now_m)
                        except TypeError:
                            broker.resubscribe_quote(sym, exchange)
                    else:
                        with getattr(broker, "_sub_lock", _NullLock()):
                            if hasattr(broker, "subscribed"):
                                broker.subscribed.discard((sym, exchange))
                        if hasattr(broker, "ensure_subscribed"):
                            broker.ensure_subscribed(sym, exchange)
            except Exception:
                pass

        rest_cooldown_ok = (
            rec["last_rest_probe_mono"] is None
            or (now_m - rec["last_rest_probe_mono"]) >= self.rest_cooldown_sec
        )
        if not self._is_rate_limited(broker) and rest_cooldown_ok:
            rec["last_rest_probe_mono"] = now_m
            try:
                probe_q = broker.get_quote(
                    sym, exchange, advance_sim=False, allow_rest=True, for_order_entry=True
                )
                if probe_q is not None:
                    new_state = self.process_quote(sym, probe_q, now_ist=now_ist, now_mono=now_m)
                    if new_state == FEED_LIVE:
                        return FEED_LIVE
            except Exception as exc:
                if _is_429_message(exc):
                    if hasattr(broker, "_trigger_429_cooldown"):
                        broker._trigger_429_cooldown(self.rest_cooldown_sec)
                    elif self.rate_limit_lock_path:
                        trigger_cross_process_rate_limit(
                            self.rest_cooldown_sec,
                            reason=str(exc),
                            source=f"feed_health:{sym}",
                            lock_path=self.rate_limit_lock_path,
                        )

        stale_age = now_m - (rec["stale_since_mono"] if rec["stale_since_mono"] is not None else now_m)
        if stale_age >= self.dead_timeout_sec and rec["recovery_attempts"] >= self.max_recovery_attempts:
            rec["state"] = FEED_DEAD
            print(
                f"\n[FEED DEAD | {sym}] Recovery failed after {rec['recovery_attempts']} attempts "
                f"({stale_age:.1f}s stale)"
            )
        return rec["state"]


EquityFeedHealthMachine = FeedHealthMachine


def _handle_429_for_broker(broker: Any, msg_or_exc: Any, source: str, lock_path: Optional[str]) -> None:
    if hasattr(broker, "_trigger_429_cooldown"):
        broker._trigger_429_cooldown(FEED_REST_COOLDOWN_SEC)
    if lock_path and getattr(broker, "mode", "").upper() != "SIMULATION":
        trigger_cross_process_rate_limit(
            FEED_REST_COOLDOWN_SEC,
            reason=str(msg_or_exc),
            source=source,
            lock_path=lock_path,
        )


def _verify_protective_exit(
    broker: Any,
    sym: str,
    exchange: str,
    exit_resp: Any,
    strategy: str = "V1_Equity_Intraday_Engine",
    lock_path: Optional[str] = REST_RATE_LIMIT_LOCK_PATH,
) -> Tuple[bool, str]:
    """429-safe protective exit verifier checking orderbook/orderstatus AND positionbook/openposition."""
    if not isinstance(exit_resp, dict) or exit_resp.get("status") != "success":
        return False, f"Exit order failed/rejected: {exit_resp}"

    orderid = str(exit_resp.get("orderid") or "").strip()
    if not orderid:
        return False, "Missing orderid in exit response"

    if getattr(broker, "mode", "").upper() == "SIMULATION" or orderid.startswith("SIM-"):
        return True, f"SIM_VERIFIED:{orderid}"

    if getattr(broker, "is_rate_limited", None) and broker.is_rate_limited():
        return False, "429_rate_limited: broker cooldown active before exit verification"
    if lock_path and is_cross_process_rate_limited(lock_path=lock_path):
        return False, "429_rate_limited: cross-process REST cooldown active"

    client = getattr(broker, "client", None)
    if client is None and not (hasattr(broker, "get_orderbook") and hasattr(broker, "get_positions")):
        return False, "Broker client unavailable for exit verification"

    # 1. Verify order completion via orderbook (preferred) or orderstatus
    order_status = None
    try:
        used_orderbook = False
        if client is not None and hasattr(client, "orderbook"):
            used_orderbook = True
            ob = client.orderbook()
            if isinstance(ob, dict) and ob.get("status") == "error":
                msg = ob.get("message", "")
                if _is_429_message(msg):
                    _handle_429_for_broker(broker, msg, f"verify_exit_orderbook:{sym}", lock_path)
                    return False, f"429_rate_limited: orderbook returned {msg}"
                return False, f"Orderbook error: {msg}"
            orders = []
            if isinstance(ob, dict):
                d = ob.get("data", {})
                orders = d.get("orders", []) if isinstance(d, dict) else (d if isinstance(d, list) else [])
            for o in orders:
                if isinstance(o, dict) and str(o.get("orderid", "")) == orderid:
                    order_status = str(o.get("order_status") or o.get("status") or "").strip().lower()
                    break
        elif hasattr(broker, "get_orderbook"):
            used_orderbook = True
            orders = broker.get_orderbook()
            if orders is None:
                return False, "429_or_error: orderbook unavailable during exit verification"
            for o in orders:
                if isinstance(o, dict) and str(o.get("orderid", "")) == orderid:
                    order_status = str(o.get("order_status") or o.get("status") or "").strip().lower()
                    break

        if not order_status and client is not None and hasattr(client, "orderstatus"):
            st_resp = client.orderstatus(order_id=orderid, strategy=strategy)
            if isinstance(st_resp, dict):
                if st_resp.get("status") == "error":
                    msg = st_resp.get("message", "")
                    if _is_429_message(msg):
                        _handle_429_for_broker(broker, msg, f"verify_exit_orderstatus:{sym}", lock_path)
                        return False, f"429_rate_limited: orderstatus returned {msg}"
                    return False, f"orderstatus error: {msg}"
                data = st_resp.get("data", st_resp)
                if isinstance(data, dict):
                    order_status = str(data.get("order_status") or data.get("status") or "").strip().lower()
        elif used_orderbook and not order_status:
            return False, f"Order {orderid} not found in orderbook"
    except Exception as exc:
        if _is_429_message(exc):
            _handle_429_for_broker(broker, exc, f"verify_exit_order:{sym}", lock_path)
            return False, f"429_rate_limited: {exc}"
        return False, f"Order status verification error: {exc}"

    if order_status in ("rejected", "cancelled", "canceled", "failed", "open", "pending", "trigger pending"):
        return False, f"Order {orderid} not completed (status={order_status})"
    if order_status and order_status not in ("complete", "completed", "filled", "executed", "success", "traded"):
        return False, f"Unexpected order status for {orderid}: {order_status}"

    # 2. Verify broker net position is flat via positionbook (preferred) or openposition
    try:
        if client is not None and hasattr(client, "positionbook"):
            pb = client.positionbook()
            if isinstance(pb, dict):
                if pb.get("status") == "error":
                    msg = pb.get("message", "")
                    if _is_429_message(msg):
                        _handle_429_for_broker(broker, msg, f"verify_exit_positionbook:{sym}", lock_path)
                        return False, f"429_rate_limited: positionbook returned {msg}"
                    return False, f"positionbook error: {msg}"
                rows = pb.get("data", [])
                if isinstance(rows, list):
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        row_sym = str(row.get("symbol", "")).upper()
                        row_exch = str(row.get("exchange", exchange) or exchange).upper()
                        if row_sym == sym.upper() and row_exch == exchange.upper():
                            net_qty = int(float(row.get("quantity") or row.get("netqty") or row.get("net_quantity") or 0))
                            if net_qty != 0:
                                return False, f"Broker positionbook still open for {sym}: netqty={net_qty}"
        elif hasattr(broker, "get_positions"):
            rows = broker.get_positions()
            if rows is None:
                return False, "429_or_error: positionbook unavailable during exit verification"
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row_sym = str(row.get("symbol", "")).upper()
                row_exch = str(row.get("exchange", exchange) or exchange).upper()
                if row_sym == sym.upper() and row_exch == exchange.upper():
                    net_qty = int(float(row.get("quantity") or row.get("netqty") or row.get("net_quantity") or 0))
                    if net_qty != 0:
                        return False, f"Broker positionbook still open for {sym}: netqty={net_qty}"
        elif client is not None and hasattr(client, "openposition"):
            pos_resp = client.openposition(strategy=strategy, symbol=sym, exchange=exchange, product="MIS")
            if isinstance(pos_resp, dict):
                if pos_resp.get("status") == "error":
                    msg = pos_resp.get("message", "")
                    if _is_429_message(msg):
                        _handle_429_for_broker(broker, msg, f"verify_exit_openposition:{sym}", lock_path)
                        return False, f"429_rate_limited: openposition returned {msg}"
                    return False, f"openposition error: {msg}"
                data = pos_resp.get("data", pos_resp)
                if isinstance(data, dict):
                    net_qty = int(float(data.get("quantity") or data.get("netqty") or data.get("net_quantity") or 0))
                    if net_qty != 0:
                        return False, f"Broker openposition still open for {sym}: netqty={net_qty}"
    except Exception as exc:
        if _is_429_message(exc):
            _handle_429_for_broker(broker, exc, f"verify_exit_pos:{sym}", lock_path)
            return False, f"429_rate_limited: {exc}"
        return False, f"Position verification error: {exc}"

    return True, f"VERIFIED:{orderid}:{order_status or 'ok'}"


def inspect_broker_exposure(
    broker: Any,
    symbol: Optional[str] = None,
    exchange: Optional[str] = None,
) -> Tuple[str, int, float, Optional[list]]:
    """
    Inspects signed broker net quantity and returns (status, signed_qty, avg_price, all_positions).
    status is 'OPEN', 'FLAT', or 'API_ERROR' (when positions cannot be fetched cleanly).
    """
    if getattr(broker, "mode", "").upper() == "SIMULATION":
        if hasattr(broker, "get_positions"):
            rows = broker.get_positions()
            if not isinstance(rows, list):
                return "FLAT", 0, 0.0, []
        else:
            return "FLAT", 0, 0.0, []
    else:
        if not hasattr(broker, "get_positions"):
            return "API_ERROR", 0, 0.0, None
        try:
            rows = broker.get_positions()
        except Exception:
            return "API_ERROR", 0, 0.0, None
        if not isinstance(rows, list):
            return "API_ERROR", 0, 0.0, None

    if symbol is None:
        non_zero = [
            r for r in rows
            if isinstance(r, dict) and int(float(r.get("quantity") or r.get("netqty") or r.get("net_quantity") or 0)) != 0
        ]
        if non_zero:
            r0 = non_zero[0]
            q0 = int(float(r0.get("quantity") or r0.get("netqty") or r0.get("net_quantity") or 0))
            p0 = float(r0.get("average_price") or r0.get("avg_price") or 0.0)
            return "OPEN", q0, p0, rows
        return "FLAT", 0, 0.0, rows

    sym_u = str(symbol).strip().upper()
    exch_u = str(exchange).strip().upper() if exchange else None
    signed_total = 0
    avg_px = 0.0
    for r in rows:
        if not isinstance(r, dict):
            continue
        r_sym = str(r.get("symbol") or "").strip().upper()
        r_exch = str(r.get("exchange") or (exch_u or "")).strip().upper()
        if r_sym == sym_u and (exch_u is None or r_exch == exch_u):
            signed_total += int(float(r.get("quantity") or r.get("netqty") or r.get("net_quantity") or 0))
            rp = float(r.get("average_price") or r.get("avg_price") or 0.0)
            if rp > 0.0:
                avg_px = rp
    if signed_total != 0:
        return "OPEN", signed_total, avg_px, rows
    return "FLAT", 0, 0.0, rows


def reconcile_exit_before_submit(
    broker: Any,
    symbol: str,
    exchange: str,
    expected_action: str,
    expected_qty: int,
) -> dict:
    """
    Reconciles broker positions and orderbook before submitting any protective/market exit.
    Prevents duplicate exits when an earlier exit already executed or remains open/pending.
    """
    if getattr(broker, "mode", "").upper() == "SIMULATION":
        return {
            "decision": "PROCEED_EXIT",
            "effective_action": str(expected_action).upper(),
            "effective_qty": int(expected_qty),
            "open_exit_order": None,
            "filled_avg_price": 0.0,
        }

    pos_status, signed_qty, _, _ = inspect_broker_exposure(broker, symbol=symbol, exchange=exchange)
    if pos_status == "API_ERROR":
        return {
            "decision": "API_ERROR",
            "effective_action": str(expected_action).upper(),
            "effective_qty": int(expected_qty),
            "open_exit_order": None,
            "filled_avg_price": 0.0,
        }

    try:
        orders = broker.get_orderbook() if hasattr(broker, "get_orderbook") else None
    except Exception:
        orders = None
    if not isinstance(orders, list):
        return {
            "decision": "API_ERROR",
            "effective_action": str(expected_action).upper(),
            "effective_qty": abs(int(signed_qty)) or int(expected_qty),
            "open_exit_order": None,
            "filled_avg_price": 0.0,
        }

    sym_u = str(symbol).strip().upper()
    exch_u = str(exchange).strip().upper()
    eff_action = ("BUY" if signed_qty < 0 else "SELL") if signed_qty != 0 else str(expected_action).upper()
    last_fill_px = 0.0
    for o in orders:
        if not isinstance(o, dict):
            continue
        if str(o.get("symbol") or "").strip().upper() != sym_u:
            continue
        if str(o.get("exchange") or exch_u).strip().upper() != exch_u:
            continue
        if str(o.get("action") or "").strip().upper() != eff_action:
            continue
        st = str(o.get("order_status") or "").strip().lower()
        avg_p = float(o.get("average_price") or o.get("price") or 0.0)
        if int(o.get("filled_quantity", 0) or 0) > 0 and avg_p > 0.0:
            last_fill_px = avg_p
        if st in ("open", "pending", "partial", "trigger pending"):
            return {
                "decision": "WAIT_OPEN_EXIT",
                "effective_action": eff_action,
                "effective_qty": abs(int(signed_qty)) or int(expected_qty),
                "open_exit_order": o,
                "filled_avg_price": last_fill_px,
            }

    if pos_status == "FLAT":
        return {
            "decision": "ALREADY_FLAT",
            "effective_action": eff_action,
            "effective_qty": 0,
            "open_exit_order": None,
            "filled_avg_price": last_fill_px,
        }

    return {
        "decision": "PROCEED_EXIT",
        "effective_action": eff_action,
        "effective_qty": abs(int(signed_qty)),
        "open_exit_order": None,
        "filled_avg_price": last_fill_px,
    }
