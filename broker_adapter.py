import datetime
import os
import threading
import time
import config
from engines.common.feed_health import (
    REST_RATE_LIMIT_LOCK_PATH,
    is_cross_process_rate_limited,
    trigger_cross_process_rate_limit,
)


class BrokerAdapter:
  """Unified adapter supporting SIMULATION and OpenAlgo WebSocket + REST modes."""

  def __init__(self):
    self.mode = config.MODE.upper()
    self.client = None
    self.ws_connected = False
    self.subscribed = set()
    self._sub_lock = threading.Lock()
    self._quote_lock = threading.Lock()
    self._order_lock = threading.Lock()
    self._reconnect_lock = threading.Lock()
    self._quote_cache = {}
    self._ws_quotes = {}
    self._ws_last_valid_ts = {}
    self._last_resub_ts = {}
    self._last_rest_quote_ts = 0.0
    self._rate_limit_until = 0.0
    self._ws_reconnect_attempts = 0
    self._ws_next_reconnect_mono = 0.0
    self._ws_conn_generation = 0
    self._ws_replayed_generation = -1
    self._last_ws_connect_err = None
    self._rest_timeout_sec = max(
        1.0,
        float(getattr(config, "OPENALGO_HTTP_TIMEOUT", os.getenv("OPENALGO_HTTP_TIMEOUT", "8.0"))),
    )
    self._rate_limit_lock_path = REST_RATE_LIMIT_LOCK_PATH
    self._analyze_mode_cache = None
    self._analyze_mode_checked_ts = 0.0
    self._sim_orders = {}
    self._sim_positions = {}
    self._sim_order_seq = 0
    self.sim_step = 0
    self.sim_opt_vol = 0.0
    self.sim_regime = os.getenv("SIM_REGIME", "BULLISH").upper()
    self.sim_equity_steps = {}
    self.sim_prices = [
        180.0, 182.0, 181.0, 184.0,  # Candle 1 (Observe)
        185.0, 188.0, 186.0, 189.0,  # Candle 2 (Observe)
        188.0, 190.0, 187.0, 189.5,  # Candle 3 (Observe)
        189.0, 191.0, 188.5, 190.0,  # Candle 4 (Observe -> Base High ~ 191.0, Base Low ~ 180.0)
        190.5, 192.0, 194.0, 196.5,  # Candle 5 (Breakout > 191.0 -> ENTRY @ ~196.5)
        198.0, 205.0, 212.0, 222.0,  # Candle 6 (+1.5R Breakeven)
        235.0, 250.0, 265.0, 280.0,  # Candle 7 (+2.5R -> +1R Profit Lock)
        295.0, 315.0, 335.0, 340.0,  # Candle 8 (+50% Surge -> Stage 2 Trail)
        335.0, 315.0, 295.0, 278.0,  # Candle 9 (Pullback -> Stage 2 Trailing SL Exit)
    ]

    # Pre-configured simulated price progressions for Cash Equities (BULLISH & BEARISH)
    self.sim_equity_prices = {
        "BULLISH": {
            "TCS": [
                # Candle 1 (Breakout: Close 3525.0 > Base High 3520.0 & VWAP 3510.0)
                3515.0, 3518.0, 3522.0, 3525.0,
                # Candle 2 (Stage 1 Progression: Hits 3565.0 >= +1.5R 3562.5 -> BE Lock)
                3535.0, 3545.0, 3555.0, 3565.0,
                # Candle 3 (Stage 2 Progression: Hits 3590.0 >= +2.5R 3587.5 -> +1R Lock & Trail)
                3572.0, 3578.0, 3585.0, 3590.0,
                # Candle 4 (Hard Target: Hits 3628.0 >= +4.0R 3625.0 -> Immediate Exit)
                3600.0, 3610.0, 3620.0, 3628.0,
            ],
            "RELIANCE": [
                # Candle 1 (Breakout: Close 2505.0 > Base High 2500.0 & VWAP 2490.0)
                2498.0, 2501.0, 2503.0, 2505.0,
                # Candle 2 (Stage 1 Progression: Hits 2536.0 >= +1.5R 2535.06 -> BE Lock)
                2512.0, 2520.0, 2528.0, 2536.0,
                # Candle 3 (Stage 2 Progression: Hits 2558.0 >= +2.5R 2555.10 -> +1R Lock & Trail)
                2542.0, 2548.0, 2554.0, 2558.0,
                # Candle 4 (Hard Target: Hits 2588.0 >= +4.0R 2585.16 -> Immediate Exit)
                2565.0, 2574.0, 2582.0, 2588.0,
            ],
            "INFY": [
                1868.0, 1870.0, 1872.0, 1874.0,
                1870.0, 1872.0, 1874.0, 1876.0,
            ],
        },
        "BEARISH": {
            "TCS": [
                # Candle 1 (Breakdown: Close 3495.0 < Base Low 3500.0 & VWAP 3510.0)
                3502.0, 3498.0, 3496.0, 3495.0,
                # Candle 2 (Stage 1 Progression: Hits 3455.0 <= -1.5R 3457.5 -> BE Lock)
                3485.0, 3475.0, 3465.0, 3455.0,
                # Candle 3 (Stage 2 Progression: Hits 3430.0 <= -2.5R 3432.5 -> +1R Lock & Trail)
                3445.0, 3440.0, 3435.0, 3430.0,
                # Candle 4 (Hard Target: Hits 3390.0 <= -4.0R 3395.0 -> Immediate Exit)
                3415.0, 3406.0, 3398.0, 3390.0,
            ],
            "RELIANCE": [
                # Candle 1 (Breakdown: Close 2495.0 < Base Low 2500.0 & VWAP 2510.0)
                2502.0, 2498.0, 2496.0, 2495.0,
                # Candle 2 (Stage 1 Progression: Hits 2462.0 <= -1.5R 2465.06 -> BE Lock)
                2485.0, 2478.0, 2470.0, 2462.0,
                # Candle 3 (Stage 2 Progression: Hits 2440.0 <= -2.5R 2445.10 -> +1R Lock & Trail)
                2455.0, 2450.0, 2445.0, 2440.0,
                # Candle 4 (Hard Target: Hits 2410.0 <= -4.0R 2415.16 -> Immediate Exit)
                2430.0, 2422.0, 2415.0, 2410.0,
            ],
            "INFY": [
                1868.0, 1866.0, 1865.0, 1864.0,
                1866.0, 1864.0, 1862.0, 1860.0,
            ],
        },
    }

    if self.mode == "OPENALGO":
      from openalgo import api

      self.client = api(
          api_key=config.OPENALGO_API_KEY,
          host=config.OPENALGO_HOST,
          timeout=self._rest_timeout_sec,
      )
      try:
        connected = self.client.connect()
        sdk_conn = getattr(self.client, "connected", True)
        sdk_auth = getattr(self.client, "authenticated", True)
        ok_init = (
            connected is not False
            and (not isinstance(sdk_conn, bool) or sdk_conn)
            and (not isinstance(sdk_auth, bool) or sdk_auth)
        )
        self.ws_connected = bool(ok_init)
        if self.ws_connected:
          self._ws_conn_generation = 1
          print(
              f"[BROKER] OpenAlgo WebSocket connected (Zero-429 real-time stream, "
              f"REST timeout={self._rest_timeout_sec:.1f}s)."
          )
        else:
          self._last_ws_connect_err = f"connect={connected},connected={sdk_conn},authenticated={sdk_auth}"
          print(f"[BROKER WARNING:] WebSocket not authenticated/connected ({self._last_ws_connect_err}); fallback to REST/retry.")
      except Exception as e:
        self.ws_connected = False
        self._last_ws_connect_err = str(e)
        print(f"[BROKER WARNING:] WebSocket connect fallback to REST: {e}")

  def is_ws_healthy(self) -> bool:
    """Synchronizes cached ws_connected with SDK's live connected and authenticated flags."""
    if self.mode == "SIMULATION":
      return bool(self.ws_connected)
    if not self.ws_connected or not self.client:
      return False
    sdk_conn = getattr(self.client, "connected", None)
    sdk_auth = getattr(self.client, "authenticated", None)
    desync_conn = isinstance(sdk_conn, bool) and not sdk_conn
    desync_auth = isinstance(sdk_auth, bool) and not sdk_auth
    if desync_conn or desync_auth:
      self.ws_connected = False
      err = f"sdk_desync(connected={sdk_conn},authenticated={sdk_auth})"
      if getattr(self, "_last_ws_connect_err", None) != err:
        self._last_ws_connect_err = err
        print(f"[WS DESYNC] SDK reports connected={sdk_conn}, authenticated={sdk_auth} — marking WS disconnected for recovery.")
      return False
    return True

  def _replay_subscriptions(self) -> bool:
    """Replays unique (symbol, exchange) WS subscriptions once per socket generation."""
    if not self.is_ws_healthy():
      return False
    conn_gen = int(getattr(self, "_ws_conn_generation", 0) or 0)
    if getattr(self, "_ws_replayed_generation", -1) == conn_gen and conn_gen > 0:
      return True
    with self._sub_lock:
      pending = sorted(self.subscribed)
    if not pending:
      self._ws_replayed_generation = conn_gen
      return True
    try:
      payload = [{"symbol": sym, "exchange": ex} for sym, ex in pending]
      self.client.subscribe_quote(payload)
      self._ws_replayed_generation = conn_gen
      print(f"[WS RECONNECT] Re-subscribed {len(pending)} instruments after reconnect.")
      return True
    except Exception as e:
      self._last_ws_connect_err = str(e)
      print(f"[WS RECONNECT WARNING] Batch resubscribe failed: {e}")
      return False

  def _attempt_single_ws_connect(self) -> bool:
    """Performs a single clean disconnect -> connect -> SDK health verify -> replay sequence."""
    try:
      if hasattr(self.client, "disconnect"):
        try:
          self.client.disconnect()
        except Exception:
          pass
      connected = self.client.connect()
      sdk_conn = getattr(self.client, "connected", True)
      sdk_auth = getattr(self.client, "authenticated", True)
      ok = (
          connected is not False
          and (not isinstance(sdk_conn, bool) or sdk_conn)
          and (not isinstance(sdk_auth, bool) or sdk_auth)
      )
      if ok:
        self.ws_connected = True
        self._ws_conn_generation = int(getattr(self, "_ws_conn_generation", 0) or 0) + 1
        self._ws_reconnect_attempts = 0
        self._ws_next_reconnect_mono = 0.0
        self._last_ws_connect_err = None
        self._replay_subscriptions()
        return True
      self._last_ws_connect_err = f"connect={connected},connected={sdk_conn},authenticated={sdk_auth}"
    except Exception as e:
      self._last_ws_connect_err = str(e)
    self.ws_connected = False
    return False

  def reconnect_ws(
      self,
      max_attempts: int = 3,
      backoff_delays=(2.0, 5.0, 15.0),
      sleep_fn=time.sleep,
  ) -> bool:
    """Bounded blocking WebSocket reconnect with single-flight lock, exponential backoff, and replay."""
    if self.mode == "SIMULATION":
      self.ws_connected = True
      return True
    if not self.client or not hasattr(self.client, "connect"):
      self.ws_connected = False
      return False

    lock = getattr(self, "_reconnect_lock", None)
    if lock is not None:
      lock.acquire()
    try:
      attempts = max(1, int(max_attempts))
      for idx in range(attempts):
        if self._attempt_single_ws_connect():
          return True
        if idx + 1 < attempts and backoff_delays:
          delay = float(backoff_delays[min(idx, len(backoff_delays) - 1)])
          if delay > 0:
            sleep_fn(delay)
      return False
    finally:
      if lock is not None:
        lock.release()

  def maybe_reconnect_ws(
      self,
      backoff_schedule=(2.0, 5.0, 15.0, 30.0),
      now_mono=None,
  ) -> bool:
    """Non-blocking cooldown-paced single WebSocket reconnect attempt (duplicate-safe)."""
    if self.mode == "SIMULATION":
      self.ws_connected = True
      return True
    if not self.client or not hasattr(self.client, "connect"):
      self.ws_connected = False
      return False
    if self.is_ws_healthy():
      return True

    lock = getattr(self, "_reconnect_lock", None)
    if lock is not None and not lock.acquire(blocking=False):
      return bool(self.is_ws_healthy())
    try:
      now_m = time.monotonic() if now_mono is None else float(now_mono)
      next_due = float(getattr(self, "_ws_next_reconnect_mono", 0.0) or 0.0)
      if now_m < next_due:
        return False

      attempt_idx = int(getattr(self, "_ws_reconnect_attempts", 0) or 0)
      delay = float(backoff_schedule[min(attempt_idx, len(backoff_schedule) - 1)]) if backoff_schedule else 5.0
      self._ws_next_reconnect_mono = now_m + delay
      self._ws_reconnect_attempts = attempt_idx + 1
      return self._attempt_single_ws_connect()
    finally:
      if lock is not None:
        lock.release()

  def ensure_subscribed(self, symbol, exchange):
    if not self.is_ws_healthy():
      return
    with self._sub_lock:
      if (symbol, exchange) in self.subscribed:
        return
      try:
        self.client.subscribe_quote([{"symbol": symbol, "exchange": exchange}])
        self.subscribed.add((symbol, exchange))
        time.sleep(0.8)  # Allow initial WebSocket snapshot to populate
      except Exception:
        self.ws_connected = False

  def subscribe_batch(self, symbols, exchange=None):
    """Upfront batch WebSocket subscription supporting mixed-exchange (symbol, exchange) tuples."""
    if not symbols:
      return
    pairs = []
    for item in symbols:
      if isinstance(item, (tuple, list)) and len(item) >= 2:
        sym_s = str(item[0]).strip()
        ex_s = str(item[1]).strip()
      elif isinstance(item, dict):
        sym_s = str(item.get("symbol", "")).strip()
        ex_s = str(item.get("exchange") or exchange or "").strip()
      else:
        sym_s = str(item).strip()
        ex_s = str(exchange or "").strip()
      if sym_s and ex_s:
        pairs.append((sym_s, ex_s))
    if not pairs:
      return

    if self.mode == "SIMULATION":
      with self._sub_lock:
        for pair in pairs:
          self.subscribed.add(pair)
      return
    if not self.is_ws_healthy():
      return
    with self._sub_lock:
      pending = [pair for pair in pairs if pair not in self.subscribed]
      if not pending:
        return
      try:
        payload = [{"symbol": sym, "exchange": ex} for sym, ex in pending]
        self.client.subscribe_quote(payload)
        for pair in pending:
          self.subscribed.add(pair)
        time.sleep(0.8)  # Allow initial WebSocket snapshots to populate for all subscriptions
        print(f"[WS BATCH] Subscribed upfront to {len(pending)} instruments.")
      except Exception as e:
        print(f"[WS BATCH WARNING] Batch subscription failed: {e}")

  @staticmethod
  def _extract_top_book_price(levels):
    if not isinstance(levels, list) or not levels:
      return 0.0
    top = levels[0]
    if isinstance(top, dict):
      return float(top.get("price") or top.get("p") or 0)
    try:
      return float(top or 0)
    except (TypeError, ValueError):
      return 0.0

  @classmethod
  def _parse_depth_payload(cls, data):
    """Strict depth parser: prevents false ₹0.00 spread when broker sends bid=0/ask=0."""
    ltp = float(data.get("ltp", 0) or 0)
    raw_bid = float(data.get("bid") or data.get("bidPrice1") or 0)
    raw_ask = float(data.get("ask") or data.get("askPrice1") or 0)
    if raw_bid <= 0:
      raw_bid = cls._extract_top_book_price(data.get("bids"))
    if raw_ask <= 0:
      raw_ask = cls._extract_top_book_price(data.get("asks"))
    depth_blk = data.get("depth")
    if isinstance(depth_blk, dict):
      if raw_bid <= 0:
        raw_bid = cls._extract_top_book_price(depth_blk.get("buy") or depth_blk.get("bids"))
      if raw_ask <= 0:
        raw_ask = cls._extract_top_book_price(depth_blk.get("sell") or depth_blk.get("asks"))
    valid_depth = raw_bid > 0 and raw_ask > 0 and raw_ask >= raw_bid
    if valid_depth:
      bid = raw_bid
      ask = raw_ask
      spread = round(ask - bid, 2)
    else:
      bid = round(ltp - 0.50, 2)
      ask = round(ltp + 0.50, 2)
      spread = 999.0  # Reject illiquid/missing-depth entries safely

    prev_close = float(data.get("prev_close") or data.get("prevclose") or data.get("close") or 0)
    open_px = float(data.get("open", 0) or 0)
    volume = float(data.get("volume", 0) or 0)
    high = float(data.get("high", 0) or 0)
    low = float(data.get("low", 0) or 0)

    out = {
        "ltp": ltp,
        "bid": bid,
        "ask": ask,
        "spread": spread,
        "valid_depth": valid_depth,
        "prev_close": prev_close,
        "open": open_px,
        "volume": volume,
        "high": high,
        "low": low,
    }
    for ts_k in ("exchange_ts", "timestamp", "ltt"):
      if data.get(ts_k) not in (None, ""):
        out[ts_k] = data[ts_k]
    return out

  def _get_sim_history(self, symbol, exchange="NSE", interval="3m"):
    """Generates synthetic 3m morning session candles (09:15-11:30) for simulation."""
    candles = []
    base_center = 3510.0 if symbol == "TCS" else (2490.0 if symbol == "RELIANCE" else 1870.0)
    box_half = 10.0

    today_str = datetime.date.today().strftime("%Y-%m-%d")
    current_time = datetime.datetime.strptime(f"{today_str} 09:15:00", "%Y-%m-%d %H:%M:%S")

    for i in range(45):
      ts_str = current_time.strftime("%Y-%m-%d %H:%M:%S")
      offset = ((i % 5) - 2) * (box_half / 3.0)
      c_open = round(base_center + offset, 2)
      c_close = round(base_center + offset + 1.0, 2)
      c_high = round(max(c_open, c_close) + 2.0, 2)
      c_low = round(min(c_open, c_close) - 2.0, 2)
      if i >= 25:
        if i == 25:
          c_high = base_center + box_half
          c_low = base_center
        elif i == 26:
          c_high = base_center
          c_low = base_center - box_half
        else:
          c_high = min(c_high, base_center + box_half - 1.0)
          c_low = max(c_low, base_center - box_half + 1.0)

      vol = 30000.0 + (i % 7) * 2000.0
      candles.append({
          "timestamp": ts_str,
          "open": c_open,
          "high": c_high,
          "low": c_low,
          "close": c_close,
          "volume": vol,
      })
      current_time += datetime.timedelta(minutes=3)
    return candles

  def _get_sim_option_history(self, symbol, interval="3m"):
    """Generates prior-day + current-day 3m option candles aligned with sim_prices for instant hydration."""
    candles = []
    today = datetime.date.today()
    prev_day = today - datetime.timedelta(days=1)
    if prev_day.weekday() >= 5:  # Skip weekend to Friday
      prev_day -= datetime.timedelta(days=prev_day.weekday() - 4)

    # 25 prior-day afternoon candles (14:00 - 15:12) trending gently 170 -> 180
    prev_t = datetime.datetime.combine(prev_day, datetime.time(14, 0))
    for i in range(25):
      base = 170.0 + (i * 0.4)
      o = round(base, 2)
      c = round(base + 0.5, 2)
      h = round(max(o, c) + 1.2, 2)
      l = round(min(o, c) - 1.2, 2)
      candles.append({
          "timestamp": prev_t.strftime("%Y-%m-%d %H:%M:%S"),
          "open": o,
          "high": h,
          "low": l,
          "close": c,
          "volume": 34000.0 + (i % 5) * 1500.0,
      })
      prev_t += datetime.timedelta(minutes=3)

    # 5 current-day opening candles (09:15 - 09:27) holding 180 -> 184 above VWAP
    curr_t = datetime.datetime.combine(today, datetime.time(9, 15))
    for i in range(5):
      base = 180.0 + (i * 0.8)
      o = round(base, 2)
      c = round(base + 0.6, 2)
      h = round(max(o, c) + 1.0, 2)
      l = round(min(o, c) - 1.0, 2)
      candles.append({
          "timestamp": curr_t.strftime("%Y-%m-%d %H:%M:%S"),
          "open": o,
          "high": h,
          "low": l,
          "close": c,
          "volume": 36000.0 + (i * 1000.0),
      })
      curr_t += datetime.timedelta(minutes=3)

    return candles

  def _get_sim_multiquotes(self, symbols, exchange="NSE"):
    """Generates deterministic mock quotes for the 30 Sensex constituent symbols in SIMULATION."""
    results = {}
    base_data = {
        "RELIANCE": (2520.0, 2485.0 if self.sim_regime == "BULLISH" else (2555.0 if self.sim_regime == "BEARISH" else 2518.0), 3800000),
        "TCS": (3545.0, 3500.0 if self.sim_regime == "BULLISH" else (3590.0 if self.sim_regime == "BEARISH" else 3542.0), 2200000),
        "INFY": (1882.0, 1860.0 if self.sim_regime == "BULLISH" else (1904.0 if self.sim_regime == "BEARISH" else 1880.0), 4500000),
        "HDFCBANK": (1720.0, 1715.0, 3100000),
        "ICICIBANK": (1280.0, 1276.0, 2900000),
        "BHARTIARTL": (1610.0, 1608.0, 1500000),
        "LT": (3650.0, 3645.0, 850000),
        "SBIN": (830.0, 828.0, 4800000),
        "AXISBANK": (1180.0, 1178.0, 1900000),
        "KOTAKBANK": (1790.0, 1788.0, 1200000),
        "BAJFINANCE": (6850.0, 6830.0, 600000),
        "M&M": (2920.0, 2915.0, 1100000),
        "ITC": (475.0, 474.0, 3800000),
        "ETERNAL": (280.0, 279.0, 500000),
        "SUNPHARMA": (1780.0, 1775.0, 900000),
        "TITAN": (3320.0, 3315.0, 750000),
        "HINDUNILVR": (2410.0, 2408.0, 800000),
        "TATASTEEL": (155.0, 154.5, 6200000),
        "MARUTI": (11400.0, 11380.0, 300000),
        "NTPC": (375.0, 374.0, 4100000),
        "ADANIPORTS": (1260.0, 1258.0, 1400000),
        "BEL": (295.0, 294.0, 3500000),
        "HCLTECH": (1840.0, 1836.0, 1100000),
        "ULTRACEMCO": (11200.0, 11180.0, 150000),
        "POWERGRID": (320.0, 319.0, 3200000),
        "INDIGO": (4150.0, 4140.0, 700000),
        "ASIANPAINT": (2520.0, 2516.0, 650000),
        "BAJAJFINSV": (1640.0, 1636.0, 850000),
        "TECHM": (1690.0, 1686.0, 920000),
        "TRENT": (6700.0, 6680.0, 800000),
    }

    for sym in symbols:
      if sym in base_data:
        ltp, prev_close, vol = base_data[sym]
      else:
        ltp, prev_close, vol = 1000.0, 1000.0, 500000

      spread = round(ltp * 0.0003, 2)
      if spread < 0.05:
        spread = 0.05
      bid = round(ltp - spread / 2.0, 2)
      ask = round(ltp + spread / 2.0, 2)
      results[sym] = {
          "symbol": sym,
          "ltp": ltp,
          "prev_close": prev_close,
          "open": prev_close,
          "high": round(max(ltp, prev_close) + 2.0, 2),
          "low": round(min(ltp, prev_close) - 2.0, 2),
          "volume": float(vol),
          "bid": bid,
          "ask": ask,
          "spread": spread,
          "valid_depth": True,
      }
    return results

  def _cache_and_return_quote(self, symbol, exchange, data):
    """Parses quote payload with ltp > 0, caches it with monotonic timestamp, and returns it."""
    if not isinstance(data, dict) or float(data.get("ltp", 0) or 0) <= 0:
      return None
    parsed = self._parse_depth_payload(data)
    if parsed:
      with self._quote_lock:
        self._quote_cache[(symbol, exchange)] = (time.monotonic(), parsed)
      return dict(parsed)
    return None

  def _get_cached_quote(self, symbol, exchange, max_age_sec=10.0):
    """Returns a copy of the last valid cached quote if strictly younger than max_age_sec."""
    with self._quote_lock:
      cached = self._quote_cache.get((symbol, exchange))
      if cached and (time.monotonic() - cached[0]) < max_age_sec:
        return dict(cached[1])
    return None

  def _unwrap_ws_quote_payload(self, ws_q, symbol, exchange):
    """Extracts quote dict from OpenAlgo nested {'quote': {EXCH: {SYM: ...}}} or flat payloads."""
    if not isinstance(ws_q, dict):
      return None
    quote_root = ws_q.get("quote")
    if isinstance(quote_root, dict):
      ex_map = quote_root.get(exchange)
      if isinstance(ex_map, dict) and isinstance(ex_map.get(symbol), dict):
        return ex_map[symbol]
      for ex_dict in quote_root.values():
        if isinstance(ex_dict, dict) and isinstance(ex_dict.get(symbol), dict):
          return ex_dict[symbol]
    data = ws_q.get("data", ws_q)
    if isinstance(data, dict) and "ltp" in data:
      return data
    return None

  def _try_ws_quote(self, symbol, exchange, max_age_sec=15.0):
    """Reads latest WebSocket quote snapshot if WS is healthy and within max_age_sec (default 15.0s)."""
    if not self.is_ws_healthy():
      return None
    try:
      ws_q = self.client.get_quotes(symbol=symbol, exchange=exchange)
      data = self._unwrap_ws_quote_payload(ws_q, symbol, exchange)
      if not isinstance(data, dict) or float(data.get("ltp", 0) or 0) <= 0:
        return None
      parsed = self._parse_depth_payload(data)
      if not parsed:
        return None

      sig = (data.get("timestamp"), data.get("ltt"), data.get("ltp"), data.get("volume"))
      now_m = time.monotonic()
      key = (symbol, exchange)
      with self._quote_lock:
        if not hasattr(self, "_ws_quotes"):
          self._ws_quotes = {}
        if not hasattr(self, "_ws_last_valid_ts"):
          self._ws_last_valid_ts = {}
        prev = self._ws_quotes.get(key)
        if prev and prev[1] == sig:
          tick_ts = prev[0]
        else:
          tick_ts = now_m
        self._ws_quotes[key] = (tick_ts, sig, dict(parsed))
        self._ws_last_valid_ts[key] = tick_ts
        self._quote_cache[key] = (tick_ts, dict(parsed))

      if (now_m - tick_ts) <= max_age_sec:
        return dict(parsed)
      return None
    except Exception:
      return None

  def get_ws_last_tick_ts(self, symbol, exchange):
    """Returns monotonic timestamp of the last valid WS tick for (symbol, exchange), or None."""
    with self._quote_lock:
      ts = getattr(self, "_ws_last_valid_ts", {}).get((symbol, exchange))
      if ts is not None:
        return ts
      entry = getattr(self, "_ws_quotes", {}).get((symbol, exchange))
      return entry[0] if entry else None

  def get_ws_tick_age(self, symbol, exchange, now_mono=None):
    """Returns age in seconds since the last valid WS tick for (symbol, exchange), or None."""
    ts = self.get_ws_last_tick_ts(symbol, exchange)
    if ts is None:
      return None
    now_m = time.monotonic() if now_mono is None else float(now_mono)
    return max(0.0, now_m - ts)

  def resubscribe_quote(self, symbol, exchange, cooldown_sec=30.0, now_mono=None):
    """Controlled per-symbol WS resubscription + SDK-synced socket reconnect when disconnected."""
    if not self.client:
      return False
    now_m = time.monotonic() if now_mono is None else float(now_mono)
    was_healthy = self.is_ws_healthy()
    if not was_healthy:
      if not self.maybe_reconnect_ws(now_mono=now_m):
        return False
    with self._sub_lock:
      if not hasattr(self, "_last_resub_ts"):
        self._last_resub_ts = {}
      if not was_healthy and (symbol, exchange) in self.subscribed:
        # _replay_subscriptions already re-subscribed this symbol on the new socket
        self._last_resub_ts[(symbol, exchange)] = now_m
        return True
      last_ts = self._last_resub_ts.get((symbol, exchange), 0.0)
      if (now_m - last_ts) < float(cooldown_sec):
        return False
      self._last_resub_ts[(symbol, exchange)] = now_m
      try:
        if hasattr(self.client, "unsubscribe_quote"):
          self.client.unsubscribe_quote([{"symbol": symbol, "exchange": exchange}])
      except Exception:
        pass
      self.subscribed.discard((symbol, exchange))
      try:
        self.client.subscribe_quote([{"symbol": symbol, "exchange": exchange}])
        self.subscribed.add((symbol, exchange))
        return True
      except Exception:
        self.ws_connected = False
        self.maybe_reconnect_ws(now_mono=now_m)
        return False

  def _get_cached_ws_quote(self, symbol, exchange=None, max_age_sec=30.0):
    """Returns latest cached WebSocket quote for (symbol, exchange) if <= max_age_sec old."""
    with self._quote_lock:
      ws_map = getattr(self, "_ws_quotes", {})
      entry = ws_map.get((symbol, exchange)) if exchange is not None else None
      if entry is None and exchange is None:
        for k, v in ws_map.items():
          if isinstance(k, tuple) and k[0] == symbol:
            entry = v
            break
      if entry:
        age = time.monotonic() - entry[0]
        if age <= max_age_sec:
          out = dict(entry[2])
          if age > 15.0:
            out["stale_cache"] = True
          return out
    return None

  @staticmethod
  def _is_429_error(msg_or_exc) -> bool:
    s = str(msg_or_exc or "").lower()
    return "429" in s or "too many requests" in s or "rate limit" in s

  def is_rate_limited(self) -> bool:
    with self._quote_lock:
      local_active = time.time() < getattr(self, "_rate_limit_until", 0.0)
    if local_active:
      return True
    lock_path = getattr(self, "_rate_limit_lock_path", None)
    if lock_path and getattr(self, "mode", "").upper() != "SIMULATION":
      return is_cross_process_rate_limited(lock_path=lock_path)
    return False

  def _trigger_429_cooldown(self, cooldown_sec: float = 60.0) -> None:
    with self._quote_lock:
      now_t = time.time()
      already_active = now_t < getattr(self, "_rate_limit_until", 0.0)
      self._rate_limit_until = max(getattr(self, "_rate_limit_until", 0.0), now_t + cooldown_sec)
    lock_path = getattr(self, "_rate_limit_lock_path", None)
    if lock_path and getattr(self, "mode", "").upper() != "SIMULATION":
      trigger_cross_process_rate_limit(
          cooldown_sec=cooldown_sec,
          reason="broker_429_cooldown",
          source="BrokerAdapter",
          lock_path=lock_path,
      )
    if not already_active:
      print(f"[429 COOLDOWN] HTTP 429 detected — pausing all REST calls for {int(cooldown_sec)}s (passive WebSocket only).")

  def _try_rest_multiquote(self, symbol, exchange):
    """Queries single-symbol multiquotes REST endpoint and returns (parsed_quote, err_msg)."""
    if not self.client:
      return None, "OpenAlgo client not initialized"
    if self.is_rate_limited():
      return None, "429 cooldown active"
    try:
      mq = self.client.multiquotes(symbols=[{"symbol": symbol, "exchange": exchange}])
      if isinstance(mq, dict) and mq.get("status") == "success":
        for item in (mq.get("results") or []):
          if isinstance(item, dict) and item.get("symbol") == symbol and isinstance(item.get("data"), dict):
            parsed = self._cache_and_return_quote(symbol, exchange, item["data"])
            if parsed:
              return parsed, None
        return None, None
      err = mq.get("message") if isinstance(mq, dict) else str(mq)
      if self._is_429_error(err):
        self._trigger_429_cooldown(60.0)
      return None, err or "multiquotes returned non-success status"
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      return None, str(e)

  def get_quote(self, symbol, exchange, advance_sim=True, allow_rest=True, for_order_entry=False):
    if self.mode == "SIMULATION":
      # 1. Index spot quotes (SENSEX / NIFTY)
      if symbol in ("SENSEX", "BSE:SENSEX") or (exchange in ("BSE", "BSE_INDEX") and not any(k in symbol for k in ("PE", "CE"))):
        if self.sim_regime == "BULLISH":
          ltp = 83500.0
          prev_close = 83100.0
        elif self.sim_regime == "BEARISH":
          ltp = 82600.0
          prev_close = 83100.0
        else:  # SIDEWAYS
          ltp = 83150.0
          prev_close = 83100.0
        return {
            "symbol": symbol,
            "ltp": ltp,
            "prev_close": prev_close,
            "open": 83120.0,
            "high": max(ltp, prev_close) + 50.0,
            "low": min(ltp, prev_close) - 50.0,
            "volume": 0.0,
            "bid": round(ltp - 1.0, 2),
            "ask": round(ltp + 1.0, 2),
            "spread": 2.0,
            "valid_depth": True,
        }

      if symbol in ("NIFTY", "NSE:NIFTY") or (exchange in ("NSE", "NSE_INDEX") and symbol == "NIFTY"):
        if self.sim_regime == "BULLISH":
          ltp, prev_close = 26250.0, 26100.0
        elif self.sim_regime == "BEARISH":
          ltp, prev_close = 25950.0, 26100.0
        else:
          ltp, prev_close = 26115.0, 26100.0
        return {
            "symbol": symbol,
            "ltp": ltp,
            "prev_close": prev_close,
            "open": 26105.0,
            "high": max(ltp, prev_close) + 20.0,
            "low": min(ltp, prev_close) - 20.0,
            "volume": 0.0,
            "bid": round(ltp - 0.5, 2),
            "ask": round(ltp + 0.5, 2),
            "spread": 1.0,
            "valid_depth": True,
        }

      # 2. Equity simulated stock series
      regime_stocks = self.sim_equity_prices.get(self.sim_regime, self.sim_equity_prices["BULLISH"])
      if symbol in regime_stocks:
        series = regime_stocks[symbol]
        idx = self.sim_equity_steps.get(symbol, 0)
        price = series[min(idx, len(series) - 1)]
        if advance_sim:
          self.sim_equity_steps[symbol] = idx + 1
        return {
            "symbol": symbol,
            "ltp": price,
            "bid": round(price - 0.10, 2),
            "ask": round(price + 0.10, 2),
            "spread": 0.20,
            "valid_depth": True,
            "volume": 100000.0 + (idx * 20000.0),
            "prev_close": series[0] * (0.985 if self.sim_regime == "BULLISH" else 1.015),
            "open": series[0],
            "high": round(price + 0.50, 2),
            "low": round(price - 0.50, 2),
        }

      # 3. Default Options simulation series (with realistic cumulative volume surge on Candle 5)
      idx = min(self.sim_step, len(self.sim_prices) - 1)
      price = self.sim_prices[idx]
      if advance_sim:
        vol_inc = 18000.0 if 16 <= idx <= 19 else 8000.0
        self.sim_opt_vol += vol_inc
        self.sim_step += 1
      return {
          "symbol": symbol,
          "ltp": price,
          "bid": round(price - 0.15, 2),
          "ask": round(price + 0.15, 2),
          "spread": 0.30,
          "valid_depth": True,
          "volume": self.sim_opt_vol,
          "prev_close": price - 1.0,
          "open": price,
      }

    # 1. Primary: Zero-REST OpenAlgo WebSocket cache (15.0s fresh window)
    if self.is_ws_healthy():
      self.ensure_subscribed(symbol, exchange)
      parsed_ws = self._try_ws_quote(symbol, exchange, max_age_sec=15.0)
      if parsed_ws:
        return parsed_ws

      # If WS ticks exist for this (symbol, exchange), serve <=30s stale cache only for non-order monitoring;
      # once >30s stale (or for_order_entry=True), fall through to REST ONLY when allow_rest=True and not rate-limited.
      if (symbol, exchange) in getattr(self, "_ws_quotes", {}):
        cached_ws = None if for_order_entry else self._get_cached_ws_quote(symbol, exchange, max_age_sec=30.0)
        if cached_ws:
          return cached_ws
        if not allow_rest or self.is_rate_limited():
          return None

      if not allow_rest:
        if not for_order_entry:
          cached_q = self._get_cached_quote(symbol, exchange, max_age_sec=10.0)
          if cached_q:
            return cached_q
        return None

    # 2. If global 429 cooldown is active, skip ALL REST polling / retries and use passive WS / <10s cache only
    if self.is_rate_limited():
      if not for_order_entry:
        cached_q = self._get_cached_quote(symbol, exchange, max_age_sec=10.0)
        if cached_q:
          cached_q["stale_cache"] = True
          return cached_q
      return None

    # 3. Short-TTL Cache & Throttled Single-Batch Multiquote Fallback
    with self._quote_lock:
      now_t = time.monotonic()
      cached = self._quote_cache.get((symbol, exchange))
      last_rest_t = self._last_rest_quote_ts
      wait_s = 0.0
      if now_t - last_rest_t < 0.6:
        if not for_order_entry and cached and (now_t - cached[0]) <= 2.5:
          return dict(cached[1])
        wait_s = max(0.05, 0.6 - (now_t - last_rest_t))

    if wait_s > 0.0:
      time.sleep(wait_s)

    if self.is_rate_limited():
      if not for_order_entry:
        cached_q = self._get_cached_quote(symbol, exchange, max_age_sec=10.0)
        if cached_q:
          cached_q["stale_cache"] = True
          return cached_q
      return None

    with self._quote_lock:
      now_t = time.monotonic()
      cached = self._quote_cache.get((symbol, exchange))
      if not for_order_entry and (now_t - self._last_rest_quote_ts) < 0.6 and cached and (now_t - cached[0]) <= 2.5:
        return dict(cached[1])
      self._last_rest_quote_ts = now_t

    parsed_rest, err_msg = self._try_rest_multiquote(symbol, exchange)
    if parsed_rest:
      return parsed_rest

    # 4. Single REST probe failed or returned ltp <= 0:
    #    OpenAlgo already ran internal 1s->2s->4s Fyers retries, so trigger immediate 60s cooldown
    #    and rely on passive WebSocket cache until cooldown clears (no outer REST retry loop).
    if err_msg:
      print(f"[QUOTE WARNING] {symbol}: {err_msg} — triggering 60s REST cooldown (passive WS only).")
    else:
      print(f"[QUOTE WARNING] {symbol}: empty/zero LTP — triggering 60s REST cooldown (passive WS only).")
    self._trigger_429_cooldown(60.0)

    # 5. Last valid cached quote fallback (< 10s old) for monitoring only, never for order entry
    if not for_order_entry:
      cached_q = self._get_cached_quote(symbol, exchange, max_age_sec=10.0)
      if cached_q:
        cached_q["stale_cache"] = True
        print(f"[QUOTE STALE FALLBACK] {symbol}: serving cached quote (<10s) for monitoring.")
        return cached_q

    return None

  def get_multiquotes(self, symbols, exchange="NSE"):
    """Fetches quotes for multiple symbols with safe chunking, fallback, and SIMULATION support."""
    norm_symbols = []
    sym_names = []
    for item in symbols:
      if isinstance(item, dict):
        s = item["symbol"]
        e = item.get("exchange", exchange)
        norm_symbols.append({"symbol": s, "exchange": e})
        sym_names.append(s)
      else:
        norm_symbols.append({"symbol": str(item), "exchange": exchange})
        sym_names.append(str(item))

    results = {}

    if self.mode == "SIMULATION":
      return self._get_sim_multiquotes(sym_names, exchange)

    # OPENALGO mode: batch up to 50 symbols per request (Fyers /data/quotes limit)
    chunk_size = 50
    chunks = [norm_symbols[i:i + chunk_size] for i in range(0, len(norm_symbols), chunk_size)]

    for chunk in chunks:
      chunk_success = False
      rate_limited = self.is_rate_limited()
      if not rate_limited and self.client and hasattr(self.client, "multiquotes"):
        try:
          resp = self.client.multiquotes(symbols=chunk)
          if isinstance(resp, dict) and resp.get("status") == "success":
            items = resp.get("results")
            if isinstance(items, list):
              for item in items:
                if not isinstance(item, dict):
                  continue
                sym = item.get("symbol")
                ex = item.get("exchange", exchange)
                data = item.get("data")
                if sym and isinstance(data, dict) and float(data.get("ltp", 0) or 0) > 0:
                  parsed = self._parse_depth_payload(data)
                  parsed["symbol"] = sym
                  results[sym] = parsed
                  with self._quote_lock:
                    self._quote_cache[(sym, ex)] = (time.monotonic(), parsed)
            elif isinstance(resp.get("data"), list):
              for item in resp.get("data", []):
                if not isinstance(item, dict):
                  continue
                sym = item.get("symbol")
                ex = item.get("exchange", exchange)
                if sym and float(item.get("ltp", 0) or 0) > 0:
                  parsed = self._parse_depth_payload(item)
                  parsed["symbol"] = sym
                  results[sym] = parsed
                  with self._quote_lock:
                    self._quote_cache[(sym, ex)] = (time.monotonic(), parsed)
            chunk_success = any(item["symbol"] in results for item in chunk)
          elif isinstance(resp, dict) and self._is_429_error(resp.get("message", "")):
            self._trigger_429_cooldown(60.0)
            rate_limited = True
        except Exception as e:
          print(f"[MULTIQUOTES WARNING] chunk failed: {e}")
          if self._is_429_error(e):
            self._trigger_429_cooldown(60.0)
            rate_limited = True

      if not chunk_success and not rate_limited and len(chunk) == 1:
        sym = chunk[0]["symbol"]
        ex = chunk[0].get("exchange", exchange)
        q = self.get_quote(sym, ex)
        if q:
          q["symbol"] = sym
          results[sym] = q
      elif not chunk_success:
        with self._quote_lock:
          now_t = time.monotonic()
          for item in chunk:
            sym = item["symbol"]
            ex = item.get("exchange", exchange)
            cached = self._quote_cache.get((sym, ex))
            if cached and (now_t - cached[0]) < 10.0:
              q = dict(cached[1])
              q["symbol"] = sym
              q["stale_cache"] = True
              results[sym] = q

    return results

  def fetch_intraday_history(self, symbol, exchange="NSE", interval="3m", start_date=None, end_date=None):
    """Fetches intraday historical candles (3m) with volume, open, high, low, close, timestamp."""
    if self.mode == "SIMULATION" or not self.client:
      return self._get_sim_history(symbol, exchange, interval)

    if self.is_rate_limited():
      return []

    try:
      today_str = datetime.date.today().strftime("%Y-%m-%d")
      s_date = start_date or today_str
      e_date = end_date or today_str
      hist = self.client.history(
          symbol=symbol,
          exchange=exchange,
          interval=interval,
          start_date=s_date,
          end_date=e_date,
      )
      rows = []
      if hasattr(hist, "to_dict"):
        rows = hist.reset_index().to_dict("records")
      elif isinstance(hist, dict):
        if hist.get("status") == "error":
          if self._is_429_error(hist.get("message", "")):
            self._trigger_429_cooldown(60.0)
          return []
        rows = hist.get("data", [])
      elif isinstance(hist, list):
        rows = hist

      candles = []
      for r in rows:
        ts_str = str(r.get("timestamp", r.get("datetime", r.get("time", ""))))
        o = float(r.get("open", 0) or 0)
        h = float(r.get("high", 0) or 0)
        l = float(r.get("low", 0) or 0)
        c = float(r.get("close", 0) or 0)
        v = float(r.get("volume", 0) or 0)
        if h <= 0 or l <= 0:
          continue
        candles.append({
            "timestamp": ts_str,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
        })
      return candles
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      print(f"[HISTORY WARNING] Failed to fetch history for {symbol}: {e}")
      return []

  def fetch_multi_day_history(self, symbol, exchange="NFO", interval="3m", lookback_days=4):
    """Fetches prior-day + current-day 3m candles for instant VWAP, EMA 9/21, and Vol SMA20 hydration."""
    is_option = exchange in ("NFO", "BFO") or symbol.endswith(("CE", "PE"))
    if self.mode == "SIMULATION" or not self.client:
      return self._get_sim_option_history(symbol, interval) if is_option else self._get_sim_history(symbol, exchange, interval)

    today_dt = datetime.date.today()
    today_str = today_dt.strftime("%Y-%m-%d")
    start_str = (today_dt - datetime.timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    candles = self.fetch_intraday_history(
        symbol, exchange, interval=interval, start_date=start_str, end_date=today_str
    )
    if not candles:
      candles = self.fetch_intraday_history(
          symbol, exchange, interval=interval, start_date=today_str, end_date=today_str
      )

    if not candles:
      return []

    candles.sort(key=lambda c: str(c.get("timestamp", "")))
    return candles[-150:]

  def fetch_freeze_hour_base(self, symbol, exchange):
      """Backfills configured Freeze Box 3m candles if started late or on symbol rotation."""
      if self.mode == "SIMULATION":
        hist = self._get_sim_history(symbol, exchange, "3m")
        freeze_candles = hist[25:]
        bh = max(c["high"] for c in freeze_candles) if freeze_candles else None
        bl = min(c["low"] for c in freeze_candles) if freeze_candles else None
        return bh, bl, freeze_candles

      if not self.client:
        return None, None, []

      def _to_time(hhmm_str, default_t):
        try:
          h, m = map(int, str(hhmm_str).strip().split(":"))
          return datetime.time(h, m)
        except Exception:
          return default_t

      obs_t = _to_time(getattr(config, "OPTIONS_OBSERVE_START", "10:15"), datetime.time(10, 15))
      win_t = _to_time(getattr(config, "OPTIONS_WINDOW_START", "11:00"), datetime.time(11, 0))

      try:
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        candles = self.fetch_intraday_history(symbol, exchange, "3m", today_str, today_str)
        base_high = None
        base_low = None
        freeze_candles = []
        for c in candles:
          ts_str = c.get("timestamp", "")
          try:
            time_part = ts_str.split(" ")[1][:5] if " " in ts_str else ts_str[:5]
            c_time = _to_time(time_part, None)
          except Exception:
            c_time = None

          if c_time is not None and obs_t <= c_time < win_t:
            freeze_candles.append(c)
            base_high = c["high"] if base_high is None else max(base_high, c["high"])
            base_low = c["low"] if base_low is None else min(base_low, c["low"])
        return base_high, base_low, freeze_candles or candles[-15:]
      except Exception:
        return None, None, []
      
  def _fetch_executed_price(self, orderid):
    """Queries OpenAlgo orderbook once to retrieve exact executed average_price."""
    if not orderid or orderid == "UNKNOWN" or not self.client:
      return 0.0
    try:
      time.sleep(0.35)
      ob = self.client.orderbook()
      orders = []
      if isinstance(ob, dict):
        data = ob.get("data", {})
        if isinstance(data, dict):
          orders = data.get("orders", [])
        elif isinstance(data, list):
          orders = data
      for o in orders:
        if str(o.get("orderid", "")) == str(orderid):
          avg_px = float(o.get("average_price", o.get("price", 0)) or 0)
          if avg_px > 0:
            return avg_px
    except Exception:
      pass
    return 0.0

  def fetch_on_demand_depth(self, symbol, exchange):
    """Makes at most 1 single on-demand REST depth()/quotes() call when confluence triggers."""
    if self.mode == "SIMULATION":
      return self.get_quote(symbol, exchange, advance_sim=False)
    if self.is_rate_limited() or not self.client:
      return None

    with self._quote_lock:
      self._last_rest_quote_ts = time.monotonic()

    try:
      depth_ltp_fallback = None
      if hasattr(self.client, "depth"):
        resp = self.client.depth(symbol=symbol, exchange=exchange)
        if isinstance(resp, dict) and resp.get("status") == "success":
          d = resp.get("data", {}) if isinstance(resp.get("data"), dict) else {}
          bids = d.get("bids") or []
          asks = d.get("asks") or []
          bid_px = self._extract_top_book_price(bids) or float(d.get("bid", 0) or 0)
          ask_px = self._extract_top_book_price(asks) or float(d.get("ask", 0) or 0)
          ltp_px = float(d.get("ltp", 0) or 0)
          if ltp_px <= 0:
            cached = self._get_cached_quote(symbol, exchange, max_age_sec=30.0)
            if cached:
              ltp_px = float(cached.get("ltp", 0) or 0)
          if ltp_px > 0 and bid_px > 0 and ask_px >= bid_px:
            payload = dict(d)
            payload["ltp"] = ltp_px
            payload["bid"] = bid_px
            payload["ask"] = ask_px
            return self._cache_and_return_quote(symbol, exchange, payload)
          if ltp_px > 0:
            depth_ltp_fallback = dict(d)
            depth_ltp_fallback["ltp"] = ltp_px
        else:
          err = resp.get("message") if isinstance(resp, dict) else str(resp)
          if self._is_429_error(err):
            self._trigger_429_cooldown(60.0)
            return None

      if not self.is_rate_limited() and hasattr(self.client, "quotes"):
        resp = self.client.quotes(symbol=symbol, exchange=exchange)
        if isinstance(resp, dict) and resp.get("status") == "success":
          d = resp.get("data", {}) if isinstance(resp.get("data"), dict) else {}
          parsed_q = self._cache_and_return_quote(symbol, exchange, d)
          if parsed_q:
            return parsed_q
        err = resp.get("message") if isinstance(resp, dict) else str(resp)
        if self._is_429_error(err):
          self._trigger_429_cooldown(60.0)
          return None

      if depth_ltp_fallback:
        return self._cache_and_return_quote(symbol, exchange, depth_ltp_fallback)
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
    return None

  def is_analyze_or_paper_mode(self, strategy=None):
    return self._is_analyze_or_paper_mode(strategy=strategy)

  def _is_analyze_or_paper_mode(self, strategy=None):
    """Returns True when OpenAlgo is in Analyze Mode or config paper-mode flags are active."""
    if getattr(config, "PAPER_MODE", False):
      return True
    if strategy == "Liquidity_VWAP_1Lot_V1" and getattr(config, "LIQUIDITY_VWAP_PAPER_MODE", False):
      return True
    if strategy == "Equity_Liquidity_Sweep_V2_1" and getattr(config, "EQUITY_PAPER_MODE", True):
      return True

    now_m = time.monotonic()
    if self.client and hasattr(self.client, "analyzerstatus"):
      if self._analyze_mode_cache is None or (now_m - self._analyze_mode_checked_ts) >= 60.0:
        try:
          st = self.client.analyzerstatus()
          if isinstance(st, dict) and st.get("status") == "success":
            data = st.get("data", {}) if isinstance(st.get("data"), dict) else {}
            if "analyze_mode" in data:
              self._analyze_mode_cache = bool(data["analyze_mode"])
            elif "mode" in data:
              self._analyze_mode_cache = str(data["mode"]).strip().lower() == "analyze"
            self._analyze_mode_checked_ts = now_m
        except Exception:
          pass
      if self._analyze_mode_cache is not None:
        return self._analyze_mode_cache

    return bool(getattr(config, "LIQUIDITY_VWAP_PAPER_MODE", False))

  @staticmethod
  def _round_to_tick(price, tick_size=0.05):
    px = float(price or 0.0)
    if px <= 0.0:
      return 0.0
    return round(round(px / tick_size) * tick_size, 2)

  @staticmethod
  def _compute_marketable_limit_price(ltp, action, buffer_pct=0.002, tick_size=0.05):
    """Computes a 0.05-tick-aligned marketable LIMIT price (+0.2% BUY, -0.2% SELL)."""
    px = float(ltp or 0.0)
    if px <= 0.0:
      return 0.0
    act = str(action).strip().upper()
    base_ticks = round(px / tick_size)
    if act == "BUY":
      buffered = px * (1.0 + buffer_pct)
      ticks = max(round(buffered / tick_size), base_ticks + 1)
      return round(ticks * tick_size, 2)
    buffered = px * (1.0 - buffer_pct)
    ticks = min(round(buffered / tick_size), base_ticks - 1)
    return round(max(tick_size, ticks * tick_size), 2)

  def _next_sim_orderid(self, prefix="SIM"):
    with self._order_lock:
      self._sim_order_seq = getattr(self, "_sim_order_seq", 0) + 1
      return f"{prefix}-{int(time.time())}-{self._sim_order_seq}"

  def _record_sim_position_fill(self, symbol, exchange, action, qty, fill_price, product="MIS"):
    """Updates simulated net position ledger for a fill delta."""
    qty_i = int(qty or 0)
    if qty_i <= 0:
      return
    signed_delta = qty_i if str(action).strip().upper() == "BUY" else -qty_i
    key = (str(symbol).upper(), str(exchange).upper(), str(product).upper())
    with self._order_lock:
      pos = self._sim_positions.get(key)
      if not pos:
        self._sim_positions[key] = {
            "symbol": str(symbol).upper(),
            "exchange": str(exchange).upper(),
            "product": str(product).upper(),
            "quantity": signed_delta,
            "average_price": round(float(fill_price), 4),
        }
        return

      old_qty = int(pos["quantity"])
      old_avg = float(pos["average_price"])
      new_qty = old_qty + signed_delta
      if new_qty == 0:
        pos["quantity"] = 0
        pos["average_price"] = 0.0
      elif (old_qty >= 0 and signed_delta > 0) or (old_qty <= 0 and signed_delta < 0):
        total_abs = abs(old_qty) + abs(signed_delta)
        pos["average_price"] = round(((abs(old_qty) * old_avg) + (abs(signed_delta) * float(fill_price))) / total_abs, 4)
        pos["quantity"] = new_qty
      elif (old_qty > 0 and new_qty < 0) or (old_qty < 0 and new_qty > 0):
        pos["quantity"] = new_qty
        pos["average_price"] = round(float(fill_price), 4)
      else:
        pos["quantity"] = new_qty

  def place_market_order(self, symbol, exchange, action, qty, strategy="V3_Momentum_Engine", ltp=None):
    if self.mode == "SIMULATION":
      q = self.get_quote(symbol, exchange, advance_sim=False)
      fill = q["ask"] if action == "BUY" else q["bid"]
      oid = self._next_sim_orderid("SIM")
      with self._order_lock:
        self._sim_orders[oid] = {
            "orderid": oid,
            "symbol": symbol,
            "exchange": exchange,
            "action": str(action).strip().upper(),
            "product": "MIS",
            "pricetype": "MARKET",
            "price": float(fill),
            "average_price": float(fill),
            "quantity": int(qty),
            "filled_quantity": int(qty),
            "pending_quantity": 0,
            "order_status": "complete",
            "manual_only": False,
        }
      self._record_sim_position_fill(symbol, exchange, action, int(qty), float(fill), product="MIS")
      print(f"[SIM ORDER] {action} {qty} {symbol} @ {fill:.2f}")
      return {"status": "success", "orderid": oid, "fill_price": fill}

    try:
      use_limit = self._is_analyze_or_paper_mode(strategy=strategy)
      live_ltp = float(ltp or 0.0)
      if use_limit:
        if live_ltp <= 0.0:
          q = self.get_quote(symbol, exchange, advance_sim=False, for_order_entry=True)
          live_ltp = float(q.get("ltp", 0.0) or 0.0) if q else 0.0
        limit_px = self._compute_marketable_limit_price(live_ltp, action)
        if limit_px <= 0.0:
          print(f"[ORDER REJECTED] {action} {qty} {symbol} -> unable to resolve valid LTP for analyze-mode LIMIT order")
          return None
        resp = self.client.placeorder(
            strategy=strategy,
            symbol=symbol,
            action=action,
            exchange=exchange,
            price_type="LIMIT",
            price=f"{limit_px:.2f}",
            product="MIS",
            quantity=str(qty),
        )
      else:
        resp = self.client.placeorder(
            strategy=strategy,
            symbol=symbol,
            action=action,
            exchange=exchange,
            price_type="MARKET",
            product="MIS",
            quantity=str(qty),
        )

      if isinstance(resp, dict) and self._is_429_error(resp.get("message", "")):
        self._trigger_429_cooldown(60.0)
        return None
      if not isinstance(resp, dict) or resp.get("status") != "success":
        print(f"[ORDER REJECTED] {action} {qty} {symbol} -> {resp}")
        return None
      orderid = resp.get("orderid", "UNKNOWN")
      fill_exact = self._fetch_executed_price(orderid)
      if fill_exact <= 0:
        q = self.get_quote(symbol, exchange, advance_sim=False)
        if q:
          fill_exact = q["ask"] if action == "BUY" else q["bid"]
        elif live_ltp > 0.0:
          fill_exact = live_ltp
      print(f"[OPENALGO ORDER] {action} {qty} {symbol} @ ₹{fill_exact:.2f} -> {resp}")
      return {
          "status": "success",
          "orderid": orderid,
          "fill_price": fill_exact,
      }
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      print(f"[ORDER ERROR] {action} {symbol} failed: {e}")
      return None

  def place_limit_order(
      self,
      symbol,
      exchange,
      action,
      qty,
      price,
      strategy="Equity_Liquidity_Sweep_V2_1",
      product="MIS",
      force_pending=False,
  ):
    """Places a 0.05-tick-aligned LIMIT order with SIMULATION resting/partial/fill tracking."""
    act = str(action or "").strip().upper()
    qty_i = int(qty or 0)
    limit_px = self._round_to_tick(price, tick_size=0.05)
    if act not in ("BUY", "SELL") or qty_i <= 0 or limit_px <= 0.0:
      return None

    if self.mode == "SIMULATION":
      q = self.get_quote(symbol, exchange, advance_sim=False)
      curr_ltp = float(q.get("ltp", 0.0) or 0.0) if isinstance(q, dict) else 0.0
      marketable = (
          not force_pending
          and curr_ltp > 0.0
          and ((act == "BUY" and curr_ltp <= limit_px) or (act == "SELL" and curr_ltp >= limit_px))
      )
      oid = self._next_sim_orderid("SIM-LMT")
      filled_qty = qty_i if marketable else 0
      status = "complete" if marketable else "open"
      fill_px = limit_px if marketable else 0.0
      with self._order_lock:
        self._sim_orders[oid] = {
            "orderid": oid,
            "symbol": symbol,
            "exchange": exchange,
            "action": act,
            "product": product,
            "pricetype": "LIMIT",
            "price": limit_px,
            "average_price": fill_px,
            "quantity": qty_i,
            "filled_quantity": filled_qty,
            "pending_quantity": qty_i - filled_qty,
            "order_status": status,
            "manual_only": bool(force_pending),
        }
      if marketable:
        self._record_sim_position_fill(symbol, exchange, act, qty_i, fill_px, product=product)
      print(f"[SIM LIMIT ORDER] {act} {qty_i} {symbol} @ {limit_px:.2f} -> {status} ({oid})")
      return {
          "status": "success",
          "orderid": oid,
          "order_status": status,
          "price": limit_px,
          "fill_price": fill_px,
          "filled_quantity": filled_qty,
          "quantity": qty_i,
      }

    if self.is_rate_limited() or not self.client:
      return None
    try:
      resp = self.client.placeorder(
          strategy=strategy,
          symbol=symbol,
          action=act,
          exchange=exchange,
          price_type="LIMIT",
          price=f"{limit_px:.2f}",
          product=product,
          quantity=str(qty_i),
      )
      if isinstance(resp, dict) and self._is_429_error(resp.get("message", "")):
        self._trigger_429_cooldown(60.0)
        return None
      if not isinstance(resp, dict) or resp.get("status") != "success":
        print(f"[LIMIT ORDER REJECTED] {act} {qty_i} {symbol} @ ₹{limit_px:.2f} -> {resp}")
        return None
      orderid = str(resp.get("orderid", "UNKNOWN"))
      print(f"[OPENALGO LIMIT ORDER] {act} {qty_i} {symbol} @ ₹{limit_px:.2f} -> {orderid}")
      return {
          "status": "success",
          "orderid": orderid,
          "order_status": "open",
          "price": limit_px,
          "fill_price": 0.0,
          "filled_quantity": 0,
          "quantity": qty_i,
      }
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      print(f"[LIMIT ORDER ERROR] {act} {symbol} failed: {e}")
      return None

  def simulate_limit_fill(self, orderid, filled_qty, fill_price=None):
    """Test/SIMULATION helper to simulate full or partial fills on a pending LIMIT order."""
    if self.mode != "SIMULATION":
      return None
    with self._order_lock:
      o = self._sim_orders.get(str(orderid))
      if not o or o["order_status"] in ("cancelled", "rejected", "complete"):
        return None
      target_filled = min(int(o["quantity"]), max(0, int(filled_qty)))
      delta = target_filled - int(o["filled_quantity"])
      if delta <= 0:
        return dict(o)
      px = float(fill_price if fill_price is not None else o["price"])
      prev_filled = int(o["filled_quantity"])
      prev_avg = float(o["average_price"])
      new_avg = ((prev_filled * prev_avg) + (delta * px)) / target_filled
      o["filled_quantity"] = target_filled
      o["pending_quantity"] = int(o["quantity"]) - target_filled
      o["average_price"] = round(new_avg, 4)
      o["order_status"] = "complete" if target_filled >= int(o["quantity"]) else "partial"
      sym = o["symbol"]
      exch = o["exchange"]
      act = o["action"]
      prod = o.get("product", "MIS")
      snapshot = dict(o)
    self._record_sim_position_fill(sym, exch, act, delta, px, product=prod)
    return snapshot

  def cancel_order(self, orderid, strategy="Equity_Liquidity_Sweep_V2_1"):
    """Cancels an open or partially filled order safely."""
    oid = str(orderid or "").strip()
    if not oid:
      return {"status": "error", "message": "Missing orderid"}

    if self.mode == "SIMULATION":
      with self._order_lock:
        o = self._sim_orders.get(oid)
        if not o:
          return {"status": "error", "message": f"Order {oid} not found"}
        if o["order_status"] == "complete":
          return {
              "status": "error",
              "message": "Order already complete",
              "orderid": oid,
              "order_status": "complete",
              "filled_quantity": int(o["filled_quantity"]),
              "average_price": float(o["average_price"]),
          }
        o["order_status"] = "cancelled"
        cancelled_qty = max(0, int(o["quantity"]) - int(o["filled_quantity"]))
        o["pending_quantity"] = 0
        return {
            "status": "success",
            "orderid": oid,
            "order_status": "cancelled",
            "filled_quantity": int(o["filled_quantity"]),
            "average_price": float(o["average_price"]),
            "cancelled_quantity": cancelled_qty,
        }

    if self.is_rate_limited() or not self.client:
      return {"status": "error", "message": "429 cooldown active or client unavailable"}
    try:
      resp = self.client.cancelorder(order_id=oid, strategy=strategy)
      if isinstance(resp, dict) and self._is_429_error(resp.get("message", "")):
        self._trigger_429_cooldown(60.0)
        return {"status": "error", "message": resp.get("message", "429 rate limited")}
      return resp if isinstance(resp, dict) else {"status": "error", "message": str(resp)}
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      return {"status": "error", "message": str(e)}

  def modify_order(
      self,
      orderid,
      symbol,
      exchange,
      action,
      qty,
      price,
      strategy="Liquidity_VWAP_1Lot_V1",
      product="MIS",
      pricetype="LIMIT",
      trigger_price=None,
  ):
    """Modifies an existing open order via bounded REST client without placing duplicate orders."""
    oid = str(orderid or "").strip()
    if not oid:
      return {"status": "error", "message": "Missing orderid"}
    if self.mode == "SIMULATION":
      with self._order_lock:
        o = self._sim_orders.get(oid)
        if not o or o["order_status"] in ("complete", "cancelled", "rejected"):
          return {"status": "error", "message": f"Order {oid} not modifiable"}
        o["price"] = self._round_to_tick(price, tick_size=0.05)
        o["quantity"] = int(qty)
        if trigger_price is not None:
          o["trigger_price"] = self._round_to_tick(trigger_price, tick_size=0.05)
        return {"status": "success", "orderid": oid, "price": o["price"]}

    if self.is_rate_limited() or not self.client or not hasattr(self.client, "modifyorder"):
      return {"status": "error", "message": "429 cooldown active or client unavailable"}
    try:
      kwargs = {
          "order_id": oid,
          "strategy": strategy,
          "symbol": symbol,
          "action": str(action).strip().upper(),
          "exchange": exchange,
          "price_type": pricetype,
          "product": product,
          "quantity": str(int(qty)),
          "price": f"{self._round_to_tick(price, tick_size=0.05):.2f}",
      }
      if trigger_price is not None:
        kwargs["trigger_price"] = f"{self._round_to_tick(trigger_price, tick_size=0.05):.2f}"
      resp = self.client.modifyorder(**kwargs)
      if isinstance(resp, dict) and self._is_429_error(resp.get("message", "")):
        self._trigger_429_cooldown(60.0)
      return resp if isinstance(resp, dict) else {"status": "error", "message": str(resp)}
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      return {"status": "error", "message": str(e)}

  def place_stoploss_order(
      self,
      symbol,
      exchange,
      action,
      qty,
      trigger_price,
      limit_price=None,
      strategy="Liquidity_Sweep_VWAP_V1",
      product="MIS",
  ):
    """
    Places a broker-side protective SL/SL-M order where supported.
    Note: OpenAlgo Analyze/Paper mode requires LIMIT-like execution (no exchange SL matching engine);
    in Analyze mode this logs protection metadata and only sends live SL/SL-M orders in Live mode.
    """
    act = str(action or "").strip().upper()
    qty_i = int(qty or 0)
    trig_px = self._round_to_tick(trigger_price, tick_size=0.05)
    if act not in ("BUY", "SELL") or qty_i <= 0 or trig_px <= 0.0:
      return None

    lim_px = self._round_to_tick(limit_price, tick_size=0.05) if limit_price else (
        self._round_to_tick(trig_px * (1.005 if act == "BUY" else 0.995), tick_size=0.05)
    )

    if self.mode == "SIMULATION":
      oid = self._next_sim_orderid("SIM-SL")
      with self._order_lock:
        self._sim_orders[oid] = {
            "orderid": oid,
            "symbol": symbol,
            "exchange": exchange,
            "action": act,
            "product": product,
            "pricetype": "SL",
            "price": lim_px,
            "trigger_price": trig_px,
            "average_price": 0.0,
            "quantity": qty_i,
            "filled_quantity": 0,
            "pending_quantity": qty_i,
            "order_status": "trigger pending",
            "manual_only": True,
        }
      return {"status": "success", "orderid": oid, "order_status": "trigger pending", "trigger_price": trig_px}

    if self.is_rate_limited() or not self.client:
      return None
    if self._is_analyze_or_paper_mode(strategy=strategy):
      print(
          f"[PROTECTIVE SL NOTE] {symbol}: Analyze/Paper mode uses software SL monitoring "
          f"(Trigger ₹{trig_px:.2f}; broker SL-M not active in Analyze mode)."
      )
      return {"status": "analyze_software_sl", "trigger_price": trig_px}

    try:
      resp = self.client.placeorder(
          strategy=strategy,
          symbol=symbol,
          action=act,
          exchange=exchange,
          price_type="SL",
          price=f"{lim_px:.2f}",
          trigger_price=f"{trig_px:.2f}",
          product=product,
          quantity=str(qty_i),
      )
      if isinstance(resp, dict) and self._is_429_error(resp.get("message", "")):
        self._trigger_429_cooldown(60.0)
        return None
      if not isinstance(resp, dict) or resp.get("status") != "success":
        print(f"[PROTECTIVE SL REJECTED] {act} {qty_i} {symbol} @ trig ₹{trig_px:.2f} -> {resp}")
        return None
      return {"status": "success", "orderid": str(resp.get("orderid", "UNKNOWN")), "trigger_price": trig_px, "price": lim_px}
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      print(f"[PROTECTIVE SL ERROR] {act} {symbol} failed: {e}")
      return None

  @staticmethod
  def _normalize_order_row(row):
    qty = int(float(row.get("quantity") or 0))
    raw_status = str(row.get("order_status") or row.get("status") or "").strip().lower()
    filled_raw = row.get("filled_quantity", row.get("filledqty", row.get("tradedqty")))
    if filled_raw is not None:
      filled_qty = int(float(filled_raw or 0))
    elif raw_status in ("complete", "completed", "filled", "executed", "traded"):
      filled_qty = qty
    else:
      filled_qty = 0
    avg_px = float(row.get("average_price") or row.get("avg_price") or row.get("price") or 0.0)
    limit_px = float(row.get("price") or 0.0)
    out = dict(row)
    out.update({
        "orderid": str(row.get("orderid") or row.get("order_id") or ""),
        "symbol": str(row.get("symbol") or ""),
        "exchange": str(row.get("exchange") or ""),
        "action": str(row.get("action") or "").upper(),
        "product": str(row.get("product") or "MIS").upper(),
        "pricetype": str(row.get("pricetype") or row.get("price_type") or "").upper(),
        "price": limit_px,
        "average_price": avg_px,
        "quantity": qty,
        "filled_quantity": filled_qty,
        "pending_quantity": max(0, qty - filled_qty),
        "order_status": raw_status,
    })
    return out

  def get_orderbook(self):
    """Returns normalized list of orders, or None on error / 429 cooldown."""
    if self.mode == "SIMULATION":
      to_fill = []
      with self._order_lock:
        for oid, o in self._sim_orders.items():
          if o["order_status"] in ("open", "partial") and not o.get("manual_only", False):
            to_fill.append((oid, o["symbol"], o["exchange"], o["action"], o["price"], o["quantity"]))
      for oid, sym, exch, act, lim_px, qty_i in to_fill:
        q = self.get_quote(sym, exch, advance_sim=False)
        ltp = float(q.get("ltp", 0.0) or 0.0) if isinstance(q, dict) else 0.0
        if ltp > 0.0 and ((act == "BUY" and ltp <= lim_px) or (act == "SELL" and ltp >= lim_px)):
          self.simulate_limit_fill(oid, qty_i, fill_price=lim_px)
      with self._order_lock:
        return [dict(o) for o in self._sim_orders.values()]

    if self.is_rate_limited() or not self.client or not hasattr(self.client, "orderbook"):
      return None
    try:
      ob = self.client.orderbook()
      if isinstance(ob, dict) and ob.get("status") == "error":
        if self._is_429_error(ob.get("message", "")):
          self._trigger_429_cooldown(60.0)
        return None
      orders = []
      if isinstance(ob, dict):
        d = ob.get("data", {})
        orders = d.get("orders", []) if isinstance(d, dict) else (d if isinstance(d, list) else [])
      elif isinstance(ob, list):
        orders = ob
      return [self._normalize_order_row(r) for r in orders if isinstance(r, dict)]
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      return None

  def get_positions(self):
    """Returns normalized list of broker positions, or None on error / 429 cooldown."""
    if self.mode == "SIMULATION":
      with self._order_lock:
        return [dict(p) for p in self._sim_positions.values()]

    if self.is_rate_limited() or not self.client or not hasattr(self.client, "positionbook"):
      return None
    try:
      pb = self.client.positionbook()
      if isinstance(pb, dict) and pb.get("status") == "error":
        if self._is_429_error(pb.get("message", "")):
          self._trigger_429_cooldown(60.0)
        return None
      rows = []
      if isinstance(pb, dict):
        d = pb.get("data", [])
        rows = d if isinstance(d, list) else []
      elif isinstance(pb, list):
        rows = pb
      normalized = []
      for r in rows:
        if not isinstance(r, dict):
          continue
        qty_val = int(float(r.get("quantity") or r.get("netqty") or r.get("net_quantity") or 0))
        out = dict(r)
        out.update({
            "symbol": str(r.get("symbol") or "").upper(),
            "exchange": str(r.get("exchange") or "").upper(),
            "product": str(r.get("product") or "MIS").upper(),
            "quantity": qty_val,
            "average_price": float(r.get("average_price") or r.get("avg_price") or 0.0),
        })
        normalized.append(out)
      return normalized
    except Exception as e:
      if self._is_429_error(e):
        self._trigger_429_cooldown(60.0)
      return None

  def shutdown(self):
    if self.ws_connected and self.client:
      try:
        with self._sub_lock:
          if self.subscribed:
            self.client.unsubscribe_quote(
                [{"symbol": s, "exchange": e} for s, e in self.subscribed]
            )
        self.client.disconnect()
      except Exception:
        pass 