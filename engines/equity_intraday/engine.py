import csv
import datetime
import math
import os
import sys
import time
from zoneinfo import ZoneInfo

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from broker_adapter import BrokerAdapter
import config
from engines.equity_intraday.screener import select_trending_sensex_stocks

IST = ZoneInfo("Asia/Kolkata")
MIN_FREEZE_BOX_BARS = 10     # Minimum finalized 3m bars in [10:15, 11:00) IST (15 full bars)

FEED_LIVE = "FEED_LIVE"
FEED_STALE = "FEED_STALE"
FEED_RECOVERING = "FEED_RECOVERING"
FEED_DEAD = "FEED_DEAD"
FEED_STALE_THRESHOLD_SEC = 15.0
FEED_DEAD_TIMEOUT_SEC = 35.0
FEED_RECOVERY_COOLDOWN_SEC = 5.0
FEED_MAX_RECOVERY_ATTEMPTS = 3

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
CANDLE_SEC = 180              # Strict 3-minute wall-clock candles
CHASE_GUARD_LONG = 1.015     # Max 1.5% breakout extension above Base High
CHASE_GUARD_SHORT = 0.985    # Max 1.5% breakdown extension below Base Low
MAX_STRUCTURAL_STOP_PCT = 0.008  # Max 0.8% structural stop distance
MAX_SPREAD_PCT = 0.10        # Max 0.10% bid-ask spread
VOLUME_SURGE_MULTIPLIER = 1.5  # Min 1.5x rolling 10-candle volume surge
MAX_QUOTE_FAILURES = 10      # Stale-feed circuit breaker threshold (~20-30s dead feed)


def _parse_hhmm(hhmm_str, default_time):
  """Safely parses 'HH:MM' config strings into datetime.time objects."""
  try:
    h, m = map(int, str(hhmm_str).strip().split(":"))
    return datetime.time(h, m)
  except Exception:
    return default_time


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

  # Recover today's cumulative P&L and trade count so restarts never bypass daily kill-switches
  today_prefix = datetime.date.today().strftime("%Y-%m-%d")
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
  """Atomic CSV append with retry protection against Windows/Excel file locks."""
  for attempt in range(3):
    try:
      with open(LOG_FILE, mode="a", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(row)
        f.flush()
        os.fsync(f.fileno())
      return
    except PermissionError:
      print(f"[CSV RETRY] {LOG_FILE} locked by another process (e.g. Excel). Retrying in 1s...")
      time.sleep(1.0)
  print(f"[CRITICAL CSV ERROR] Failed to write trade row after 3 attempts: {row}")


def compute_ema(closes, period=9):
  """Computes Exponential Moving Average over closed prices."""
  if not closes:
    return 0.0
  k = 2.0 / (period + 1)
  ema = closes[0]
  for c in closes[1:]:
    ema = (c * k) + (ema * (1.0 - k))
  return ema


def _now_ist() -> datetime.datetime:
  """Returns current timezone-aware datetime in Asia/Kolkata (IST)."""
  return datetime.datetime.now(IST)


def _parse_candle_ts_ist(ts_val):
  """Parses candle timestamp (str/datetime/epoch) into timezone-aware Asia/Kolkata datetime."""
  if ts_val is None or ts_val == "":
    return None
  if isinstance(ts_val, datetime.datetime):
    if ts_val.tzinfo is None:
      return ts_val.replace(tzinfo=IST)
    return ts_val.astimezone(IST)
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
    if dt.tzinfo is None:
      return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)
  except ValueError:
    pass

  for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
    try:
      dt = datetime.datetime.strptime(s[:19], fmt)
      return dt.replace(tzinfo=IST)
    except ValueError:
      continue
  return None


def _floor_3m_ist(dt: datetime.datetime) -> datetime.datetime:
  """Floors an IST datetime to the start of its 3-minute candle bucket."""
  dt_ist = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
  floored_min = (dt_ist.minute // 3) * 3
  return dt_ist.replace(minute=floored_min, second=0, microsecond=0)


class FreezeBoxManager:
  """Manages strict 10:15:00-11:00:00 IST Freeze Box construction, locking, and restart recovery."""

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
    """Locks Base High/Low at 11:00:00 IST and blocks dependent entries if bars are insufficient."""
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
    """
    Processes a finalized 3m candle using its IST candle timestamp.
    Returns status: 'ADDED_TO_BOX', 'DUPLICATE', 'IGNORED_LOCKED', 'POST_LOCK', 'PRE_BOX', or 'INVALID'.
    """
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
      if c_time < self.window_start:
        return "IGNORED_LOCKED"
      return "POST_LOCK"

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

  def reconstruct_from_history(
      self,
      hist_candles: list,
      now_ist: datetime.datetime = None,
      simulation_mode: bool = False,
  ) -> list:
    """Reconstructs today's Session VWAP bars and Freeze Box from historical 3m bars."""
    ref_ist = now_ist if now_ist is not None else _now_ist()
    if ref_ist.tzinfo is None:
      ref_ist = ref_ist.replace(tzinfo=IST)
    else:
      ref_ist = ref_ist.astimezone(IST)

    parsed_bars = []
    seen_hist = set()
    for c in hist_candles or []:
      c_ts = _parse_candle_ts_ist(c.get("timestamp"))
      if c_ts is None or c_ts.date() != ref_ist.date():
        continue
      if c_ts in seen_hist:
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
      reason = "SIMULATION_INIT" if simulation_mode else "POST_1100_RESTART"
      self.lock(reason=reason)

    return dedup_candles

  def can_trade(self) -> bool:
    return (
        self.locked
        and not self.blocked
        and self.base_high is not None
        and self.base_low is not None
    )


def _parse_exchange_ts_ist(ts_val, ref_ist: datetime.datetime = None):
  """Parses quote exchange timestamp (ISO, date+time, HH:MM:SS, or epoch) into IST datetime."""
  if ts_val is None or ts_val == "":
    return None
  parsed = _parse_candle_ts_ist(ts_val)
  if parsed is not None:
    return parsed
  s = str(ts_val).strip()
  ref = ref_ist or _now_ist()
  for fmt in ("%H:%M:%S", "%H:%M"):
    try:
      t = datetime.datetime.strptime(s[:8], fmt).time()
      return datetime.datetime.combine(ref.date(), t, tzinfo=IST)
    except ValueError:
      continue
  return None


class EquityFeedHealthMachine:
  """Per-symbol 4-state feed-health state machine (FEED_LIVE, FEED_STALE, FEED_RECOVERING, FEED_DEAD)."""

  def __init__(
      self,
      symbols=None,
      stale_threshold_sec: float = FEED_STALE_THRESHOLD_SEC,
      dead_timeout_sec: float = FEED_DEAD_TIMEOUT_SEC,
      recovery_cooldown_sec: float = FEED_RECOVERY_COOLDOWN_SEC,
      max_recovery_attempts: int = FEED_MAX_RECOVERY_ATTEMPTS,
  ):
    self.stale_threshold_sec = float(stale_threshold_sec)
    self.dead_timeout_sec = float(dead_timeout_sec)
    self.recovery_cooldown_sec = float(recovery_cooldown_sec)
    self.max_recovery_attempts = int(max_recovery_attempts)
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
          "last_reject_reason": None,
      }
    return self._symbols[sym]

  def get_record(self, sym: str) -> dict:
    return dict(self._ensure(sym))

  def get_state(self, sym: str) -> str:
    return self._ensure(sym)["state"]

  def is_live(self, sym: str) -> bool:
    rec = self._ensure(sym)
    return rec["state"] == FEED_LIVE and rec["last_valid_ltp"] is not None

  def validate_quote(self, sym: str, q, now_ist: datetime.datetime = None):
    """Validates quote structure, LTP (>0 and finite), freshness, and exchange timestamp."""
    ref_ist = now_ist or _now_ist()
    if ref_ist.tzinfo is None:
      ref_ist = ref_ist.replace(tzinfo=IST)
    else:
      ref_ist = ref_ist.astimezone(IST)

    if not isinstance(q, dict):
      return False, "empty_or_non_dict_quote", None
    if q.get("stale_cache"):
      return False, "stale_cache_flag", None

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
    ex_ts = _parse_exchange_ts_ist(ex_raw, ref_ist=ref_ist)
    if ex_ts is not None:
      ex_age = (ref_ist - ex_ts).total_seconds()
      if ex_age > self.stale_threshold_sec:
        return False, f"stale_exchange_ts({ex_age:.1f}s)", ex_ts
      rec = self._ensure(sym)
      if rec["last_exchange_ts"] is not None and ex_ts < rec["last_exchange_ts"]:
        return False, "out_of_order_exchange_ts", ex_ts

    return True, ltp, ex_ts

  def process_quote(
      self,
      sym: str,
      q,
      now_ist: datetime.datetime = None,
      now_mono: float = None,
  ) -> str:
    """Evaluates an incoming quote and transitions per-symbol feed state."""
    ref_ist = now_ist or _now_ist()
    if ref_ist.tzinfo is None:
      ref_ist = ref_ist.replace(tzinfo=IST)
    else:
      ref_ist = ref_ist.astimezone(IST)
    now_m = time.monotonic() if now_mono is None else float(now_mono)
    rec = self._ensure(sym)

    ok, result, ex_ts = self.validate_quote(sym, q, now_ist=ref_ist)
    if ok:
      prev_state = rec["state"]
      rec["state"] = FEED_LIVE
      rec["last_local_recv_ts"] = ref_ist
      rec["last_local_recv_mono"] = now_m
      rec["last_valid_ltp"] = result
      if ex_ts is not None:
        rec["last_exchange_ts"] = ex_ts
      rec["stale_since_mono"] = None
      rec["recovery_attempts"] = 0
      rec["last_reject_reason"] = None
      if prev_state != FEED_LIVE:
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

  def attempt_recovery(
      self,
      sym: str,
      broker,
      exchange: str,
      now_ist: datetime.datetime = None,
      now_mono: float = None,
  ) -> str:
    """Attempts controlled resubscription + cooldown-respecting REST fallback for stale/recovering feeds."""
    rec = self._ensure(sym)
    if rec["state"] in (FEED_LIVE, FEED_DEAD):
      return rec["state"]

    now_m = time.monotonic() if now_mono is None else float(now_mono)
    if rec["state"] == FEED_STALE:
      rec["state"] = FEED_RECOVERING

    if rec["last_recovery_mono"] is not None and (now_m - rec["last_recovery_mono"]) < self.recovery_cooldown_sec:
      return rec["state"]

    rec["last_recovery_mono"] = now_m
    rec["recovery_attempts"] += 1

    # 1. Approved WebSocket resubscription path
    if getattr(broker, "ws_connected", False) and getattr(broker, "client", None):
      try:
        if hasattr(broker, "resubscribe_quote"):
          broker.resubscribe_quote(sym, exchange)
        else:
          with getattr(broker, "_sub_lock", _NullLock()):
            if hasattr(broker, "subscribed"):
              broker.subscribed.discard((sym, exchange))
          if hasattr(broker, "ensure_subscribed"):
            broker.ensure_subscribed(sym, exchange)
      except Exception:
        pass

    # 2. Controlled REST fallback strictly honoring rate-limit cooldown
    rate_limited = bool(getattr(broker, "is_rate_limited", None) and broker.is_rate_limited())
    if not rate_limited:
      try:
        probe_q = broker.get_quote(sym, exchange, advance_sim=False, allow_rest=True, for_order_entry=True)
        if probe_q is not None:
          new_state = self.process_quote(sym, probe_q, now_ist=now_ist, now_mono=now_m)
          if new_state == FEED_LIVE:
            return FEED_LIVE
      except Exception:
        pass

    stale_age = now_m - (rec["stale_since_mono"] if rec["stale_since_mono"] is not None else now_m)
    if stale_age >= self.dead_timeout_sec and rec["recovery_attempts"] >= self.max_recovery_attempts:
      rec["state"] = FEED_DEAD
      print(
          f"\n[FEED DEAD | {sym}] Recovery failed after {rec['recovery_attempts']} attempts "
          f"({stale_age:.1f}s stale)"
      )
    return rec["state"]


class _NullLock:
  def __enter__(self):
    return self

  def __exit__(self, exc_type, exc, tb):
    return False


def _verify_protective_exit(broker, sym: str, exchange: str, exit_resp, strategy: str = "V1_Equity_Intraday_Engine"):
  """Verifies protective exit order response and broker position status before marking closed."""
  if not isinstance(exit_resp, dict) or exit_resp.get("status") != "success":
    return False, f"Exit order failed/rejected: {exit_resp}"

  orderid = str(exit_resp.get("orderid") or "").strip()
  if not orderid:
    return False, "Missing orderid in exit response"

  if getattr(broker, "mode", "").upper() == "SIMULATION" or orderid.startswith("SIM-"):
    return True, f"SIM_VERIFIED:{orderid}"

  client = getattr(broker, "client", None)
  if client is None:
    return False, "Broker client unavailable for exit verification"

  # 1. Verify order status via orderstatus() or orderbook()
  order_status = None
  try:
    if hasattr(client, "orderstatus"):
      st_resp = client.orderstatus(order_id=orderid, strategy=strategy)
      if isinstance(st_resp, dict):
        data = st_resp.get("data", st_resp)
        if isinstance(data, dict):
          order_status = str(data.get("order_status") or data.get("status") or "").strip().lower()
    if not order_status and hasattr(client, "orderbook"):
      ob = client.orderbook()
      orders = []
      if isinstance(ob, dict):
        d = ob.get("data", {})
        orders = d.get("orders", []) if isinstance(d, dict) else (d if isinstance(d, list) else [])
      for o in orders:
        if isinstance(o, dict) and str(o.get("orderid", "")) == orderid:
          order_status = str(o.get("order_status") or o.get("status") or "").strip().lower()
          break
  except Exception as exc:
    return False, f"Order status verification error: {exc}"

  if order_status in ("rejected", "cancelled", "canceled", "failed", "open", "pending", "trigger pending"):
    return False, f"Order {orderid} not completed (status={order_status})"
  if order_status and order_status not in ("complete", "completed", "filled", "executed", "success", "traded"):
    return False, f"Unexpected order status for {orderid}: {order_status}"

  # 2. Verify broker net position is 0 via openposition() or positionbook()
  try:
    if hasattr(client, "openposition"):
      pos_resp = client.openposition(strategy=strategy, symbol=sym, exchange=exchange, product="MIS")
      if isinstance(pos_resp, dict):
        if pos_resp.get("status") == "error":
          return False, f"openposition error: {pos_resp.get('message')}"
        data = pos_resp.get("data", pos_resp)
        if isinstance(data, dict):
          net_qty = int(float(data.get("quantity") or data.get("netqty") or data.get("net_quantity") or 0))
          if net_qty != 0:
            return False, f"Broker openposition still open for {sym}: netqty={net_qty}"
    elif hasattr(client, "positionbook"):
      pb = client.positionbook()
      if isinstance(pb, dict):
        rows = pb.get("data", [])
        if isinstance(rows, list):
          for row in rows:
            if isinstance(row, dict) and str(row.get("symbol", "")).upper() == sym.upper():
              net_qty = int(float(row.get("quantity") or row.get("netqty") or row.get("net_quantity") or 0))
              if net_qty != 0:
                return False, f"Broker positionbook still open for {sym}: netqty={net_qty}"
  except Exception as exc:
    return False, f"Position verification error: {exc}"

  return True, f"VERIFIED:{orderid}:{order_status or 'ok'}"


def current_candle_bucket(now_ist=None):
  now = now_ist if now_ist is not None else _now_ist()
  return (now.hour * 3600 + now.minute * 60 + now.second) // CANDLE_SEC


def check_volume_surge(candles, current_vol):
  """Checks if current volume >= 1.5x rolling 10-candle average."""
  if not candles:
    return True
  prior = candles[-10:]
  avg_vol = sum(c.get("volume", 0) for c in prior) / len(prior) if prior else 0.0
  if avg_vol <= 0:
    return True
  return current_vol >= (VOLUME_SURGE_MULTIPLIER * avg_vol)


def hydrate_symbol_history(broker, sym, exchange, now_ist=None, freeze_box=None, simulation_mode=False):
  """Hydrates morning 3m candles from 09:15 AM, computing cumulative Session VWAP and IST Freeze Box boundaries."""
  hist_candles = broker.fetch_intraday_history(sym, exchange, interval="3m")
  obs_t = _parse_hhmm(getattr(config, "EQUITY_OBSERVE_START", "10:15"), datetime.time(10, 15))
  win_t = _parse_hhmm(getattr(config, "EQUITY_WINDOW_START", "11:00"), datetime.time(11, 0))

  fb = freeze_box or FreezeBoxManager(symbol=sym, observe_start=obs_t, window_start=win_t)
  dedup_candles = fb.reconstruct_from_history(
      hist_candles,
      now_ist=now_ist,
      simulation_mode=simulation_mode,
  )

  sum_pv = 0.0
  sum_vol = 0.0
  for c in dedup_candles:
    h = c["high"]
    l = c["low"]
    cl = c["close"]
    vol = c.get("volume", 0.0)
    typ_px = (h + l + cl) / 3.0
    sum_pv += typ_px * vol
    sum_vol += vol

  session_vwap = round(sum_pv / sum_vol, 2) if sum_vol > 0 else (dedup_candles[-1]["close"] if dedup_candles else 0.0)
  return dedup_candles, sum_pv, sum_vol, session_vwap, fb.base_high, fb.base_low, fb


def run_equity_engine(custom_symbols=None, custom_direction=None, headless=False):
  daily_pnl, trades_today = init_csv()
  broker = BrokerAdapter()

  max_trades = getattr(config, "EQUITY_MAX_TRADES_PER_DAY", 2)
  max_daily_loss = getattr(config, "EQUITY_MAX_DAILY_LOSS", -800.0)
  max_risk_trade = getattr(config, "EQUITY_MAX_RISK_PER_TRADE", 400.0)
  max_notional = getattr(config, "EQUITY_MAX_NOTIONAL", 25000.0)
  charges_per_trade = getattr(config, "EQUITY_ESTIMATED_CHARGES", 35.0)
  exchange = getattr(config, "EQUITY_EXCHANGE", "NSE")

  # Configurable Session Time Windows (IST)
  if config.MODE == "SIMULATION":
    observe_start = datetime.time(0, 0)
    window_start = datetime.time(0, 0)
    window_end = datetime.time(23, 59)
    eod_exit_time = datetime.time(23, 59)
  else:
    observe_start = _parse_hhmm(getattr(config, "EQUITY_OBSERVE_START", "10:15"), datetime.time(10, 15))
    window_start = _parse_hhmm(getattr(config, "EQUITY_WINDOW_START", "11:00"), datetime.time(11, 0))
    window_end = _parse_hhmm(getattr(config, "EQUITY_WINDOW_END", "13:30"), datetime.time(13, 30))
    eod_exit_time = _parse_hhmm(getattr(config, "EQUITY_EOD_EXIT", "15:10"), datetime.time(15, 10))

  # 1. Startup Guardrail Check
  if trades_today >= max_trades:
    print(f"\n[DAILY LIMIT REACHED] {trades_today}/{max_trades} trades executed today. Halting.")
    return
  if daily_pnl <= max_daily_loss:
    print(f"\n[KILL SWITCH TRIGGERED] Daily P&L ₹{daily_pnl:.2f} <= ₹{max_daily_loss:.2f}. Halting.")
    return

  # 2. Screener Execution & Candidate Selection
  if custom_symbols and custom_direction:
    direction = custom_direction.upper()
    watch_symbols = custom_symbols
    regime = "BULLISH" if direction == "LONG" else "BEARISH"
  else:
    regime, direction, screened_symbols = select_trending_sensex_stocks(broker)
    if regime == "SIDEWAYS" or not screened_symbols:
      if not headless and config.MODE != "SIMULATION":
        override = input("Market is SIDEWAYS. Manually override candidates? [y/N]: ").strip().lower()
        if override != "y":
          print("[ENGINE] Exiting per market regime standing-down protocol.")
          return
        dir_in = input("Direction [LONG/SHORT]: ").strip().upper()
        sym_in = input("Symbols (comma-separated): ").strip().upper()
        direction = dir_in if dir_in in ("LONG", "SHORT") else "LONG"
        watch_symbols = [s.strip() for s in sym_in.split(",") if s.strip()]
      else:
        print("[ENGINE] Standing down per market regime protocol.")
        return
    else:
      watch_symbols = screened_symbols

  if not headless and config.MODE != "SIMULATION":
    default_str = ",".join(watch_symbols)
    sym_in = input(f"Watchlist [{default_str}]: ").strip().upper()
    if sym_in:
      watch_symbols = [s.strip() for s in sym_in.split(",") if s.strip()]

  print("\n" + "=" * 80)
  print(f"   V1.0 NSE CASH EQUITY INTRADAY ENGINE [{config.MODE}]")
  print(f"   Direction: {direction} | Watchlist: {watch_symbols}")
  print(
      f"   Session Windows: Freeze Box [{observe_start.strftime('%H:%M')} - {window_start.strftime('%H:%M')}]"
      f" | Trade [{window_start.strftime('%H:%M')} - {window_end.strftime('%H:%M')}]"
  )
  print(f"   Max Risk/Trade: ₹{max_risk_trade:.2f} | Max Notional: ₹{max_notional:.2f} | Daily Loss Cap: ₹{max_daily_loss:.2f}")
  print(f"   Resume State: {trades_today}/{max_trades} trades executed today (P&L: ₹{daily_pnl:.2f})")
  print("=" * 80 + "\n")

  # 3. State Initialization & History Hydration (IST Freeze Box)
  startup_ist = _now_ist()
  fb_obs_start = _parse_hhmm(getattr(config, "EQUITY_OBSERVE_START", "10:15"), datetime.time(10, 15))
  fb_win_start = _parse_hhmm(getattr(config, "EQUITY_WINDOW_START", "11:00"), datetime.time(11, 0))
  is_sim_mode = config.MODE == "SIMULATION"

  state = {}
  for sym in watch_symbols:
    fb = FreezeBoxManager(symbol=sym, observe_start=fb_obs_start, window_start=fb_win_start)
    hist_c, sum_pv, sum_vol, vwap, bh, bl, fb = hydrate_symbol_history(
        broker,
        sym,
        exchange,
        now_ist=startup_ist,
        freeze_box=fb,
        simulation_mode=is_sim_mode,
    )
    state[sym] = {
        "ticks": [],
        "candles": hist_c,
        "sum_pv": sum_pv,
        "sum_vol": sum_vol,
        "session_vwap": vwap,
        "base_high": bh,
        "base_low": bl,
        "freeze_box": fb,
        "candle_start_vol": 0.0,
        "last_quote": None,
    }
    bh_str = f"₹{bh:.2f}" if bh is not None else "PENDING"
    bl_str = f"₹{bl:.2f}" if bl is not None else "PENDING"
    fb_status = "BLOCKED" if fb.blocked else ("LOCKED" if fb.locked else "OPEN")
    print(f"[{sym}] Hydrated {len(hist_c)} 3m candles | Session VWAP: ₹{vwap:.2f} | Base: [{bl_str} - {bh_str}] ({fb_status})")

  # Position & Execution tracking variables
  in_trade = False
  active_sym = None
  entry_price = 0.0
  stop_loss = 0.0
  initial_sl = 0.0
  risk_per_share = 0.0
  qty = 0
  stage = "IDLE"
  highest_stage = "IDLE"
  highest_price = 0.0
  lowest_price = 999999.0
  stage1_trigger = 0.0
  stage2_trigger = 0.0
  hard_target = 0.0
  cost_buffer_pts = 0.0

  feed_health = EquityFeedHealthMachine(symbols=watch_symbols)
  feed_paused_logged = False
  last_failsafe_exit_mono = 0.0
  last_bucket = current_candle_bucket(startup_ist)
  bucket_start_ist = _floor_3m_ist(startup_ist)
  discard_first_partial_bucket = config.MODE != "SIMULATION"
  sim_ticks_in_bucket = 0

  try:
    while True:
      now = _now_ist()
      now_t = now.time()

      # 4. Daily Kill-Switch Guard
      if trades_today >= max_trades:
        print(f"\n[DAILY LIMIT REACHED] {trades_today}/{max_trades} trades completed today. Stopping.")
        break
      if daily_pnl <= max_daily_loss:
        print(f"\n[KILL SWITCH TRIGGERED] Daily P&L ₹{daily_pnl:.2f} <= ₹{max_daily_loss:.2f}. Halting.")
        break

      # 5. EOD MIS Square-Off check
      if in_trade and now_t >= eod_exit_time:
        print(f"\n[EOD MIS SQUARE-OFF] {eod_exit_time.strftime('%H:%M')} IST cutoff reached. Closing active {direction} position...")
        exit_action = "SELL" if direction == "LONG" else "BUY"
        exit_resp = broker.place_market_order(active_sym, exchange, exit_action, qty, strategy="V1_Equity_Intraday_Engine")
        if exit_resp and exit_resp.get("status") == "success":
          last_ltp = state[active_sym]["last_quote"]["ltp"] if state[active_sym]["last_quote"] else entry_price
          exit_px = exit_resp["fill_price"] if exit_resp["fill_price"] > 0 else last_ltp
          if direction == "LONG":
            gross = round((exit_px - entry_price) * qty, 2)
          else:
            gross = round((entry_price - exit_px) * qty, 2)
          net = round(gross - charges_per_trade, 2)
          daily_pnl = round(daily_pnl + net, 2)
          trades_today += 1
          ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
          log_trade([ts_str, active_sym, direction, qty, entry_price, exit_px, stop_loss, highest_stage, "EOD_SQUAREOFF", gross, net, daily_pnl])
          print(f"[EXIT EXECUTED] EOD MIS Square-off: {active_sym} @ ₹{exit_px:.2f} | Net P&L: ₹{net:.2f}")
          in_trade = False
          active_sym = None
          break

      # Hunting window closure check
      if not in_trade and now_t >= window_end:
        print(f"\n[WINDOW CLOSED] Past {window_end.strftime('%H:%M')} entry cutoff with no active position.")
        break

      # 6. Quote Polling & 4-State Feed-Health State Machine
      symbols_to_poll = [active_sym] if in_trade else watch_symbols
      any_live_quote = False
      now_m = time.monotonic()

      for sym in symbols_to_poll:
        st = state[sym]
        q = broker.get_quote(sym, exchange)
        f_state = feed_health.process_quote(sym, q, now_ist=now, now_mono=now_m)
        if f_state != FEED_LIVE:
          f_state = feed_health.attempt_recovery(sym, broker, exchange, now_ist=now, now_mono=now_m)
          if f_state == FEED_LIVE:
            rec = feed_health.get_record(sym)
            q = {"ltp": rec["last_valid_ltp"], "valid_depth": False, "spread": 999.0}

        if f_state == FEED_LIVE and isinstance(q, dict) and float(q.get("ltp", 0) or 0) > 0:
          any_live_quote = True
          st["last_quote"] = q
          ltp = float(q["ltp"])
          st["ticks"].append(ltp)
          if st["candle_start_vol"] == 0:
            st["candle_start_vol"] = q.get("volume", 0.0)

          if in_trade and sym == active_sym:
            highest_price = max(highest_price, ltp)
            lowest_price = min(lowest_price, ltp)
            dist_sl = abs(ltp - stop_loss)
            print(
                f"  [{direction} {active_sym}] LTP: ₹{ltp:.2f} | SL: ₹{stop_loss:.2f} (Dist: ₹{dist_sl:.2f}) | Stage: {stage} | Trailing Peak: ₹{highest_price:.2f}   ",
                end="\r",
                flush=True,
            )
          elif not in_trade:
            print(
                f"  [HUNTING {direction}] {sym} LTP: ₹{ltp:.2f} | VWAP: ₹{st['session_vwap']:.2f} | Base High: ₹{st['base_high'] or 0:.2f} | Base Low: ₹{st['base_low'] or 0:.2f}   ",
                end="\r",
                flush=True,
            )

      if any_live_quote:
        if feed_paused_logged:
          print("\n[FEED RESUMED] Live equity quotes restored.")
          feed_paused_logged = False
      elif getattr(broker, "is_rate_limited", None) and broker.is_rate_limited():
        if not feed_paused_logged:
          print("\n[FEED PAUSED - 429 COOLDOWN] Waiting on passive WebSocket ticks (sleeping 5s)...")
          feed_paused_logged = True
        if not (in_trade and feed_health.get_state(active_sym) == FEED_DEAD):
          time.sleep(5.0)
          continue
      else:
        feed_paused_logged = False

      if in_trade and feed_health.get_state(active_sym) == FEED_DEAD:
        if (now_m - last_failsafe_exit_mono) >= FEED_RECOVERY_COOLDOWN_SEC:
          last_failsafe_exit_mono = now_m
          print(f"\n[FAIL-SAFE EXIT] Persistent FEED_DEAD on {active_sym}. Placing protective MARKET exit...")
          exit_action = "SELL" if direction == "LONG" else "BUY"
          exit_resp = broker.place_market_order(active_sym, exchange, exit_action, qty, strategy="V1_Equity_Intraday_Engine")
          ok_verified, verify_msg = _verify_protective_exit(
              broker, active_sym, exchange, exit_resp, strategy="V1_Equity_Intraday_Engine"
          )
          if ok_verified:
            last_ltp = state[active_sym]["last_quote"]["ltp"] if state[active_sym]["last_quote"] else entry_price
            exit_px = exit_resp["fill_price"] if exit_resp.get("fill_price", 0) > 0 else last_ltp
            if direction == "LONG":
              gross = round((exit_px - entry_price) * qty, 2)
            else:
              gross = round((entry_price - exit_px) * qty, 2)
            net = round(gross - charges_per_trade, 2)
            daily_pnl = round(daily_pnl + net, 2)
            trades_today += 1
            ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
            log_trade([ts_str, active_sym, direction, qty, entry_price, exit_px, stop_loss, highest_stage, "FAILSAFE_DEAD_FEED", gross, net, daily_pnl])
            print(f"[EXIT VERIFIED] Dead-feed protective exit confirmed ({verify_msg}): {active_sym} @ ₹{exit_px:.2f} | Net: ₹{net:.2f}")
            in_trade = False
            active_sym = None
            break
          else:
            print(f"[CRITICAL FAILSAFE PENDING | {active_sym}] {verify_msg} — keeping in_trade=True and retrying!")

      # 7. In-Trade Live Tick Trailing & Exit Evaluation (strictly blocked on non-LIVE feeds)
      if in_trade and feed_health.is_live(active_sym) and state[active_sym]["last_quote"]:
        curr_ltp = state[active_sym]["last_quote"]["ltp"]
        exit_triggered = False
        exit_reason = None

        if direction == "LONG":
          # Stage 1: Breakeven Lock at +1.5R
          if curr_ltp >= stage1_trigger and stage == "ENTRY":
            stage = "STAGE_1"
            highest_stage = "STAGE_1"
            stop_loss = max(stop_loss, entry_price + cost_buffer_pts)
            print(f"\n[STAGE 1 HIT | {active_sym}] +1.5R achieved. Stop loss moved to cost-adjusted breakeven: ₹{stop_loss:.2f}")

          # Stage 2: Profit Lock (+1.0R) at +2.5R & Activate 2-Candle Swing / 9 EMA Trail
          if curr_ltp >= stage2_trigger and stage != "STAGE_2":
            stage = "STAGE_2"
            highest_stage = "STAGE_2"
            stop_loss = max(stop_loss, entry_price + risk_per_share)
            print(f"\n[STAGE 2 HIT | {active_sym}] +2.5R achieved. Locked +1.0R floor: ₹{stop_loss:.2f}. Swing trailing & 9 EMA active.")

          # Hard Target: 1:4.0 R:R
          if curr_ltp >= hard_target:
            exit_triggered = True
            exit_reason = "HARD_TARGET_4R"
            highest_stage = "HARD_TARGET_4R"

          # Stop Loss / Trailing Stop Trigger
          if curr_ltp <= stop_loss:
            exit_triggered = True
            if stage == "STAGE_2":
              exit_reason = "PROFIT_LOCK_1R"
            elif stage == "STAGE_1":
              exit_reason = "BREAKEVEN_STOP"
            else:
              exit_reason = "STOP_LOSS"

        elif direction == "SHORT":
          # Stage 1: Breakeven Lock at +1.5R (Price drops)
          if curr_ltp <= stage1_trigger and stage == "ENTRY":
            stage = "STAGE_1"
            highest_stage = "STAGE_1"
            stop_loss = min(stop_loss, entry_price - cost_buffer_pts)
            print(f"\n[STAGE 1 HIT | {active_sym}] +1.5R achieved. Stop loss moved to cost-adjusted breakeven: ₹{stop_loss:.2f}")

          # Stage 2: Profit Lock (+1.0R) at +2.5R & Activate 2-Candle Swing / 9 EMA Trail
          if curr_ltp <= stage2_trigger and stage != "STAGE_2":
            stage = "STAGE_2"
            highest_stage = "STAGE_2"
            stop_loss = min(stop_loss, entry_price - risk_per_share)
            print(f"\n[STAGE 2 HIT | {active_sym}] +2.5R achieved. Locked +1.0R floor: ₹{stop_loss:.2f}. Swing trailing & 9 EMA active.")

          # Hard Target: 1:4.0 R:R
          if curr_ltp <= hard_target:
            exit_triggered = True
            exit_reason = "HARD_TARGET_4R"
            highest_stage = "HARD_TARGET_4R"

          # Stop Loss / Trailing Stop Trigger
          if curr_ltp >= stop_loss:
            exit_triggered = True
            if stage == "STAGE_2":
              exit_reason = "PROFIT_LOCK_1R"
            elif stage == "STAGE_1":
              exit_reason = "BREAKEVEN_STOP"
            else:
              exit_reason = "STOP_LOSS"

        if exit_triggered:
          exit_action = "SELL" if direction == "LONG" else "BUY"
          print(f"\n[TRIGGER: {exit_reason}] Executing {exit_action} {qty} {active_sym} @ Market (LTP: ₹{curr_ltp:.2f})...")
          exit_resp = broker.place_market_order(active_sym, exchange, exit_action, qty, strategy="V1_Equity_Intraday_Engine")
          if exit_resp and exit_resp.get("status") == "success":
            exit_px = exit_resp["fill_price"] if exit_resp["fill_price"] > 0 else curr_ltp
            if direction == "LONG":
              gross = round((exit_px - entry_price) * qty, 2)
            else:
              gross = round((entry_price - exit_px) * qty, 2)
            net = round(gross - charges_per_trade, 2)
            daily_pnl = round(daily_pnl + net, 2)
            trades_today += 1
            ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
            log_trade([ts_str, active_sym, direction, qty, entry_price, exit_px, stop_loss, highest_stage, exit_reason, gross, net, daily_pnl])
            print(f"[EXIT CONFIRMED] {active_sym} exited @ ₹{exit_px:.2f} | Gross: ₹{gross:.2f} | Net: ₹{net:.2f} | Daily: ₹{daily_pnl:.2f}")
            in_trade = False
            active_sym = None
            if config.MODE == "SIMULATION" or trades_today >= max_trades or daily_pnl <= max_daily_loss:
              break
            continue

      # 8. 3-Minute Wall-Clock Candle Completion State Machine (Asia/Kolkata candle timestamps)
      curr_bucket = current_candle_bucket(now)
      candle_closed = False
      closed_candle_ist = None

      if config.MODE == "SIMULATION":
        sim_ticks_in_bucket += 1
        if sim_ticks_in_bucket >= 4:
          candle_closed = True
          sim_ticks_in_bucket = 0
          closed_candle_ist = _floor_3m_ist(now)
      else:
        if curr_bucket != last_bucket:
          last_bucket = curr_bucket
          closed_candle_ist = bucket_start_ist
          bucket_start_ist = _floor_3m_ist(now)
          if discard_first_partial_bucket:
            discard_first_partial_bucket = False
            for s in watch_symbols:
              state[s]["ticks"] = []
            print(f"\n[CANDLE SYNC] First truncated startup bucket discarded. Clean 3m aggregation engaged.")
            if now_t >= fb_win_start:
              for s in watch_symbols:
                fb_s = state[s]["freeze_box"]
                if not fb_s.locked:
                  fb_s.lock(reason="11:00:00_IST")
            continue
          candle_closed = True

      if candle_closed:
        for sym in symbols_to_poll:
          st = state[sym]
          fb = st["freeze_box"]
          if not st["ticks"]:
            if not is_sim_mode and now_t >= fb.window_start and not fb.locked:
              fb.lock(reason="11:00:00_IST")
            continue

          c_open = st["ticks"][0]
          c_close = st["ticks"][-1]
          c_high = max(st["ticks"])
          c_low = min(st["ticks"])
          st["ticks"] = []

          # Compute candle volume
          cur_vol = st["last_quote"].get("volume", 0.0) if st["last_quote"] else 0.0
          if config.MODE == "SIMULATION" and not in_trade:
            c_volume = 75000.0
          else:
            c_volume = max(100.0, float(cur_vol - st["candle_start_vol"])) if cur_vol > st["candle_start_vol"] else 30000.0
          st["candle_start_vol"] = cur_vol

          candle_ts_ist = closed_candle_ist or _floor_3m_ist(now)
          new_candle = {
              "timestamp": candle_ts_ist.strftime("%Y-%m-%d %H:%M:%S"),
              "open": c_open,
              "high": c_high,
              "low": c_low,
              "close": c_close,
              "volume": c_volume,
          }

          fb_status = fb.process_candle(new_candle, allow_auto_lock=not is_sim_mode)
          if fb_status == "DUPLICATE":
            continue
          if not is_sim_mode and now_t >= fb.window_start and not fb.locked:
            fb.lock(reason="11:00:00_IST")

          st["base_high"] = fb.base_high
          st["base_low"] = fb.base_low
          st["candles"].append(new_candle)

          # Update cumulative intraday Session VWAP
          typ_px = (c_high + c_low + c_close) / 3.0
          st["sum_pv"] += typ_px * c_volume
          st["sum_vol"] += c_volume
          if st["sum_vol"] > 0:
            st["session_vwap"] = round(st["sum_pv"] / st["sum_vol"], 2)

          if fb_status == "ADDED_TO_BOX":
            print(
                f"\n[CANDLE CLOSE | {sym}] 3m ({candle_ts_ist.strftime('%H:%M:%S')} IST): "
                f"O:{c_open:.2f} H:{c_high:.2f} L:{c_low:.2f} C:{c_close:.2f} (Vol: {int(c_volume)})"
                f" | Freeze Box: [{st['base_low']:.2f} - {st['base_high']:.2f}] | VWAP: ₹{st['session_vwap']:.2f}"
            )

          # In-Trade Stage 2 Trailing stop adjustments (Swing low/high & 9 EMA)
          if in_trade and sym == active_sym and stage == "STAGE_2" and feed_health.is_live(sym):
            closes = [c["close"] for c in st["candles"]]
            ema9 = compute_ema(closes, period=9)

            if direction == "LONG":
              if len(st["candles"]) >= 2:
                swing_low = min(st["candles"][-1]["low"], st["candles"][-2]["low"])
                if swing_low > stop_loss:
                  stop_loss = round(swing_low, 2)
                  print(f"\n[SWING TRAIL | {sym}] Trailing SL tightened to 2-candle low: ₹{stop_loss:.2f}")

              if c_close < ema9:
                print(f"\n[9 EMA EXIT] Candle close ₹{c_close:.2f} broke below 9 EMA ₹{ema9:.2f}. Executing exit...")
                exit_resp = broker.place_market_order(active_sym, exchange, "SELL", qty, strategy="V1_Equity_Intraday_Engine")
                if exit_resp and exit_resp.get("status") == "success":
                  exit_px = exit_resp["fill_price"] if exit_resp["fill_price"] > 0 else c_close
                  gross = round((exit_px - entry_price) * qty, 2)
                  net = round(gross - charges_per_trade, 2)
                  daily_pnl = round(daily_pnl + net, 2)
                  trades_today += 1
                  ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
                  log_trade([ts_str, active_sym, direction, qty, entry_price, exit_px, stop_loss, "STAGE_2", "9EMA_BREAK", gross, net, daily_pnl])
                  print(f"[EXIT CONFIRMED] 9 EMA break exit: {active_sym} @ ₹{exit_px:.2f} | Net: ₹{net:.2f}")
                  in_trade = False
                  active_sym = None
                  if trades_today >= max_trades or daily_pnl <= max_daily_loss:
                    break
                  continue

            elif direction == "SHORT":
              if len(st["candles"]) >= 2:
                swing_high = max(st["candles"][-1]["high"], st["candles"][-2]["high"])
                if swing_high < stop_loss:
                  stop_loss = round(swing_high, 2)
                  print(f"\n[SWING TRAIL | {sym}] Trailing SL tightened to 2-candle high: ₹{stop_loss:.2f}")

              if c_close > ema9:
                print(f"\n[9 EMA EXIT] Candle close ₹{c_close:.2f} broke above 9 EMA ₹{ema9:.2f}. Executing exit...")
                exit_resp = broker.place_market_order(active_sym, exchange, "BUY", qty, strategy="V1_Equity_Intraday_Engine")
                if exit_resp and exit_resp.get("status") == "success":
                  exit_px = exit_resp["fill_price"] if exit_resp["fill_price"] > 0 else c_close
                  gross = round((entry_price - exit_px) * qty, 2)
                  net = round(gross - charges_per_trade, 2)
                  daily_pnl = round(daily_pnl + net, 2)
                  trades_today += 1
                  ts_str = now.strftime("%Y-%m-%d %H:%M:%S")
                  log_trade([ts_str, active_sym, direction, qty, entry_price, exit_px, stop_loss, "STAGE_2", "9EMA_BREAK", gross, net, daily_pnl])
                  print(f"[EXIT CONFIRMED] 9 EMA break exit: {active_sym} @ ₹{exit_px:.2f} | Net: ₹{net:.2f}")
                  in_trade = False
                  active_sym = None
                  if trades_today >= max_trades or daily_pnl <= max_daily_loss:
                    break
                  continue

          # Hunting Window Entry Signals (configurable via EQUITY_WINDOW_START - EQUITY_WINDOW_END)
          if (
              not in_trade
              and window_start <= now_t < window_end
              and (is_sim_mode or candle_ts_ist.time() >= fb.window_start)
          ):
            if not fb.can_trade() or not feed_health.is_live(sym):
              continue

            q = st["last_quote"]
            if not q or not q.get("valid_depth", False):
              continue

            spread_pct = (q["spread"] / q["ltp"]) * 100.0 if q["ltp"] > 0 else 999.0
            if spread_pct > MAX_SPREAD_PCT:
              continue

            vol_surge = check_volume_surge(st["candles"][:-1], c_volume)

            # LONG Entry Evaluation
            if direction == "LONG":
              if (
                  c_close > st["base_high"]
                  and c_close > st["session_vwap"]
                  and c_close <= (st["base_high"] * CHASE_GUARD_LONG)
                  and vol_surge
              ):
                print(f"\n[LONG SIGNAL DETECTED | {sym}] Breakout above Base High ₹{st['base_high']:.2f} & VWAP ₹{st['session_vwap']:.2f}")
                print(f"  Close: ₹{c_close:.2f} | Vol Surge: {vol_surge} (Candle Vol: {int(c_volume)}) | Spread: {spread_pct:.4f}%")

                entry_action = "BUY"
                pre_sl = max(st["base_low"], c_close * (1.0 - MAX_STRUCTURAL_STOP_PCT))
                pre_risk_share = max(0.50, c_close - pre_sl)
                raw_q = int(max_risk_trade // pre_risk_share)
                notional_q = int(max_notional // c_close)
                trade_qty = max(1, min(raw_q, notional_q))

                print(f"  Sizing: Qty={trade_qty} | Notional=₹{trade_qty * c_close:.2f} | Planned Risk=₹{trade_qty * pre_risk_share:.2f}")
                order_resp = broker.place_market_order(sym, exchange, entry_action, trade_qty, strategy="V1_Equity_Intraday_Engine")

                if order_resp and order_resp.get("status") == "success":
                  in_trade = True
                  active_sym = sym
                  qty = trade_qty
                  entry_price = order_resp["fill_price"] if order_resp["fill_price"] > 0 else c_close
                  initial_sl = max(st["base_low"], entry_price * (1.0 - MAX_STRUCTURAL_STOP_PCT))
                  stop_loss = initial_sl
                  risk_per_share = max(0.50, entry_price - stop_loss)
                  stage = "ENTRY"
                  highest_stage = "ENTRY"
                  highest_price = entry_price
                  stage1_trigger = round(entry_price + (1.5 * risk_per_share), 2)
                  stage2_trigger = round(entry_price + (2.5 * risk_per_share), 2)
                  hard_target = round(entry_price + (4.0 * risk_per_share), 2)
                  cost_buffer_pts = round((charges_per_trade / qty) + 0.05, 2)

                  print(f"[ENTRY CONFIRMED] LONG {qty} {sym} @ ₹{entry_price:.2f}")
                  print(f"  SL: ₹{stop_loss:.2f} (Risk: ₹{risk_per_share:.2f}/sh) | Stage 1 (+1.5R): ₹{stage1_trigger:.2f} | Stage 2 (+2.5R): ₹{stage2_trigger:.2f} | 4R Target: ₹{hard_target:.2f}")
                  break

            # SHORT Entry Evaluation
            elif direction == "SHORT":
              if (
                  c_close < st["base_low"]
                  and c_close < st["session_vwap"]
                  and c_close >= (st["base_low"] * CHASE_GUARD_SHORT)
                  and vol_surge
              ):
                print(f"\n[SHORT SIGNAL DETECTED | {sym}] Breakdown below Base Low ₹{st['base_low']:.2f} & VWAP ₹{st['session_vwap']:.2f}")
                print(f"  Close: ₹{c_close:.2f} | Vol Surge: {vol_surge} (Candle Vol: {int(c_volume)}) | Spread: {spread_pct:.4f}%")

                entry_action = "SELL"
                pre_sl = min(st["base_high"], c_close * (1.0 + MAX_STRUCTURAL_STOP_PCT))
                pre_risk_share = max(0.50, pre_sl - c_close)
                raw_q = int(max_risk_trade // pre_risk_share)
                notional_q = int(max_notional // c_close)
                trade_qty = max(1, min(raw_q, notional_q))

                print(f"  Sizing: Qty={trade_qty} | Notional=₹{trade_qty * c_close:.2f} | Planned Risk=₹{trade_qty * pre_risk_share:.2f}")
                order_resp = broker.place_market_order(sym, exchange, entry_action, trade_qty, strategy="V1_Equity_Intraday_Engine")

                if order_resp and order_resp.get("status") == "success":
                  in_trade = True
                  active_sym = sym
                  qty = trade_qty
                  entry_price = order_resp["fill_price"] if order_resp["fill_price"] > 0 else c_close
                  initial_sl = min(st["base_high"], entry_price * (1.0 + MAX_STRUCTURAL_STOP_PCT))
                  stop_loss = initial_sl
                  risk_per_share = max(0.50, stop_loss - entry_price)
                  stage = "ENTRY"
                  highest_stage = "ENTRY"
                  lowest_price = entry_price
                  stage1_trigger = round(entry_price - (1.5 * risk_per_share), 2)
                  stage2_trigger = round(entry_price - (2.5 * risk_per_share), 2)
                  hard_target = round(entry_price - (4.0 * risk_per_share), 2)
                  cost_buffer_pts = round((charges_per_trade / qty) + 0.05, 2)

                  print(f"[ENTRY CONFIRMED] SHORT {qty} {sym} @ ₹{entry_price:.2f}")
                  print(f"  SL: ₹{stop_loss:.2f} (Risk: ₹{risk_per_share:.2f}/sh) | Stage 1 (+1.5R): ₹{stage1_trigger:.2f} | Stage 2 (+2.5R): ₹{stage2_trigger:.2f} | 4R Target: ₹{hard_target:.2f}")
                  break

      time.sleep(0.05 if config.MODE == "SIMULATION" else 1.5)

  except KeyboardInterrupt:
    print("\n[USER INTERRUPT] Stopping Equity Engine safely...")
    if in_trade and not headless:
      print(f"[CRITICAL WARNING] Active position open in {active_sym} ({direction} {qty} shares).")
      ans = input("Square-off active position now at Market? [y/N]: ").strip().lower()
      if ans == "y":
        exit_action = "SELL" if direction == "LONG" else "BUY"
        broker.place_market_order(active_sym, exchange, exit_action, qty, strategy="V1_Equity_Intraday_Engine")
        print("[EMERGENCY EXIT] Sent square-off order to broker.")
  finally:
    broker.shutdown()
    print(f"\n[ENGINE TERMINATED] Daily realized P&L: ₹{daily_pnl:.2f} ({trades_today}/{max_trades} trades executed).")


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