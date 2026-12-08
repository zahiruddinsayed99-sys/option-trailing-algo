import argparse
from datetime import date, datetime, time as dt_time, timedelta
import json
import os
import sys
import time as pytime
from typing import Dict, List, Optional, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import config as root_config
from engines.common.feed_health import (
    FEED_DEAD,
    FEED_DEAD_TIMEOUT_SEC,
    FEED_LIVE,
    FEED_MAX_RECOVERY_ATTEMPTS,
    FEED_RECOVERING,
    FEED_STALE,
    FeedHealthMachine,
)
from engines.liquidity_vwap.engine import LiquidityVWAPEngine, SharedBrokerBridge
from engines.liquidity_vwap.models import Candle, EngineConfig, EngineState, LiquidityType

MAX_QUOTE_FAILURES = 10
FEED_PAUSE_POLL_SEC = 5.0
FEED_STALE_THRESHOLD_SEC = 30.0
FEED_RESUBSCRIBE_COOLDOWN_SEC = 30.0
FEED_REST_COOLDOWN_SEC = 60.0
PDH_PDL_CACHE_PATH = os.path.join(REPO_ROOT, "logs", "pdh_pdl_cache.json")
HISTORY_RETRY_DELAYS = (3.0, 6.0, 12.0)


class FeedHealthWatchdog:
    """
    Per-symbol WebSocket feed health watchdog for Liquidity VWAP runner.
    - Tracks last valid tick timestamp (30s stale threshold during active market hours)
    - Logs [FEED STALE] with symbol and tick age
    - Blocks stale cache values from updating bars, levels, or entry decisions
    - Performs controlled WS resubscription and REST fallback strictly honoring 60s global REST cooldown
    - Requires fresh WebSocket tick confirmation before resuming normal processing
    """

    def __init__(
        self,
        stale_threshold_sec: float = FEED_STALE_THRESHOLD_SEC,
        resubscribe_cooldown_sec: float = FEED_RESUBSCRIBE_COOLDOWN_SEC,
        rest_cooldown_sec: float = FEED_REST_COOLDOWN_SEC,
        dead_timeout_sec: float = FEED_DEAD_TIMEOUT_SEC,
        max_recovery_attempts: int = FEED_MAX_RECOVERY_ATTEMPTS,
    ):
        self.stale_threshold_sec = float(stale_threshold_sec)
        self.resubscribe_cooldown_sec = float(resubscribe_cooldown_sec)
        self.rest_cooldown_sec = float(rest_cooldown_sec)
        self.dead_timeout_sec = float(dead_timeout_sec)
        self.max_recovery_attempts = int(max_recovery_attempts)
        self.machine = FeedHealthMachine(
            stale_threshold_sec=self.stale_threshold_sec,
            dead_timeout_sec=self.dead_timeout_sec,
            recovery_cooldown_sec=self.resubscribe_cooldown_sec,
            rest_cooldown_sec=self.rest_cooldown_sec,
            max_recovery_attempts=self.max_recovery_attempts,
        )
        self._symbols: Dict[Tuple[str, str], Dict] = {}

    def _ensure(self, symbol: str, exchange: str) -> Dict:
        key = (symbol, exchange)
        if key not in self._symbols:
            self._symbols[key] = {
                "last_valid_tick_ts": None,
                "last_ws_tick_ts": None,
                "stale": False,
                "feed_state": FEED_LIVE,
                "stale_since": None,
                "last_stale_log_ts": 0.0,
                "last_rest_fallback_ts": 0.0,
                "resub_attempts": 0,
                "rest_fallback_attempts": 0,
                "reconcile_pending": False,
                "last_outage_sec": 0.0,
            }
        return self._symbols[key]

    def needs_reconciliation(self, symbol: str, exchange: str) -> bool:
        return bool(self._ensure(symbol, exchange).get("reconcile_pending", False))

    def mark_reconciled(self, symbol: str, exchange: str) -> float:
        rec = self._ensure(symbol, exchange)
        dur = float(rec.get("last_outage_sec", 0.0) or 0.0)
        rec["reconcile_pending"] = False
        rec["last_outage_sec"] = 0.0
        return dur

    def is_feed_dead(self, symbol: str, exchange: str) -> bool:
        return self._ensure(symbol, exchange).get("feed_state") == FEED_DEAD

    def mark_initialized(self, symbol: str, exchange: str, now_mono: Optional[float] = None) -> None:
        rec = self._ensure(symbol, exchange)
        now_m = pytime.monotonic() if now_mono is None else float(now_mono)
        if rec["last_valid_tick_ts"] is None:
            rec["last_valid_tick_ts"] = now_m

    def get_record(self, symbol: str, exchange: str) -> Dict:
        return dict(self._ensure(symbol, exchange))

    @staticmethod
    def is_active_market_hours(now_dt: datetime) -> bool:
        t = now_dt.time()
        return dt_time(9, 15) <= t < dt_time(15, 30)

    def poll_fresh_ltp(
        self,
        symbol: str,
        exchange: str,
        bridge: SharedBrokerBridge,
        now_dt: datetime,
        now_mono: Optional[float] = None,
        fallback_sim_ltp: Optional[float] = None,
    ) -> Tuple[Optional[float], bool]:
        """Returns (ltp, is_fresh_valid). Blocks stale cache and enforces 60s REST cooldown."""
        now_m = pytime.monotonic() if now_mono is None else float(now_mono)
        rec = self._ensure(symbol, exchange)

        if (
            bridge.offline_sim
            or root_config.MODE.upper() == "SIMULATION"
            or (bridge.root_broker is not None and bridge.root_broker.mode == "SIMULATION")
        ):
            ltp = bridge.fetch_live_ltp(
                symbol, exchange, fallback_sim_ltp=fallback_sim_ltp, for_order_entry=True
            )
            rec["last_valid_tick_ts"] = now_m
            rec["stale"] = False
            rec["stale_since"] = None
            return ltp, True

        rb = bridge.root_broker
        ws_connected = bool(
            rb is not None and (rb.is_ws_healthy() if hasattr(rb, "is_ws_healthy") else getattr(rb, "ws_connected", False))
        )
        if not ws_connected and rb is not None and hasattr(rb, "maybe_reconnect_ws"):
            if rb.maybe_reconnect_ws(now_mono=now_m):
                ws_connected = bool(getattr(rb, "ws_connected", False))

        if ws_connected:
            ws_ltp = bridge.fetch_ws_ltp(symbol, exchange)
            ws_tick_ts = (
                rb.get_ws_last_tick_ts(symbol, exchange)
                if hasattr(rb, "get_ws_last_tick_ts")
                else None
            )

            if ws_ltp is not None and ws_ltp > 0.0:
                confirmed_fresh = (
                    not rec["stale"]
                    or ws_tick_ts is None
                    or rec["stale_since"] is None
                    or ws_tick_ts > rec["stale_since"]
                )
                if confirmed_fresh:
                    was_stale = rec["stale"]
                    outage_sec = max(0.0, now_m - rec["stale_since"]) if (was_stale and rec["stale_since"] is not None) else 0.0
                    rec["stale"] = False
                    rec["feed_state"] = FEED_LIVE
                    rec["stale_since"] = None
                    rec["last_valid_tick_ts"] = now_m
                    rec["last_ws_tick_ts"] = ws_tick_ts or now_m
                    self.machine.process_quote(symbol, {"ltp": float(ws_ltp)}, now_ist=now_dt, now_mono=now_m)
                    if was_stale:
                        rec["reconcile_pending"] = True
                        rec["last_outage_sec"] = max(float(rec.get("last_outage_sec", 0.0) or 0.0), outage_sec)
                        print(f"\n[FEED RESUMED] Fresh WebSocket ticks confirmed for {exchange}:{symbol} @ {ws_ltp:.2f}.")
                    return float(ws_ltp), True

            # Stale or missing WS tick: measure age and block stale cache from reaching engine
            tick_age = (
                rb.get_ws_tick_age(symbol, exchange, now_mono=now_m)
                if hasattr(rb, "get_ws_tick_age")
                else None
            )
            if tick_age is None and rec["last_valid_tick_ts"] is not None:
                tick_age = max(0.0, now_m - rec["last_valid_tick_ts"])

            if (
                self.is_active_market_hours(now_dt)
                and tick_age is not None
                and tick_age >= self.stale_threshold_sec
            ):
                if not rec["stale"]:
                    rec["stale"] = True
                    rec["feed_state"] = FEED_STALE
                    rec["stale_since"] = now_m

                if (now_m - rec["last_stale_log_ts"]) >= 15.0:
                    rec["last_stale_log_ts"] = now_m
                    print(
                        f"\n[FEED STALE] {exchange}:{symbol} tick_age={tick_age:.1f}s "
                        f"(>= {self.stale_threshold_sec:.0f}s) — blocking stale updates; attempting controlled recovery."
                    )

                if hasattr(rb, "resubscribe_quote"):
                    if rb.resubscribe_quote(symbol, exchange, cooldown_sec=self.resubscribe_cooldown_sec):
                        rec["resub_attempts"] += 1
                        if rec["feed_state"] == FEED_STALE:
                            rec["feed_state"] = FEED_RECOVERING

                # Controlled REST fallback strictly honoring 60s global REST cooldown (never a 15s bypass)
                if (
                    not bridge.is_rate_limited()
                    and (now_m - rec["last_rest_fallback_ts"]) >= self.rest_cooldown_sec
                ):
                    rec["last_rest_fallback_ts"] = now_m
                    rec["rest_fallback_attempts"] += 1
                    try:
                        rb.get_quote(
                            symbol,
                            exchange,
                            advance_sim=False,
                            allow_rest=True,
                            for_order_entry=True,
                        )
                    except Exception:
                        pass

                stale_elapsed = max(0.0, now_m - rec["stale_since"]) if rec["stale_since"] is not None else 0.0
                if (
                    stale_elapsed >= self.dead_timeout_sec
                    and rec["resub_attempts"] >= self.max_recovery_attempts
                    and rec["feed_state"] != FEED_DEAD
                ):
                    rec["feed_state"] = FEED_DEAD
                    print(
                        f"\n[FEED DEAD] {exchange}:{symbol} recovery exhausted "
                        f"({rec['resub_attempts']} attempts, {stale_elapsed:.1f}s stale)."
                    )

            return None, False

        # Non-WS REST fallback path (still strictly respects 60s cooldown & blocks stale_cache)
        if bridge.is_rate_limited():
            if rec["last_valid_tick_ts"] is not None and self.is_active_market_hours(now_dt):
                age = max(0.0, now_m - rec["last_valid_tick_ts"])
                if age >= self.stale_threshold_sec and (now_m - rec["last_stale_log_ts"]) >= 15.0:
                    rec["stale"] = True
                    rec["last_stale_log_ts"] = now_m
                    print(f"\n[FEED STALE] {exchange}:{symbol} tick_age={age:.1f}s (60s REST cooldown active).")
            return None, False

        try:
            q = rb.get_quote(symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=True) if rb else None
        except Exception:
            q = None
        if isinstance(q, dict) and not q.get("stale_cache") and float(q.get("ltp", 0.0) or 0.0) > 0.0:
            rec["last_valid_tick_ts"] = now_m
            rec["stale"] = False
            rec["stale_since"] = None
            return float(q["ltp"]), True

        if rec["last_valid_tick_ts"] is not None and self.is_active_market_hours(now_dt):
            age = max(0.0, now_m - rec["last_valid_tick_ts"])
            if age >= self.stale_threshold_sec:
                rec["stale"] = True
                if (now_m - rec["last_stale_log_ts"]) >= 15.0:
                    rec["last_stale_log_ts"] = now_m
                    print(f"\n[FEED STALE] {exchange}:{symbol} tick_age={age:.1f}s.")
        return None, False


def _parse_candle_ts(ts_str: str) -> Optional[datetime]:
    s = str(ts_str or "").strip()
    if not s:
        return None
    if "+" in s and " " in s:
        s = s.split("+")[0].strip()
    elif "T" in s:
        s = s.replace("T", " ").split("+")[0].strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d-%m-%Y %H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def _load_pdh_pdl_cache(
    today: date, index_name: str, cache_path: str = PDH_PDL_CACHE_PATH
) -> Optional[Tuple[float, float, str]]:
    """Loads cached (date, index) PDH/PDL from disk if present and valid."""
    if not os.path.isfile(cache_path):
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        today_str = today.strftime("%Y-%m-%d")
        idx_key = index_name.strip().upper()
        entry = None
        if isinstance(data.get(today_str), dict):
            entry = data[today_str].get(idx_key)
        if entry is None:
            entry = data.get(f"{today_str}:{idx_key}")
        if isinstance(entry, dict):
            pdh = float(entry.get("pdh", 0.0) or 0.0)
            pdl = float(entry.get("pdl", 0.0) or 0.0)
            if pdh > 0.0 and pdl > 0.0:
                prev_ts = str(entry.get("prev_ts") or "CACHE")
                return pdh, pdl, prev_ts
    except Exception as exc:
        print(f"[CACHE WARN] Could not read {cache_path}: {exc}")
    return None


def _save_pdh_pdl_cache(
    today: date,
    index_name: str,
    pdh: float,
    pdl: float,
    prev_ts: str = "",
    source: str = "history",
    cache_path: str = PDH_PDL_CACHE_PATH,
) -> None:
    """Persists (date, index) -> {pdh, pdl} to disk safely."""
    cache_dir = os.path.dirname(cache_path)
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
    data: Dict = {}
    if os.path.isfile(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}

    today_str = today.strftime("%Y-%m-%d")
    idx_key = index_name.strip().upper()
    if not isinstance(data.get(today_str), dict):
        data[today_str] = {}
    data[today_str][idx_key] = {
        "pdh": round(float(pdh), 2),
        "pdl": round(float(pdl), 2),
        "prev_ts": str(prev_ts),
        "source": source,
    }
    tmp_path = f"{cache_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, cache_path)


def _recover_daily_stats_from_telemetry(
    today: date, telemetry_path: str
) -> Tuple[float, int, int]:
    """Recovers today's realized P&L, full SL count, and trade count from telemetry JSONL."""
    if not os.path.isfile(telemetry_path):
        return 0.0, 0, 0
    today_str = today.strftime("%Y-%m-%d")
    daily_pnl = 0.0
    full_sls = 0
    trade_count = 0
    try:
        with open(telemetry_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if (
                    str(rec.get("ts", "")).startswith(today_str)
                    and rec.get("mode") != "FORWARD_TEST"
                    and rec.get("event") == "POSITION_CLOSED"
                ):
                    trade_count += 1
                    daily_pnl += float(rec.get("pnl_net", rec.get("pnl", 0.0)) or 0.0)
                    if rec.get("reason") == "FULL_STOP_LOSS":
                        full_sls += 1
    except Exception:
        pass
    return round(daily_pnl, 2), full_sls, trade_count


def _load_pdh_pdl_from_telemetry(
    today: date, index_name: str, telemetry_path: str
) -> Optional[Tuple[float, float, str]]:
    """Recovers today's non-forward-test PRE_MARKET_SET PDH/PDL from telemetry JSONL if available."""
    if not os.path.isfile(telemetry_path):
        return None
    today_str = today.strftime("%Y-%m-%d")
    idx_key = index_name.strip().upper()
    last_match = None
    try:
        with open(telemetry_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if (
                    str(rec.get("ts", "")).startswith(today_str)
                    and rec.get("mode") != "FORWARD_TEST"
                    and str(rec.get("index", "")).upper() == idx_key
                    and rec.get("event") == "PRE_MARKET_SET"
                ):
                    pdh = float(rec.get("pdh", 0.0) or 0.0)
                    pdl = float(rec.get("pdl", 0.0) or 0.0)
                    if pdh > 0.0 and pdl > 0.0:
                        last_match = (pdh, pdl, "TELEMETRY_RECOVERY")
    except Exception:
        return None
    return last_match


def _fetch_history_with_429_retry(
    bridge: SharedBrokerBridge,
    spot_symbol: str,
    spot_exchange: str,
    interval: str,
    start_date: str,
    end_date: str,
    retry_delays: Tuple[float, ...] = HISTORY_RETRY_DELAYS,
) -> List[Dict]:
    """Calls bridge.fetch_history_throttled with 3s -> 6s -> 12s retry backoff on empty/429 responses."""
    for attempt in range(len(retry_delays) + 1):
        try:
            candles = bridge.fetch_history_throttled(
                symbol=spot_symbol,
                exchange=spot_exchange,
                interval=interval,
                start_date=start_date,
                end_date=end_date,
            )
            if candles:
                return candles
        except Exception as exc:
            print(f"[HISTORY WARN] {spot_exchange}:{spot_symbol} ({interval}) failed: {exc}")

        if bridge.is_rate_limited():
            print(
                f"[FEED PAUSED - 429 COOLDOWN] Skipping further {interval} history retries for "
                f"{spot_exchange}:{spot_symbol} until 60s cooldown clears."
            )
            return []

        if attempt < len(retry_delays):
            delay = retry_delays[attempt]
            print(
                f"[HISTORY RETRY] {spot_exchange}:{spot_symbol} ({interval}) empty/429 — "
                f"backing off {delay:.0f}s (attempt {attempt + 1}/{len(retry_delays)})..."
            )
            pytime.sleep(delay)
    return []


def _fetch_pdh_pdl(
    bridge: SharedBrokerBridge,
    spot_symbol: str,
    spot_exchange: str,
    today: date,
    retry_delays: Tuple[float, ...] = HISTORY_RETRY_DELAYS,
):
    """Fetches prior completed trading day's High/Low from 1D ('D') candles with 429 retry backoff."""
    start_str = (today - timedelta(days=10)).strftime("%Y-%m-%d")
    end_str = today.strftime("%Y-%m-%d")
    today_str = today.strftime("%Y-%m-%d")

    candles = _fetch_history_with_429_retry(
        bridge=bridge,
        spot_symbol=spot_symbol,
        spot_exchange=spot_exchange,
        interval="D",
        start_date=start_str,
        end_date=end_str,
        retry_delays=retry_delays,
    )

    prior_days = []
    for c in candles:
        ts_s = str(c.get("timestamp", ""))
        if ts_s.startswith(today_str):
            continue
        if float(c.get("high", 0) or 0) > 0 and float(c.get("low", 0) or 0) > 0:
            prior_days.append(c)

    if not prior_days:
        return None, None, None

    prev = prior_days[-1]
    return float(prev["high"]), float(prev["low"]), str(prev.get("timestamp", ""))


def _resolve_pdh_pdl(
    bridge: SharedBrokerBridge,
    engine: LiquidityVWAPEngine,
    spot_symbol: str,
    spot_exchange: str,
    today: date,
    cli_pdh: Optional[float] = None,
    cli_pdl: Optional[float] = None,
    cache_path: str = PDH_PDL_CACHE_PATH,
    retry_delays: Tuple[float, ...] = HISTORY_RETRY_DELAYS,
) -> Tuple[Optional[float], Optional[float], Optional[str], str]:
    """
    Resolves (pdh, pdl, prev_ts, source) via priority order:
      1. Explicit --pdh / --pdl CLI overrides
      2. Daily disk cache (logs/pdh_pdl_cache.json)
      3. OpenAlgo 1D ('D') history with 3s -> 6s -> 12s backoff
      4. Today's telemetry recovery / SIMULATION fallback
    """
    if cli_pdh is not None and cli_pdl is not None:
        _save_pdh_pdl_cache(
            today, spot_symbol, cli_pdh, cli_pdl, prev_ts="CLI_OVERRIDE", source="cli", cache_path=cache_path
        )
        return float(cli_pdh), float(cli_pdl), "CLI_OVERRIDE", "cli"

    cached = _load_pdh_pdl_cache(today, spot_symbol, cache_path=cache_path)
    if cached is not None:
        pdh, pdl, prev_ts = cached
        return pdh, pdl, prev_ts, "cache"

    pdh, pdl, prev_ts = _fetch_pdh_pdl(
        bridge, spot_symbol, spot_exchange, today, retry_delays=retry_delays
    )
    if pdh is not None and pdl is not None:
        _save_pdh_pdl_cache(
            today, spot_symbol, pdh, pdl, prev_ts=str(prev_ts), source="history", cache_path=cache_path
        )
        return pdh, pdl, str(prev_ts), "history"

    recovered = _load_pdh_pdl_from_telemetry(today, spot_symbol, engine.cfg.telemetry_log_path)
    if recovered is not None:
        pdh, pdl, prev_ts = recovered
        _save_pdh_pdl_cache(
            today, spot_symbol, pdh, pdl, prev_ts=prev_ts, source="telemetry", cache_path=cache_path
        )
        return pdh, pdl, prev_ts, "telemetry"

    if root_config.MODE.upper() == "SIMULATION":
        pdh, pdl = (84286.18, 83208.33) if spot_symbol == "SENSEX" else (25909.15, 25565.90)
        return pdh, pdl, "SIM_PREV", "simulation"

    return None, None, None, "unavailable"


def _hydrate_today_1m_bars(
    engine: LiquidityVWAPEngine,
    bridge: SharedBrokerBridge,
    spot_symbol: str,
    spot_exchange: str,
    today: date,
    retry_delays: Tuple[float, ...] = HISTORY_RETRY_DELAYS,
) -> int:
    """Hydrates completed today 1m candles with 429 retry backoff; degrades gracefully to live WS ticks."""
    today_str = today.strftime("%Y-%m-%d")
    now = datetime.now()
    now_minute = now.replace(second=0, microsecond=0)

    # Before 09:16 IST there are no completed 1m bars yet, so skip unnecessary retries
    effective_delays = retry_delays if now.time() >= dt_time(9, 16) else ()
    raw_bars = _fetch_history_with_429_retry(
        bridge=bridge,
        spot_symbol=spot_symbol,
        spot_exchange=spot_exchange,
        interval="1m",
        start_date=today_str,
        end_date=today_str,
        retry_delays=effective_delays,
    )
    if not raw_bars:
        if now.time() >= dt_time(9, 16):
            print(
                f"[HYDRATION WARNING] 1m history unavailable for {spot_exchange}:{spot_symbol} "
                "(429/empty after retries); continuing seamlessly with live WebSocket ticks."
            )
        return 0

    hydrated = 0
    for row in raw_bars:
        dt = _parse_candle_ts(row.get("timestamp", ""))
        if dt is None or dt.date() != today:
            continue
        dt_min = dt.replace(second=0, microsecond=0)
        if dt_min >= now_minute:
            # Drop current in-progress 1m bar to prevent double-counting
            continue
        t = dt_min.time()
        if t < engine.cfg.market_open:
            continue
        candle = Candle(
            timestamp=dt_min,
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row.get("volume", 0.0) or 0.0),
        )
        allow_fresh = engine.cfg.morning_window_start <= t <= engine.cfg.midday_marking_end
        if engine.tracker.on_1m_candle(candle, allow_fresh_marking=allow_fresh):
            hydrated += 1
    return hydrated


def _process_live_tick_step(
    *,
    engine: LiquidityVWAPEngine,
    bridge: SharedBrokerBridge,
    watchdog: FeedHealthWatchdog,
    cfg: EngineConfig,
    idx: str,
    spot_symbol: str,
    spot_exchange: str,
    now: datetime,
    current_bar: Optional[Candle],
    fallback_sim_ltp: Optional[float] = None,
) -> Tuple[Optional[Candle], bool, float]:
    """
    Executes one live-runner polling iteration.
    Returns (updated_current_bar, should_break, sleep_seconds).
    """
    now_t = now.time()

    if engine.state == EngineState.DAILY_HALT and not engine.has_unresolved_exposure:
        print("\n[HALT] Engine reached DAILY_HALT. Stopping cleanly.")
        return current_bar, True, 0.0

    # 1. Hard 15:15 IST square-off (P0-1): never break while position/recovered exposure remains unresolved
    if now_t >= cfg.hard_squareoff_time:
        if current_bar is not None and current_bar.timestamp.time() < cfg.hard_squareoff_time:
            engine.on_1m_bar(current_bar, eval_dt=now)
        engine.force_squareoff_eod(now, exit_reason="HARD_SQUAREOFF_1515")
        if engine.has_unresolved_exposure:
            syms = [p.option_symbol for p in (engine.recovered_positions or ([engine.position] if engine.position else []))]
            print(
                f"\n[EOD CRITICAL] Exposure still open ({syms}) — retrying exit/reconciliation before shutdown."
            )
            return current_bar, False, FEED_PAUSE_POLL_SEC
        print(f"\n[EOD] Reached {cfg.hard_squareoff_time.strftime('%H:%M')} IST square-off. Exiting.")
        return current_bar, True, 0.0

    if now_t < cfg.market_open:
        return current_bar, False, cfg.quote_cooldown_sec

    # P1-4 / Session-boundary expiry: expire ALL active morning sweeps (including FSH/FSL) at 11:30 & all sweeps at 14:45
    if engine.active_sweep is not None:
        sess = getattr(engine.active_sweep, "session_window", "") or (
            "MORNING" if engine.active_sweep.sweep_candle_time.time() <= cfg.morning_window_end else "AFTERNOON"
        )
        morning_expired = sess == "MORNING" and now_t >= cfg.morning_window_end
        afternoon_expired = now_t >= cfg.afternoon_window_end
        if morning_expired or afternoon_expired:
            engine.expire_stale_window_sweep(now)

    # 2. Poll spot feed; if stale, decouple open-position option SL/Target monitoring from spot skip
    spot_ltp, is_fresh_tick = watchdog.poll_fresh_ltp(
        spot_symbol,
        spot_exchange,
        bridge=bridge,
        now_dt=now,
        fallback_sim_ltp=fallback_sim_ltp,
    )
    spot_valid = bool(is_fresh_tick and spot_ltp is not None and spot_ltp > 0.0)

    if not spot_valid:
        if engine.has_unresolved_exposure:
            opt_sym = engine.position.option_symbol if engine.position else engine.recovered_positions[0].option_symbol
            watchdog.mark_initialized(opt_sym, engine.opt_exchange)
            if bridge.root_broker is not None and getattr(bridge.root_broker, "ws_connected", False):
                watchdog.poll_fresh_ltp(
                    opt_sym,
                    engine.opt_exchange,
                    bridge=bridge,
                    now_dt=now,
                )
            if watchdog.is_feed_dead(opt_sym, engine.opt_exchange):
                engine.force_squareoff_eod(now, exit_reason="FEED_DEAD_EMERGENCY_EXIT")
            else:
                # Keep option SL / BE / Target monitoring active with spot_ltp=None (index SL paused)
                engine.check_open_position_tick(now, spot_ltp=None)
        sleep_sec = FEED_PAUSE_POLL_SEC if (
            bridge.is_rate_limited() or watchdog.get_record(spot_symbol, spot_exchange).get("stale")
        ) else cfg.quote_cooldown_sec
        return current_bar, False, sleep_sec

    assert spot_ltp is not None
    # Post-outage broker reconciliation & 1m bar backfill BEFORE processing the resumed candle
    if watchdog.needs_reconciliation(spot_symbol, spot_exchange):
        outage_sec = watchdog.mark_reconciled(spot_symbol, spot_exchange)
        engine.reconcile_after_outage(now)
        if (
            outage_sec >= 60.0
            and not bridge.is_rate_limited()
            and hasattr(bridge.root_broker, "fetch_intraday_history")
        ):
            _hydrate_today_1m_bars(engine, bridge, spot_symbol, spot_exchange, now.date(), retry_delays=())

    # 3. Update 1m spot bar continuously (even if option feed pauses)
    bar_minute = now.replace(second=0, microsecond=0)
    if current_bar is None:
        current_bar = Candle(
            timestamp=bar_minute,
            open=spot_ltp,
            high=spot_ltp,
            low=spot_ltp,
            close=spot_ltp,
            volume=0.0,
        )
    elif bar_minute > current_bar.timestamp:
        engine.on_1m_bar(current_bar, eval_dt=now)
        current_bar = Candle(
            timestamp=bar_minute,
            open=spot_ltp,
            high=spot_ltp,
            low=spot_ltp,
            close=spot_ltp,
            volume=0.0,
        )
    else:
        current_bar.high = max(current_bar.high, spot_ltp)
        current_bar.low = min(current_bar.low, spot_ltp)
        current_bar.close = spot_ltp

    # 4. Monitor active/recovered option positions (refresh option watchdog, then run tick checks)
    if engine.has_unresolved_exposure:
        opt_sym = engine.position.option_symbol if engine.position else engine.recovered_positions[0].option_symbol
        watchdog.mark_initialized(opt_sym, engine.opt_exchange)
        if bridge.root_broker is not None and getattr(bridge.root_broker, "ws_connected", False):
            watchdog.poll_fresh_ltp(
                opt_sym,
                engine.opt_exchange,
                bridge=bridge,
                now_dt=now,
            )
        if engine.has_unresolved_exposure:
            if watchdog.is_feed_dead(opt_sym, engine.opt_exchange):
                engine.force_squareoff_eod(now, spot_ltp=spot_ltp, exit_reason="FEED_DEAD_EMERGENCY_EXIT")
            else:
                engine.check_open_position_tick(now, spot_ltp=spot_ltp)

    pos_s = f" | POS {engine.position.option_symbol}" if engine.position else ""
    print(
        f"  [{now.strftime('%H:%M:%S')}] {idx} {spot_ltp:.2f} | Levels {len(engine.tracker.levels)} | {engine.state.value}{pos_s}   ",
        end="\r",
        flush=True,
    )
    return current_bar, False, cfg.quote_cooldown_sec


def run_live(
    auto_mode: bool = False,
    preferred_index: str = "AUTO",
    paper_override: Optional[bool] = None,
    cli_pdh: Optional[float] = None,
    cli_pdl: Optional[float] = None,
    skip_history: bool = False,
) -> None:
    if not getattr(root_config, "ENABLE_LIQUIDITY_VWAP_ENGINE", True):
        print("[LIQ_VWAP] Disabled via config.ENABLE_LIQUIDITY_VWAP_ENGINE=False. Exiting.")
        return

    cfg = EngineConfig()
    if paper_override is not None:
        cfg.paper_mode = paper_override
    cfg.telemetry_mode_tag = "PAPER" if cfg.paper_mode else "LIVE"

    bridge = SharedBrokerBridge(cfg=cfg, offline_sim=False)
    try:
        today = date.today()
        idx, exp_dt, dte = bridge.select_active_index_and_expiry(
            today=today, preferred_index=preferred_index
        )
        expiry_str = exp_dt.strftime("%d%b%y").upper()
        spot_symbol = idx
        spot_exchange = "BSE_INDEX" if idx == "SENSEX" else "NSE_INDEX"

        print(
            f"\n=== 1-LOT LIQUIDITY SWEEP + VWAP ENGINE [{cfg.telemetry_mode_tag} | {root_config.MODE}] ==="
            f"\n[INIT] Index: {idx} ({'BFO' if idx == 'SENSEX' else 'NFO'}) | Expiry: {expiry_str} ({dte} DTE)"
            f" | 1 Lot = {cfg.lot_sizes[idx]} | Cooldown: {cfg.quote_cooldown_sec:.1f}s"
            f" | Telemetry: {cfg.telemetry_log_path}"
        )

        engine = LiquidityVWAPEngine(cfg=cfg, broker=bridge, index_name=idx, expiry_str=expiry_str)
        rec_pnl, rec_sls, rec_trades = _recover_daily_stats_from_telemetry(today, cfg.telemetry_log_path)
        engine.daily_realized_pnl = rec_pnl
        engine.daily_full_sls = rec_sls
        engine.trade_counter = rec_trades
        if (
            rec_pnl <= cfg.daily_max_loss
            or rec_sls >= cfg.max_daily_full_sls
            or rec_trades >= cfg.max_daily_trades
        ):
            print(
                f"[DAILY CAP REACHED] Recovered today P&L ₹{rec_pnl:.2f} (cap ₹{cfg.daily_max_loss:.2f}) "
                f"| Full SLs: {rec_sls}/{cfg.max_daily_full_sls} | Trades: {rec_trades}/{cfg.max_daily_trades}. Halting."
            )
            return

        pdh, pdl, prev_ts, pdh_source = _resolve_pdh_pdl(
            bridge=bridge,
            engine=engine,
            spot_symbol=spot_symbol,
            spot_exchange=spot_exchange,
            today=today,
            cli_pdh=cli_pdh,
            cli_pdl=cli_pdl,
        )
        now = datetime.now()
        engine.reconcile_on_startup(now)
        if pdh is not None and pdl is not None:
            engine.initialize_pre_market(pdh=pdh, pdl=pdl, ts=now)
            print(f"[PRE-MARKET | {pdh_source.upper()}] Prior Day ({prev_ts}) -> PDH: {pdh:.2f} | PDL: {pdl:.2f}")
        elif engine.has_unresolved_exposure or engine.state == EngineState.RECOVERY_REQUIRED:
            engine._entry_blocked_unreconciled = True
            print(
                f"[STARTUP OUTAGE RECOVERY] 1D PDH/PDL unavailable for {spot_exchange}:{spot_symbol}, "
                "but open broker/persisted exposure exists — blocking new entries and entering position recovery loop."
            )
        elif now.time() > engine.cfg.morning_window_end:
            # Past 11:30 IST, PDH/PDL morning window is closed; afternoon trades use Fresh Swing levels only
            print(
                f"[PRE-MARKET WARNING] 1D PDH/PDL unavailable for {spot_exchange}:{spot_symbol}; "
                f"past {engine.cfg.morning_window_end.strftime('%H:%M')} IST, continuing for Fresh Swing High/Low session."
            )
            engine.state = EngineState.PRE_MARKET_LEVELS_SET
        else:
            print(f"[ABORT] Unable to fetch 1D PDH/PDL for {spot_exchange}:{spot_symbol}. Check OpenAlgo session or pass --pdh/--pdl.")
            return

        # Subscribe spot upfront on WebSocket (zero-REST tick stream)
        bridge.ensure_subscribed(spot_symbol, spot_exchange)

        now = datetime.now()
        skip_reason = None
        if skip_history:
            skip_reason = "--skip-history"
        elif pdh_source in ("cache", "cli") and now.time() < dt_time(9, 20):
            skip_reason = f"{pdh_source.upper()} PDH/PDL loaded before 09:20 IST"
        elif bridge.is_rate_limited():
            skip_reason = "429 cooldown active"

        if skip_reason:
            hydrated = 0
            print(f"[HYDRATION SKIPPED] {skip_reason} — aggregating 1m bars purely from live WebSocket ticks.")
        else:
            hydrated = _hydrate_today_1m_bars(engine, bridge, spot_symbol, spot_exchange, today)
            now = datetime.now()
        if (engine._daily_halt_reason or engine.state == EngineState.DAILY_HALT) and not engine.has_unresolved_exposure:
            engine.state = EngineState.DAILY_HALT
            print(
                f"[HALT RESTORED] Persisted DAILY_HALT ({engine._daily_halt_reason or 'DAILY_HALT'}). Halting."
            )
            return
        if not engine.has_unresolved_exposure and engine.state != EngineState.RECOVERY_REQUIRED:
            if engine.cfg.market_open <= now.time() < engine.cfg.morning_window_start:
                engine.state = EngineState.OPENING_COOLDOWN
            elif now.time() >= engine.cfg.morning_window_start:
                engine.state = EngineState.SCANNING_LIQUIDITY
        print(
            f"[HYDRATED] {hydrated} 1m bars | Levels: {list(engine.tracker.levels.keys())} "
            f"| Daily P&L: ₹{engine.daily_realized_pnl:.2f} (Cap: ₹{cfg.daily_max_loss:.0f})"
        )

        current_bar: Optional[Candle] = None
        watchdog = FeedHealthWatchdog()
        watchdog.mark_initialized(spot_symbol, spot_exchange)

        while True:
            try:
                now = datetime.now()
                current_bar, should_break, sleep_sec = _process_live_tick_step(
                    engine=engine,
                    bridge=bridge,
                    watchdog=watchdog,
                    cfg=cfg,
                    idx=idx,
                    spot_symbol=spot_symbol,
                    spot_exchange=spot_exchange,
                    now=now,
                    current_bar=current_bar,
                    fallback_sim_ltp=84050.0 if root_config.MODE == "SIMULATION" else None,
                )
                if should_break:
                    break
                pytime.sleep(sleep_sec)
            except Exception as loop_exc:
                print(f"\n[LOOP EXCEPTION GUARD] LIQ_VWAP iteration error: {loop_exc} — retaining state & retrying in {FEED_PAUSE_POLL_SEC:.0f}s.")
                try:
                    engine.save_state(datetime.now())
                except Exception:
                    pass
                pytime.sleep(FEED_PAUSE_POLL_SEC)
    except KeyboardInterrupt:
        print("\n[SHUTDOWN] Interrupted by user.")
    finally:
        bridge.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="1-Lot Liquidity Sweep + VWAP Live/Paper Runner")
    parser.add_argument("--auto", action="store_true", help="Non-interactive auto mode (used by morning_launch.py)")
    parser.add_argument("--index", default="AUTO", choices=["AUTO", "SENSEX", "NIFTY"])
    parser.add_argument("--pdh", type=float, default=None, help="Manual Previous Day High override")
    parser.add_argument("--pdl", type=float, default=None, help="Manual Previous Day Low override")
    parser.add_argument(
        "--skip-history",
        action="store_true",
        help="Skip REST 1m history hydration and aggregate 1m bars purely from live WebSocket ticks",
    )
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("--paper", action="store_true", help="Force paper mode (no real orders)")
    mode_grp.add_argument("--live", action="store_true", help="Disable paper mode (respects OpenAlgo mode)")
    args, _ = parser.parse_known_args()

    if (args.pdh is None) != (args.pdl is None):
        parser.error("Both --pdh and --pdl must be provided together.")
    if args.pdh is not None and args.pdl is not None:
        if args.pdh <= 0 or args.pdl <= 0 or args.pdh < args.pdl:
            parser.error("--pdh and --pdl must be positive with --pdh >= --pdl.")

    paper_override = True if args.paper else (False if args.live else None)
    run_live(
        auto_mode=args.auto,
        preferred_index=args.index,
        paper_override=paper_override,
        cli_pdh=args.pdh,
        cli_pdl=args.pdl,
        skip_history=args.skip_history,
    )


if __name__ == "__main__":
    main()
