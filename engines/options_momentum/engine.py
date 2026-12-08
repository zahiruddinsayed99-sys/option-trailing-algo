import csv
import datetime
import json
import math
import os
import sys
import time
from typing import Optional

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from broker_adapter import BrokerAdapter
import config
from engines.common.feed_health import (
    FEED_DEAD,
    FEED_LIVE,
    FeedHealthMachine,
    _verify_protective_exit,
    inspect_broker_exposure,
    reconcile_exit_before_submit,
)
from engines.common.lifecycle import (
    IST,
    EnginePhase,
    EngineSubstate,
    TelemetryWriter,
    now_ist,
    recover_daily_stats_from_telemetry,
)
from engines.options_momentum import screener as strike_screener

LOG_FILE = os.path.join(REPO_ROOT, "v3_paper_trades_log.csv")
ACTIVE_OPTIONS_CONFIG_PATH = os.path.join(
    REPO_ROOT, "logs", "active_options_config.json"
)
V3_TELEMETRY_PATH = getattr(
    config, "V3_TELEMETRY_PATH", os.path.join(REPO_ROOT, "logs", "v3_telemetry.jsonl")
)
OPTIONS_STATE_PATH = os.path.join(REPO_ROOT, "logs", "options_momentum_state.json")
EXPECTED_HEADER = [
    "Timestamp",
    "Symbol",
    "Qty",
    "Entry_Price",
    "Exit_Price",
    "Highest_Price",
    "Highest_Stage",
    "Exit_Reason",
    "Gross_PnL",
    "Net_PnL",
    "Cumulative_Daily_PnL",
]
CANDLE_SEC = 180             # Strict 3-minute wall-clock candles
MAX_QUOTE_FAILURES = 10      # Circuit breaker threshold (~20-30s dead feed)
MIDDAY_VOL_START = datetime.time(11, 0)
MIDDAY_VOL_END = datetime.time(13, 30)
MIDDAY_VOLUME_SURGE_MULT = 0.95


def _parse_hhmm(hhmm_str, default_time):
  """Safely parses 'HH:MM' config strings into datetime.time objects."""
  try:
    h, m = map(int, str(hhmm_str).strip().split(":"))
    return datetime.time(h, m)
  except Exception:
    return default_time


def _is_today_candle(ts_str, today_str):
  """Returns True if candle timestamp belongs to today's trading session."""
  s = str(ts_str or "").strip()
  if not s:
    return False
  if s.startswith(today_str):
    return True
  try:
    today_dmy = datetime.datetime.strptime(today_str, "%Y-%m-%d").strftime("%d-%m-%Y")
    if s.startswith(today_dmy):
      return True
  except Exception:
    pass
  return False


def init_csv():
  """Ensures 11-column schema compliance and loads today's realized P&L/trades on restart."""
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
  for _ in range(3):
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
  """Computes Exponential Moving Average over a sequence of close prices."""
  if not closes:
    return 0.0
  k = 2.0 / (period + 1)
  ema = closes[0]
  for c in closes[1:]:
    ema = (c * k) + (ema * (1.0 - k))
  return ema


def compute_sma(values, period=20):
  """Computes Simple Moving Average over the trailing `period` observations."""
  if not values:
    return 0.0
  window = values[-period:]
  return sum(window) / len(window)


def current_candle_bucket():
  now = datetime.datetime.now()
  return (now.hour * 3600 + now.minute * 60 + now.second) // CANDLE_SEC


def sync_strike_indicators(broker, state, sym, exchange, force_rehydrate=False):
  """Hydrates prior-day + current-day 3m candles for instant VWAP, EMA 9/21, and Vol SMA20."""
  st = state[sym]
  if st.get("hydrated") and not force_rehydrate:
    return

  t0 = time.perf_counter()
  if not hasattr(broker, "fetch_multi_day_history"):
    return
  hist_candles = broker.fetch_multi_day_history(sym, exchange, interval="3m", lookback_days=4)
  if force_rehydrate and not hist_candles:
    return
  today_str = datetime.date.today().strftime("%Y-%m-%d")

  # Drop an in-progress live bucket candle from REST history so it is not double-counted
  if config.MODE != "SIMULATION" and hist_candles:
    last_ts = str(hist_candles[-1].get("timestamp", ""))
    if _is_today_candle(last_ts, today_str):
      try:
        t_part = last_ts.split(" ")[1][:5] if " " in last_ts else last_ts[:5]
        c_t = _parse_hhmm(t_part, None)
        if c_t is not None:
          c_bucket = (c_t.hour * 3600 + c_t.minute * 60) // CANDLE_SEC
          if c_bucket == current_candle_bucket():
            hist_candles = hist_candles[:-1]
      except Exception:
        pass

  sum_pv = 0.0
  sum_vol = 0.0
  for c in hist_candles:
    if _is_today_candle(c.get("timestamp", ""), today_str):
      vol = float(c.get("volume", 0.0) or 0.0)
      typ_px = (c["high"] + c["low"] + c["close"]) / 3.0
      sum_pv += typ_px * vol
      sum_vol += vol

  st["candles"] = list(hist_candles)
  st["sum_pv"] = sum_pv
  st["sum_vol"] = sum_vol
  if sum_vol > 0:
    st["session_vwap"] = round(sum_pv / sum_vol, 2)
  elif hist_candles:
    st["session_vwap"] = round(hist_candles[-1]["close"], 2)
  else:
    st["session_vwap"] = 0.0
  st["hydrated"] = True

  elapsed = time.perf_counter() - t0
  closes = [c["close"] for c in st["candles"]]
  ema9 = compute_ema(closes, period=9)
  ema21 = compute_ema(closes, period=21)
  vol_sma20 = compute_sma([c.get("volume", 0.0) for c in st["candles"]], period=20)
  print(
      f"\n[HYDRATED | {sym}] {len(hist_candles)} 3m candles in {elapsed:.2f}s"
      f" | VWAP: ₹{st['session_vwap']:.2f} | 9 EMA: ₹{ema9:.2f}"
      f" | 21 EMA: ₹{ema21:.2f} | Vol SMA20: {int(vol_sma20)}"
  )


def _stage_to_canonical_substate(stage: str):
  if stage == "INITIAL_SL":
    return EngineSubstate.INITIAL_SL
  if stage == "STAGE1_1.5R_BREAKEVEN":
    return EngineSubstate.BREAKEVEN
  if stage == "STAGE2_PROFIT_TRAIL":
    return EngineSubstate.PROFIT_TRAIL
  return None


def _v3_emit(
    telemetry,
    *,
    state: EnginePhase,
    event: str,
    substate=None,
    symbol=None,
    direction=None,
    daily_pnl: float = 0.0,
    reject_reason=None,
    pnl_net: float = 0.0,
    extra=None,
):
  if telemetry is None:
    return
  telemetry.emit(
      state=state,
      substate=substate,
      event=event,
      symbol=symbol,
      direction=direction,
      daily_pnl=daily_pnl,
      reject_reason=reject_reason,
      pnl_net=pnl_net,
      extra=extra,
  )


def evaluate_midday_direction_reassessment(
    *,
    now_t: datetime.time,
    current_direction: str,
    spot_candles,
    enabled: bool = False,
    displacement_pct: float = 0.0005,
):
  """
  Optional 10:00 / 11:30 IST spot-MSS direction reassessment (CE <-> PE).
  Disabled by default behind config.OPTIONS_ENABLE_MIDDAY_REASSESSMENT=False.
  Returns (target_direction, changed, reason).
  """
  curr_dir = (current_direction or "PE").strip().upper()
  if not enabled:
    return curr_dir, False, "disabled_by_default"
  if now_t < datetime.time(10, 0):
    return curr_dir, False, "before_1000_checkpoint"
  if not spot_candles or len(spot_candles) < 4:
    return curr_dir, False, "insufficient_spot_candles"

  prior = spot_candles[:-1]
  last_close = float(spot_candles[-1].get("close", 0.0) or 0.0)
  prev_close = float(spot_candles[-2].get("close", 0.0) or 0.0)
  swing_high = max(float(c.get("high", 0.0) or 0.0) for c in prior)
  swing_low = min(float(c.get("low", 0.0) or 0.0) for c in prior)

  bullish_mss = swing_high > 0.0 and (
      last_close >= swing_high * (1.0 + displacement_pct)
      or (last_close > swing_high and prev_close > swing_high)
  )
  bearish_mss = swing_low > 0.0 and (
      last_close <= swing_low * (1.0 - displacement_pct)
      or (last_close < swing_low and prev_close < swing_low)
  )

  if bullish_mss and not bearish_mss:
    target = "CE"
    return target, (target != curr_dir), "bullish_mss"
  if bearish_mss and not bullish_mss:
    target = "PE"
    return target, (target != curr_dir), "bearish_mss"
  return curr_dir, False, "no_mss_break"


def save_options_state(payload: dict, path: str = OPTIONS_STATE_PATH) -> None:
  """Atomically persists active Options Momentum state to disk for crash/disconnect recovery."""
  parent = os.path.dirname(path)
  if parent:
    os.makedirs(parent, exist_ok=True)
  tmp = f"{path}.{os.getpid()}.tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
  os.replace(tmp, path)


def load_options_state(today_date: datetime.date, path: str = OPTIONS_STATE_PATH) -> Optional[dict]:
  if not path or not os.path.isfile(path):
    return None
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
    if isinstance(data, dict) and data.get("date") == today_date.strftime("%Y-%m-%d"):
      return data
  except Exception:
    pass
  return None


def reconcile_options_broker_state(
    broker,
    strikes,
    exchange: str,
    in_trade: bool = False,
    active_sym: str = "",
    qty: int = 0,
    saved_state: Optional[dict] = None,
) -> dict:
  """
  Reconciles broker positionbook & orderbook at startup or post-outage recovery.
  Always returns entry_blocked=True if broker API fails or unresolved/orphan exposure exists.
  """
  if getattr(broker, "mode", "").upper() == "SIMULATION":
    return {
        "status": "OK",
        "entry_blocked": False,
        "in_trade": in_trade,
        "active_sym": active_sym,
        "qty": qty,
        "adopted_orphan": None,
        "open_orders": [],
    }

  pos_status, _, _, all_positions = inspect_broker_exposure(broker)
  try:
    orders = broker.get_orderbook() if hasattr(broker, "get_orderbook") else None
  except Exception:
    orders = None

  if pos_status == "API_ERROR" or not isinstance(orders, list):
    return {
        "status": "API_ERROR",
        "entry_blocked": True,
        "in_trade": in_trade or bool((saved_state or {}).get("in_trade")),
        "active_sym": active_sym or (saved_state or {}).get("active_sym", ""),
        "qty": qty or int((saved_state or {}).get("qty", 0) or 0),
        "adopted_orphan": None,
        "open_orders": [],
    }

  strike_set = {str(s).strip().upper() for s in (strikes or []) if s}
  if active_sym:
    strike_set.add(str(active_sym).strip().upper())

  matching_positions = []
  for p in (all_positions or []):
    if not isinstance(p, dict):
      continue
    p_sym = str(p.get("symbol") or "").strip().upper()
    p_exch = str(p.get("exchange") or exchange).strip().upper()
    p_qty = int(float(p.get("quantity") or p.get("netqty") or p.get("net_quantity") or 0))
    if p_qty != 0 and p_exch == str(exchange).strip().upper() and (p_sym in strike_set or p_sym == str(active_sym).upper()):
      matching_positions.append({
          "symbol": p_sym,
          "quantity": p_qty,
          "average_price": float(p.get("average_price") or p.get("avg_price") or 0.0),
      })

  open_orders = [
      o for o in orders
      if isinstance(o, dict)
      and str(o.get("symbol") or "").strip().upper() in strike_set
      and str(o.get("order_status") or "").strip().lower() in ("open", "pending", "partial", "trigger pending")
  ]

  if len(matching_positions) > 1 or open_orders:
    adopted = matching_positions[0] if matching_positions else None
    return {
        "status": "UNRESOLVED_BROKER_STATE",
        "entry_blocked": True,
        "in_trade": bool(matching_positions),
        "active_sym": (adopted["symbol"] if adopted else active_sym),
        "qty": (abs(adopted["quantity"]) if adopted else qty),
        "adopted_orphan": adopted,
        "open_orders": open_orders,
    }

  if len(matching_positions) == 1:
    mp = matching_positions[0]
    return {
        "status": "OPEN_POSITION",
        "entry_blocked": True,
        "in_trade": True,
        "active_sym": mp["symbol"],
        "qty": abs(mp["quantity"]),
        "adopted_orphan": mp if not in_trade else None,
        "open_orders": open_orders,
    }

  return {
      "status": "FLAT",
      "entry_blocked": False,
      "in_trade": False,
      "active_sym": active_sym,
      "qty": qty,
      "adopted_orphan": None,
      "open_orders": [],
  }


def _execute_exit(
    broker,
    active_sym,
    exchange,
    qty,
    entry_price,
    highest_price,
    stage,
    exit_reason,
    fallback_px,
    charges_per_trade,
    daily_pnl,
    trades_today,
    now,
    telemetry=None,
    direction=None,
):
  """Reconciles broker books, places exit order safely, verifies protective exit, and returns (success, new_daily_pnl, new_trades_today)."""
  rec = reconcile_exit_before_submit(broker, active_sym, exchange, "SELL", qty)
  decision = rec["decision"]
  if decision == "API_ERROR":
    _v3_emit(
        telemetry,
        state=EnginePhase.IN_POSITION,
        substate=_stage_to_canonical_substate(stage),
        event="EXIT_RECONCILE_DEFERRED",
        symbol=active_sym,
        direction=direction,
        daily_pnl=daily_pnl,
        reject_reason="broker_api_unavailable",
    )
    return False, daily_pnl, trades_today

  if decision == "WAIT_OPEN_EXIT":
    oid_open = (rec.get("open_exit_order") or {}).get("orderid", "OPEN")
    _v3_emit(
        telemetry,
        state=EnginePhase.IN_POSITION,
        substate=_stage_to_canonical_substate(stage),
        event="EXIT_VERIFICATION_PENDING",
        symbol=active_sym,
        direction=direction,
        daily_pnl=daily_pnl,
        reject_reason=f"existing_open_exit_order:{oid_open}",
    )
    return False, daily_pnl, trades_today

  if decision == "ALREADY_FLAT":
    exit_px = rec["filled_avg_price"] if rec["filled_avg_price"] > 0 else fallback_px
    eff_qty = int(qty)
    exit_resp = {"status": "success", "fill_price": exit_px}
  else:
    eff_action = rec["effective_action"]
    eff_qty = int(rec["effective_qty"] or qty)
    try:
      exit_resp = broker.place_market_order(active_sym, exchange, eff_action, eff_qty)
    except Exception:
      exit_resp = None
    if not exit_resp or exit_resp.get("status") != "success":
      _v3_emit(
          telemetry,
          state=EnginePhase.IN_POSITION,
          substate=_stage_to_canonical_substate(stage),
          event="EXIT_SUBMISSION_UNKNOWN",
          symbol=active_sym,
          direction=direction,
          daily_pnl=daily_pnl,
          reject_reason="exit_order_response_missing_or_rejected",
      )
      return False, daily_pnl, trades_today

    can_verify = (
        getattr(broker, "mode", "").upper() == "SIMULATION"
        or getattr(broker, "client", None) is not None
        or (hasattr(broker, "get_orderbook") and hasattr(broker, "get_positions"))
    )
    if can_verify:
      try:
        ok_verified, verify_msg = _verify_protective_exit(
            broker, active_sym, exchange, exit_resp, strategy="V3_Momentum_Engine"
        )
      except Exception as exc:
        ok_verified, verify_msg = False, f"verify_exception:{exc}"
      if not ok_verified:
        print(f"\n[EXIT VERIFY PENDING | {active_sym}] {verify_msg}")
        _v3_emit(
            telemetry,
            state=EnginePhase.IN_POSITION,
            substate=_stage_to_canonical_substate(stage),
            event="EXIT_VERIFICATION_PENDING",
            symbol=active_sym,
            direction=direction,
            daily_pnl=daily_pnl,
            reject_reason=verify_msg,
        )
        return False, daily_pnl, trades_today
    exit_px = exit_resp["fill_price"] if exit_resp.get("fill_price", 0) > 0 else fallback_px

  gross = round((exit_px - entry_price) * eff_qty, 2)
  net = round(gross - charges_per_trade, 2)
  new_daily_pnl = round(daily_pnl + net, 2)
  new_trades_today = trades_today + 1
  print(
      f"\n[EXIT EXECUTED] {active_sym} @ ₹{exit_px:.2f} | Reason: {exit_reason}"
      f" | Net P&L: ₹{net:.2f} | Daily P&L: ₹{new_daily_pnl:.2f} | Trades: {new_trades_today}"
  )
  _v3_emit(
      telemetry,
      state=EnginePhase.HUNTING_SETUP,
      event="POSITION_CLOSED",
      symbol=active_sym,
      direction=direction,
      daily_pnl=new_daily_pnl,
      pnl_net=net,
      extra={
          "reason": exit_reason,
          "entry": round(entry_price, 2),
          "exit": round(exit_px, 2),
          "qty": eff_qty,
          "gross_pnl": gross,
          "charges": charges_per_trade,
      },
  )
  log_trade([
      now.strftime("%Y-%m-%d %H:%M:%S"),
      active_sym,
      eff_qty,
      round(entry_price, 2),
      round(exit_px, 2),
      round(highest_price, 2),
      stage,
      exit_reason,
      gross,
      net,
      new_daily_pnl,
  ])
  return True, new_daily_pnl, new_trades_today


def resolve_latest_valid_ltp(broker, sym, exchange, cached_quote=None):
  """Resolves a fresh, non-stale valid LTP (>0 and finite) immediately before order entry."""
  q = None
  try:
    q = broker.get_quote(sym, exchange, advance_sim=False, for_order_entry=True)
  except TypeError:
    try:
      q = broker.get_quote(sym, exchange)
    except Exception:
      q = None
  except Exception:
    q = None

  candidate_q = q if isinstance(q, dict) else cached_quote
  if not isinstance(candidate_q, dict) or candidate_q.get("stale_cache"):
    return None

  raw_ltp = candidate_q.get("ltp")
  if isinstance(raw_ltp, bool) or raw_ltp is None:
    return None
  try:
    ltp = float(raw_ltp)
  except (TypeError, ValueError):
    return None
  if math.isnan(ltp) or math.isinf(ltp) or ltp <= 0.0:
    return None
  return ltp


def validate_order_capital_band(latest_valid_ltp, qty, min_cap=4000.0, max_cap=5500.0):
  """Validates `latest_valid_ltp * qty` against `[min_cap, max_cap]` right before order entry."""
  if latest_valid_ltp is None or math.isnan(latest_valid_ltp) or math.isinf(latest_valid_ltp) or latest_valid_ltp <= 0.0:
    return False, 0.0, "Invalid/missing LTP"
  if qty is None or int(qty) <= 0:
    return False, 0.0, f"Invalid qty ({qty})"

  capital_required = round(float(latest_valid_ltp) * int(qty), 2)
  if capital_required < float(min_cap) or capital_required > float(max_cap):
    return (
        False,
        capital_required,
        f"Capital ₹{capital_required:.2f} (LTP ₹{float(latest_valid_ltp):.2f} * Qty {int(qty)}) outside [₹{float(min_cap):.0f}, ₹{float(max_cap):.0f}]",
    )
  return True, capital_required, "OK"


def get_required_volume_multiplier(now_t: datetime.time, morning_mult: float = 1.3, midday_mult: float = MIDDAY_VOLUME_SURGE_MULT) -> float:
  """Returns 1.3x Vol SMA20 during Morning (09:30-11:00 IST) and 0.95x during Midday (11:00-13:30 IST)."""
  if MIDDAY_VOL_START <= now_t <= MIDDAY_VOL_END:
    return float(midday_mult)
  return float(morning_mult)


def evaluate_confluence_conditions(
    c_open: float,
    c_close: float,
    session_vwap: float,
    ema9: float,
    ema21: float,
    closes_count: int,
    c_volume: float,
    vol_sma20: float,
    now_t: datetime.time,
    morning_vol_mult: float = 1.3,
    midday_vol_mult: float = MIDDAY_VOLUME_SURGE_MULT,
    max_ema_ext_pct: float = 0.08,
) -> dict:
  """Evaluates strike-chart VWAP, 9/21 EMA, Close > Open, extension, and session-calibrated Vol SMA20."""
  eff_vol_mult = get_required_volume_multiplier(
      now_t, morning_mult=morning_vol_mult, midday_mult=midday_vol_mult
  )
  cond_vwap = session_vwap > 0 and c_close > session_vwap
  cond_ema = closes_count >= 21 and ema9 > ema21 and c_close > ema9
  cond_bullish = c_close > c_open
  cond_vol = vol_sma20 > 0 and c_volume >= (eff_vol_mult * vol_sma20)
  cond_ext = ema9 > 0 and c_close <= (ema9 * (1.0 + max_ema_ext_pct))
  cond_non_depth = cond_vwap and cond_ema and cond_bullish and cond_vol and cond_ext
  return {
      "cond_vwap": cond_vwap,
      "cond_ema": cond_ema,
      "cond_bullish": cond_bullish,
      "cond_vol": cond_vol,
      "cond_ext": cond_ext,
      "cond_non_depth": cond_non_depth,
      "eff_vol_mult": eff_vol_mult,
  }


def evaluate_option_spread_and_depth(
    broker,
    sym: str,
    exchange: str,
    cached_quote,
    *,
    allow_no_depth_fallback: bool = True,
    fetch_depth_on_miss: bool = True,
):
  """
  Validates option bid/ask spread when L2 depth is present (`spread <= 0.5% of ltp`),
  attempts a single bounded on-demand depth/quote fetch on miss, and handles LTP-only
  feeds cleanly when `allow_no_depth_fallback=True` without disabling wide-spread checks.
  Returns (cond_spread, updated_quote, spread_status, reject_reason).
  """
  q_now = cached_quote
  valid_depth = bool(q_now and q_now.get("valid_depth", False))
  ltp_now = float(q_now.get("ltp", 0.0) or 0.0) if isinstance(q_now, dict) else 0.0
  spread_now = float(q_now.get("spread", 999.0) or 999.0) if isinstance(q_now, dict) else 999.0

  if not valid_depth and fetch_depth_on_miss and broker is not None:
    is_limited = getattr(broker, "is_rate_limited", None)
    if not (callable(is_limited) and is_limited()) and hasattr(broker, "fetch_on_demand_depth"):
      depth_q = broker.fetch_on_demand_depth(sym, exchange)
      if isinstance(depth_q, dict) and float(depth_q.get("ltp", 0.0) or 0.0) > 0.0:
        q_now = depth_q
        valid_depth = bool(depth_q.get("valid_depth", False))
        ltp_now = float(depth_q.get("ltp", 0.0) or 0.0)
        spread_now = float(depth_q.get("spread", 999.0) or 999.0)

  if valid_depth and ltp_now > 0.0:
    spread_pct = (spread_now / ltp_now) * 100.0
    sp_disp = f"{spread_pct:.2f}%"
    if spread_now <= (ltp_now * 0.005):
      return True, q_now, sp_disp, None
    return False, q_now, sp_disp, "SPREAD_TOO_WIDE"

  if ltp_now > 0.0:
    if allow_no_depth_fallback:
      return True, q_now, "NO_DEPTH_LTP_ONLY", None
    return False, q_now, "NO_DEPTH", "NO_DEPTH"

  return False, q_now, "NO_QUOTE", "NO_QUOTE"


def evaluate_and_emit_candidate_telemetry(
    telemetry,
    *,
    symbol: str,
    direction: str,
    c_open: float,
    c_close: float,
    session_vwap: float,
    ema9: float,
    ema21: float,
    c_volume: float,
    vol_sma20: float,
    conf: dict,
    cond_spread: bool,
    spread_status: str,
    spread_reason=None,
    daily_pnl: float = 0.0,
) -> list:
  """Builds canonical rejection reasons and emits CANDIDATE_EVALUATED (+ CANDIDATE_REJECTED if rejected)."""
  ext_pct = ((c_close - ema9) / ema9) * 100.0 if ema9 > 0 else 0.0
  vol_ratio = (c_volume / vol_sma20) if vol_sma20 > 0 else 0.0
  reasons = []
  if not conf.get("cond_vwap", False):
    reasons.append("BELOW_OR_AT_VWAP")
  if not conf.get("cond_ema", False):
    reasons.append("EMA_NOT_BULLISH")
  if not conf.get("cond_bullish", False):
    reasons.append("BEARISH_OR_DOJI_CANDLE")
  if not conf.get("cond_vol", False):
    reasons.append("VOL_BELOW_THRESHOLD")
  if not conf.get("cond_ext", False):
    reasons.append("EMA_EXTENSION_EXCEEDED")
  if not cond_spread:
    reasons.append(spread_reason or "SPREAD_OR_DEPTH_INVALID")

  qualified = len(reasons) == 0
  payload = {
      "close": round(float(c_close), 2),
      "open": round(float(c_open), 2),
      "vwap": round(float(session_vwap), 2),
      "ema9": round(float(ema9), 2),
      "ema21": round(float(ema21), 2),
      "ext_pct": round(ext_pct, 2),
      "vol_ratio": round(vol_ratio, 2),
      "spread_status": spread_status,
      "qualified": qualified,
      "reasons": reasons,
  }
  _v3_emit(
      telemetry,
      state=EnginePhase.HUNTING_SETUP,
      event="CANDIDATE_EVALUATED",
      symbol=symbol,
      direction=direction,
      daily_pnl=daily_pnl,
      extra=payload,
  )
  if not qualified:
    reason_str = ",".join(reasons)
    _v3_emit(
        telemetry,
        state=EnginePhase.HUNTING_SETUP,
        event="CANDIDATE_REJECTED",
        symbol=symbol,
        direction=direction,
        daily_pnl=daily_pnl,
        reject_reason=reason_str,
        extra={
            "reason": reason_str,
            "close": payload["close"],
            "vwap": payload["vwap"],
            "ext_pct": payload["ext_pct"],
            "vol_ratio": payload["vol_ratio"],
            "spread_status": spread_status,
        },
    )
  return reasons


def compute_initial_sl(entry_price, candles, ema21=0.0, max_sl_pct=0.25):
  """Computes structural initial SL (min of last-3 lows / 21 EMA - 0.50) capped at max_sl_pct."""
  entry_px = float(entry_price)
  pct_cap_sl = round(entry_px * (1.0 - float(max_sl_pct)), 2)
  if candles:
    recent_3_low = min(float(c["low"]) for c in candles[-3:])
    base_ref = min(recent_3_low, float(ema21)) if float(ema21 or 0.0) > 0.0 else recent_3_low
    structural_sl = round(base_ref - 0.50, 2)
  else:
    structural_sl = pct_cap_sl

  initial_sl = max(structural_sl, pct_cap_sl)
  if initial_sl >= entry_px:
    initial_sl = pct_cap_sl
  return initial_sl, structural_sl, pct_cap_sl


class OptionsRiskHeadroomGuard:
  """Pre-trade daily loss headroom guard tracking realized loss, open position risk, and pending orders."""

  def __init__(self, daily_loss_cap: float = 1200.0):
    self.daily_loss_cap = abs(float(daily_loss_cap))
    self.open_risk_by_symbol = {}
    self.pending_risk_by_token = {}
    self._seq = 0

  @staticmethod
  def estimate_slippage(cached_quote, qty: int, explicit_slippage=None) -> float:
    if explicit_slippage is not None:
      return round(max(0.0, float(explicit_slippage)), 2)
    if isinstance(cached_quote, dict) and cached_quote.get("valid_depth"):
      spread = float(cached_quote.get("spread", 0.0) or 0.0)
      if spread > 0.0 and spread < 900.0:
        return round((spread * 0.5) * int(qty), 2)
    return 0.0

  @staticmethod
  def compute_planned_1r_risk(
      entry_est: float,
      initial_sl: float,
      qty: int,
      charges_per_trade: float = 55.0,
      estimated_slippage: float = 0.0,
  ) -> float:
    risk_pts = max(0.50, round(float(entry_est) - float(initial_sl), 2))
    return round((risk_pts * int(qty)) + float(charges_per_trade) + float(estimated_slippage), 2)

  def remaining_headroom(self, daily_pnl: float) -> float:
    realized_loss = max(0.0, -float(daily_pnl))
    open_risk = sum(self.open_risk_by_symbol.values())
    pending_risk = sum(self.pending_risk_by_token.values())
    return round(self.daily_loss_cap - realized_loss - open_risk - pending_risk, 2)

  def check_and_reserve(self, symbol: str, daily_pnl: float, planned_risk: float):
    rem = self.remaining_headroom(daily_pnl)
    if rem < float(planned_risk):
      return False, rem, None
    self._seq += 1
    token = f"PEND-{symbol}-{self._seq}"
    self.pending_risk_by_token[token] = round(float(planned_risk), 2)
    return True, rem, token

  def release_pending(self, token: str) -> None:
    if token:
      self.pending_risk_by_token.pop(token, None)

  def commit_open_position(self, token: str, symbol: str, actual_risk: float) -> None:
    self.release_pending(token)
    self.open_risk_by_symbol[symbol] = round(float(actual_risk), 2)

  def release_open_position(self, symbol: str) -> None:
    self.open_risk_by_symbol.pop(symbol, None)


def execute_validated_entry(
    broker,
    sym,
    exchange,
    qty,
    cached_quote=None,
    min_cap=4000.0,
    max_cap=5500.0,
    risk_guard=None,
    daily_pnl=0.0,
    candles=None,
    ema21=0.0,
    max_sl_pct=0.25,
    charges_per_trade=55.0,
    estimated_slippage=None,
    entry_blocked: bool = False,
    telemetry=None,
    direction=None,
):
  """
  Final order-trigger execution guard:
    1. Enforces pre-entry reconciliation block & broker exposure check (zero duplicate BUY).
    2. Re-validates latest valid LTP and capital band ([4000, 5500]) immediately before entry.
    3. Checks Remaining Headroom >= Planned Full 1R Risk, reserving pending-order risk across
       order submission and reconciling broker books if submission response is lost/ambiguous.
  """
  def _emit_gate_reject(reason_code: str, ltp_val=None):
    _v3_emit(
        telemetry,
        state=EnginePhase.PRE_TRADE_GATE,
        event="CANDIDATE_REJECTED",
        symbol=sym,
        direction=direction,
        daily_pnl=daily_pnl,
        reject_reason=reason_code,
        extra={"reason": reason_code, "ltp": ltp_val},
    )

  if entry_blocked:
    print(f"[RECONCILE BLOCK | {sym}] Entries blocked due to unresolved broker state / outage reconciliation.")
    _emit_gate_reject("RECONCILIATION_BLOCKED")
    return None, None

  latest_valid_ltp = resolve_latest_valid_ltp(broker, sym, exchange, cached_quote=cached_quote)
  if latest_valid_ltp is None:
    print(f"[CAPITAL BAND REJECT | {sym}] Missing or stale LTP at final order trigger — skipping entry.")
    _emit_gate_reject("MISSING_OR_STALE_LTP")
    return None, None

  ok_band, _, band_reason = validate_order_capital_band(
      latest_valid_ltp, qty, min_cap=min_cap, max_cap=max_cap
  )
  if not ok_band:
    print(f"[CAPITAL BAND REJECT | {sym}] {band_reason} — skipping entry (no strike substitution).")
    _emit_gate_reject("CAPITAL_BAND_OUT_OF_RANGE", latest_valid_ltp)
    return None, latest_valid_ltp

  if (
      getattr(broker, "mode", "").upper() != "SIMULATION"
      and hasattr(broker, "get_positions")
      and hasattr(broker, "get_orderbook")
  ):
    pos_st, signed_q, _, _ = inspect_broker_exposure(broker, symbol=sym, exchange=exchange)
    if pos_st == "API_ERROR":
      print(f"[API BLOCK | {sym}] Broker positionbook unavailable — skipping entry.")
      if risk_guard is not None:
        risk_guard.entry_reconciliation_blocked = True
      _emit_gate_reject("API_POSITIONBOOK_ERROR", latest_valid_ltp)
      return None, latest_valid_ltp
    if pos_st == "OPEN" or signed_q != 0:
      print(f"[DUPLICATE ENTRY GUARD | {sym}] Broker already holds qty={signed_q} — skipping BUY.")
      if risk_guard is not None:
        risk_guard.entry_reconciliation_blocked = True
      _emit_gate_reject("DUPLICATE_OPEN_POSITION", latest_valid_ltp)
      return None, latest_valid_ltp
    try:
      ob = broker.get_orderbook()
    except Exception:
      ob = None
    if not isinstance(ob, list):
      print(f"[API BLOCK | {sym}] Broker orderbook unavailable — skipping entry.")
      if risk_guard is not None:
        risk_guard.entry_reconciliation_blocked = True
      _emit_gate_reject("API_ORDERBOOK_ERROR", latest_valid_ltp)
      return None, latest_valid_ltp
    for o in ob:
      if (
          isinstance(o, dict)
          and str(o.get("symbol") or "").strip().upper() == sym.upper()
          and str(o.get("action") or "").strip().upper() == "BUY"
          and str(o.get("order_status") or "").strip().lower() in ("open", "pending", "partial", "trigger pending")
      ):
        print(f"[DUPLICATE ENTRY GUARD | {sym}] Open BUY order {o.get('orderid')} already exists — skipping BUY.")
        if risk_guard is not None:
          risk_guard.entry_reconciliation_blocked = True
        _emit_gate_reject("DUPLICATE_OPEN_ORDER", latest_valid_ltp)
        return None, latest_valid_ltp

  reserve_token = None
  if risk_guard is not None:
    planned_sl, _, _ = compute_initial_sl(
        latest_valid_ltp, candles or [], ema21=ema21, max_sl_pct=max_sl_pct
    )
    est_slip = risk_guard.estimate_slippage(cached_quote, qty, explicit_slippage=estimated_slippage)
    planned_1r = risk_guard.compute_planned_1r_risk(
        latest_valid_ltp,
        planned_sl,
        qty,
        charges_per_trade=charges_per_trade,
        estimated_slippage=est_slip,
    )
    ok_risk, rem_headroom, reserve_token = risk_guard.check_and_reserve(sym, daily_pnl, planned_1r)
    if not ok_risk:
      print(
          f"[RISK HEADROOM REJECT | {sym}] Remaining headroom ₹{rem_headroom:.2f} "
          f"< Planned 1R risk ₹{planned_1r:.2f} (SL ₹{planned_sl:.2f}, "
          f"Charges+Slip ₹{charges_per_trade + est_slip:.2f}) — skipping entry."
      )
      _emit_gate_reject("DAILY_HEADROOM_INSUFFICIENT", latest_valid_ltp)
      return None, latest_valid_ltp

  submit_exc = None
  try:
    order_resp = broker.place_market_order(sym, exchange, "BUY", qty, ltp=latest_valid_ltp)
  except Exception as exc:
    order_resp = None
    submit_exc = exc

  if not order_resp or order_resp.get("status") != "success":
    if (
        getattr(broker, "mode", "").upper() != "SIMULATION"
        and hasattr(broker, "get_positions")
        and hasattr(broker, "get_orderbook")
    ):
      # Reconcile broker books in case network response dropped after broker acceptance
      pos_st, signed_q, avg_px, _ = inspect_broker_exposure(broker, symbol=sym, exchange=exchange)
      if pos_st == "OPEN" and signed_q != 0:
        eff_px = avg_px if avg_px > 0.0 else latest_valid_ltp
        if risk_guard is not None and reserve_token is not None:
          actual_sl, _, _ = compute_initial_sl(eff_px, candles or [], ema21=ema21, max_sl_pct=max_sl_pct)
          est_slip = risk_guard.estimate_slippage(cached_quote, qty, explicit_slippage=estimated_slippage)
          actual_1r = risk_guard.compute_planned_1r_risk(
              eff_px, actual_sl, abs(signed_q), charges_per_trade=charges_per_trade, estimated_slippage=est_slip
          )
          risk_guard.commit_open_position(reserve_token, sym, actual_1r)
        return {
            "status": "success",
            "orderid": "RECONCILED_BUY",
            "fill_price": eff_px,
            "qty": abs(signed_q),
            "reconciled": True,
        }, latest_valid_ltp
      if pos_st == "API_ERROR":
        # Preserve pending risk reservation & block entries until reconciled
        if risk_guard is not None:
          risk_guard.entry_reconciliation_blocked = True
        return None, latest_valid_ltp
    if risk_guard is not None and reserve_token is not None:
      risk_guard.release_pending(reserve_token)
    if submit_exc is not None:
      raise submit_exc
    return order_resp, latest_valid_ltp

  if risk_guard is not None and reserve_token is not None:
    fill_px = float(order_resp.get("fill_price") or 0.0)
    effective_entry = fill_px if fill_px > 0.0 else latest_valid_ltp
    actual_sl, _, _ = compute_initial_sl(
        effective_entry, candles or [], ema21=ema21, max_sl_pct=max_sl_pct
    )
    est_slip = risk_guard.estimate_slippage(cached_quote, qty, explicit_slippage=estimated_slippage)
    actual_1r = risk_guard.compute_planned_1r_risk(
        effective_entry,
        actual_sl,
        qty,
        charges_per_trade=charges_per_trade,
        estimated_slippage=est_slip,
    )
    risk_guard.commit_open_position(reserve_token, sym, actual_1r)

  return order_resp, latest_valid_ltp


def load_active_options_config(path=None):
  """Loads screener-persisted options rotation config if present and valid."""
  target_path = path or ACTIVE_OPTIONS_CONFIG_PATH
  if not os.path.isfile(target_path):
    return None
  try:
    with open(target_path, "r", encoding="utf-8") as f:
      data = json.load(f)
    if not isinstance(data, dict):
      return None
    strikes = data.get("candidate_strikes")
    if not isinstance(strikes, list) or not strikes:
      return None
    clean_strikes = [str(s).strip().upper() for s in strikes if str(s).strip()]
    if not clean_strikes:
      return None
    exchange = str(data.get("exchange", "")).strip().upper()
    if exchange not in ("BFO", "NFO"):
      exchange = "BFO" if clean_strikes[0].startswith("SENSEX") else "NFO"
    index_name = str(data.get("index") or data.get("underlying") or "").strip().upper()
    if index_name not in ("SENSEX", "NIFTY"):
      index_name = "SENSEX" if exchange == "BFO" else "NIFTY"
    lot_size = int(data.get("lot_size") or data.get("qty") or (20 if exchange == "BFO" else 65))
    if lot_size <= 0:
      lot_size = 20 if exchange == "BFO" else 65
    return {
        "date": data.get("date"),
        "index": index_name,
        "exchange": exchange,
        "lot_size": lot_size,
        "candidate_strikes": clean_strikes,
    }
  except Exception as e:
    print(f"[CONFIG WARNING] Failed to load {target_path}: {e}")
    return None


def run_v3_engine(auto_mode=False):
  daily_pnl, trades_today = init_csv()
  broker = BrokerAdapter()
  mode_tag = (
      "SIMULATION"
      if config.MODE == "SIMULATION"
      else (
          "PAPER"
          if (getattr(broker, "is_analyze_or_paper_mode", None) and broker.is_analyze_or_paper_mode(strategy="V3_Momentum_Engine"))
          else "LIVE"
      )
  )
  telemetry = TelemetryWriter(log_path=V3_TELEMETRY_PATH, engine="options_momentum", mode=mode_tag)
  tel_pnl, tel_trades = recover_daily_stats_from_telemetry(
      V3_TELEMETRY_PATH, now_ist().date(), engine="options_momentum", allowed_modes=(mode_tag,)
  )
  if tel_trades > trades_today:
    daily_pnl = tel_pnl
    trades_today = tel_trades

  active_cfg = load_active_options_config()
  if active_cfg:
    default_list = active_cfg["candidate_strikes"]
    default_exchange = active_cfg["exchange"]
    default_qty = active_cfg["lot_size"]
    default_underlying = active_cfg["index"]
    print(
        f"[ACTIVE OPTIONS CONFIG] Loaded {default_underlying} ({default_exchange}, Qty: {default_qty}) "
        f"from {ACTIVE_OPTIONS_CONFIG_PATH}"
    )
  else:
    default_list = getattr(config, "CANDIDATE_STRIKES", [config.SYMBOL])
    default_exchange = config.EXCHANGE
    default_qty = int(config.QTY)
    default_underlying = getattr(config, "UNDERLYING", "SENSEX" if default_exchange == "BFO" else "NIFTY")

  default_str = ",".join(default_list)
  is_auto = auto_mode or ("--auto" in sys.argv) or ("--sim" in sys.argv) or getattr(config, "AUTO_START", False)

  print("\n=== V4.0 CONFLUENCE MULTI-STRIKE MOMENTUM ENGINE SETUP ===")
  if is_auto:
    strikes = list(default_list)
    exchange = default_exchange
    qty = int(default_qty)
    underlying = default_underlying
    print(f"[AUTO MODE] Underlying: {underlying} | Exchange: {exchange} | Qty: {qty} | Strikes: {strikes}")
  else:
    sym_in = input(f"Candidate Strikes [{default_str}]: ").strip().upper()
    strikes = [s.strip() for s in sym_in.split(",") if s.strip()] if sym_in else list(default_list)

    exch_in = input(f"Exchange [{default_exchange}]: ").strip().upper()
    exchange = exch_in if exch_in else default_exchange

    qty_in = input(f"Quantity [{default_qty}]: ").strip()
    qty = int(qty_in) if qty_in else int(default_qty)
    underlying = "SENSEX" if exchange == "BFO" else ("NIFTY" if exchange == "NFO" else default_underlying)

  # Dynamic capital-normalized premium band & percentage-based SL / confluence guardrails
  min_cap = getattr(config, "MIN_CAPITAL_PER_LOT", 4000.0)
  max_cap = getattr(config, "MAX_CAPITAL_PER_LOT", 5500.0)
  min_prem = round(min_cap / qty, 2)
  max_prem = round(max_cap / qty, 2)
  max_sl_pct = getattr(config, "MAX_SL_PCT", 0.25)
  max_ema_ext_pct = getattr(config, "MAX_EMA_EXTENSION_PCT", 0.08)
  vol_surge_mult = getattr(config, "VOLUME_SURGE_MULT", 1.3)
  charges_per_trade = getattr(config, "ESTIMATED_CHARGES_PER_TRADE", 55.0)

  # Configurable Session Time Windows (IST)
  if config.MODE == "SIMULATION":
    observe_start = datetime.time(0, 0)
    window_start = datetime.time(0, 0)
    window_end = datetime.time(23, 59)
    eod_exit_time = datetime.time(23, 59)
  else:
    observe_start = _parse_hhmm(getattr(config, "OPTIONS_OBSERVE_START", "09:15"), datetime.time(9, 15))
    window_start = _parse_hhmm(getattr(config, "OPTIONS_WINDOW_START", "09:30"), datetime.time(9, 30))
    window_end = _parse_hhmm(getattr(config, "OPTIONS_WINDOW_END", "13:30"), datetime.time(13, 30))
    eod_exit_time = _parse_hhmm(getattr(config, "OPTIONS_EOD_EXIT", "15:15"), datetime.time(15, 15))

  state = {
      s: {
          "ticks": [],
          "candles": [],
          "sum_pv": 0.0,
          "sum_vol": 0.0,
          "session_vwap": 0.0,
          "candle_start_vol": None,
          "hydrated": False,
          "last_quote": None,
      }
      for s in strikes
  }

  # Upfront 4-strike WebSocket subscription + instant historical indicator hydration
  broker.subscribe_batch(strikes, exchange)
  active_idx = 0
  active_sym = strikes[active_idx]
  sync_strike_indicators(broker, state, active_sym, exchange)

  in_trade = False
  entry_price = 0.0
  initial_risk_pts = 0.0
  breakeven_trigger = 0.0
  stage2_r_trigger = 0.0
  stage2_pct_trigger = 0.0
  locked_floor = 0.0
  highest_price = 0.0
  stop_loss = 0.0
  stage = "IDLE"
  climax_armed = False
  climax_trigger_price = None

  consecutive_quote_failures = 0
  feed_paused_logged = False
  last_rotation_check_ts = 0.0
  last_failsafe_exit_mono = 0.0
  max_trades = getattr(config, "MAX_TRADES_PER_DAY", 3)
  max_daily_loss = getattr(config, "OPTIONS_DAILY_MAX_LOSS", getattr(config, "MAX_DAILY_LOSS", -1200.0))
  risk_guard = OptionsRiskHeadroomGuard(daily_loss_cap=max_daily_loss)
  feed_health = FeedHealthMachine(symbols=strikes)
  midday_reassessment_enabled = bool(getattr(config, "OPTIONS_ENABLE_MIDDAY_REASSESSMENT", True))
  allow_no_depth_fallback = bool(getattr(config, "OPTIONS_ALLOW_NO_DEPTH_FALLBACK", True))
  reassessed_slots = set()
  current_direction = "CE" if (active_sym.endswith("CE")) else "PE"

  # Startup state restoration + broker reconciliation
  saved_v3 = load_options_state(now_ist().date())
  if isinstance(saved_v3, dict) and saved_v3.get("in_trade") and saved_v3.get("active_sym"):
    in_trade = True
    active_sym = str(saved_v3["active_sym"]).upper()
    if active_sym not in state:
      strikes.append(active_sym)
      state[active_sym] = {
          "ticks": [], "candles": [], "sum_pv": 0.0, "sum_vol": 0.0,
          "session_vwap": 0.0, "candle_start_vol": None, "hydrated": False, "last_quote": None,
      }
      feed_health._ensure(active_sym)
    qty = int(saved_v3.get("qty") or qty)
    entry_price = float(saved_v3.get("entry_price") or 0.0)
    stop_loss = float(saved_v3.get("stop_loss") or 0.0)
    highest_price = float(saved_v3.get("highest_price") or entry_price)
    initial_risk_pts = float(saved_v3.get("initial_risk_pts") or max(0.5, entry_price * 0.1))
    breakeven_trigger = float(saved_v3.get("breakeven_trigger") or (entry_price + 1.5 * initial_risk_pts))
    stage2_r_trigger = float(saved_v3.get("stage2_r_trigger") or (entry_price + 2.0 * initial_risk_pts))
    stage2_pct_trigger = float(saved_v3.get("stage2_pct_trigger") or (entry_price * 1.50))
    locked_floor = float(saved_v3.get("locked_floor") or 0.0)
    stage = str(saved_v3.get("stage") or "INITIAL_SL")
    current_direction = "CE" if active_sym.endswith("CE") else "PE"

  startup_rec = reconcile_options_broker_state(
      broker, strikes, exchange, in_trade=in_trade, active_sym=active_sym, qty=qty, saved_state=saved_v3
  )
  entry_reconciliation_blocked = bool(startup_rec.get("entry_blocked", False))
  if startup_rec.get("status") == "FLAT" and in_trade:
    in_trade = False
    stage = "IDLE"
  elif startup_rec.get("adopted_orphan"):
    orp = startup_rec["adopted_orphan"]
    active_sym = orp["symbol"]
    if active_sym not in state:
      strikes.append(active_sym)
      state[active_sym] = {
          "ticks": [], "candles": [], "sum_pv": 0.0, "sum_vol": 0.0,
          "session_vwap": 0.0, "candle_start_vol": None, "hydrated": False, "last_quote": None,
      }
      feed_health._ensure(active_sym)
    in_trade = True
    qty = abs(int(orp["quantity"]))
    entry_price = float(orp.get("average_price") or 100.0)
    highest_price = entry_price
    stop_loss = round(entry_price * (1.0 - max_sl_pct), 2)
    initial_risk_pts = max(0.5, round(entry_price - stop_loss, 2))
    breakeven_trigger = round(entry_price + 1.5 * initial_risk_pts, 2)
    stage2_r_trigger = round(entry_price + 2.0 * initial_risk_pts, 2)
    stage2_pct_trigger = round(entry_price * 1.50, 2)
    stage = "INITIAL_SL"
    current_direction = "CE" if active_sym.endswith("CE") else "PE"
    print(f"[STARTUP RECOVERY] Adopted open option position {active_sym} qty={qty} @ ₹{entry_price:.2f}")
  elif entry_reconciliation_blocked:
    print(f"[STARTUP RECONCILE HALT] Broker status={startup_rec.get('status')} — new entries blocked until clean reconciliation.")

  def _persist_v3_state():
    save_options_state({
        "date": now_ist().date().strftime("%Y-%m-%d"),
        "updated_at": now_ist().isoformat(),
        "in_trade": bool(in_trade),
        "active_sym": active_sym,
        "qty": int(qty),
        "entry_price": entry_price,
        "stop_loss": stop_loss,
        "highest_price": highest_price,
        "initial_risk_pts": initial_risk_pts,
        "breakeven_trigger": breakeven_trigger,
        "stage2_r_trigger": stage2_r_trigger,
        "stage2_pct_trigger": stage2_pct_trigger,
        "locked_floor": locked_floor,
        "stage": stage,
        "entry_reconciliation_blocked": entry_reconciliation_blocked,
    })

  _persist_v3_state()

  _v3_emit(
      telemetry,
      state=EnginePhase.PRE_MARKET_INIT,
      event="SESSION_INIT",
      symbol=active_sym,
      direction=current_direction,
      daily_pnl=daily_pnl,
      extra={
          "underlying": underlying,
          "exchange": exchange,
          "qty": qty,
          "midday_reassessment_enabled": midday_reassessment_enabled,
      },
  )

  last_bucket = current_candle_bucket()
  discard_first_partial_bucket = config.MODE != "SIMULATION"
  sim_ticks_in_bucket = 0

  print(
      f"\n>>> Starting V4.0 Confluence Engine [{config.MODE}] | {underlying} ({exchange})"
      f" | Qty: {qty} | {len(strikes)} Strikes Subscribed"
      f" | Observe [{observe_start.strftime('%H:%M')}]"
      f" | Trade [{window_start.strftime('%H:%M')}-{window_end.strftime('%H:%M')}]"
      f" | Band (₹{min_cap:.0f}-₹{max_cap:.0f}/lot): ₹{min_prem:.2f}-₹{max_prem:.2f}"
      f" | Max SL: {int(max_sl_pct*100)}% | Max Ext: {int(max_ema_ext_pct*100)}% | Vol: {vol_surge_mult}x"
      f" | Daily Loss Cap: ₹{max_daily_loss:.0f}"
      f" | Resume: {trades_today}/{max_trades} trades (₹{daily_pnl:.2f}) <<<"
  )

  try:
    while True:
     try:
      now = datetime.datetime.now()
      now_t = now.time()

      # 1. Daily Kill-Switch Guard (never terminate while in_trade or unresolved exposure exists)
      if trades_today >= max_trades and not in_trade and not entry_reconciliation_blocked:
        _v3_emit(
            telemetry,
            state=EnginePhase.SESSION_HANDOVER,
            substate=EngineSubstate.DAILY_HALT,
            event="DAILY_HALT",
            daily_pnl=daily_pnl,
            reject_reason="MAX_TRADES_REACHED",
        )
        print(f"\n[DAILY LIMIT REACHED] {trades_today}/{max_trades} trades executed today. Stopping.")
        break
      if daily_pnl <= max_daily_loss and not in_trade and not entry_reconciliation_blocked:
        _v3_emit(
            telemetry,
            state=EnginePhase.SESSION_HANDOVER,
            substate=EngineSubstate.DAILY_HALT,
            event="DAILY_HALT",
            daily_pnl=daily_pnl,
            reject_reason="DAILY_LOSS_CAP",
        )
        print(f"\n[KILL SWITCH TRIGGERED] Daily P&L ₹{daily_pnl:.2f} <= ₹{max_daily_loss:.2f}. Halting.")
        break

      # 2. Hunting Window Cutoff Check
      if not in_trade and not entry_reconciliation_blocked and now_t >= window_end:
        _v3_emit(
            telemetry,
            state=EnginePhase.SESSION_HANDOVER,
            event="SESSION_END",
            daily_pnl=daily_pnl,
        )
        print(f"\n[WINDOW CLOSED] Past {window_end.strftime('%H:%M')} entry cutoff with no open position.")
        break

      # Simulation completion check
      if config.MODE == "SIMULATION" and broker.sim_step >= len(broker.sim_prices):
        if not in_trade:
          print("\n[SIMULATION COMPLETE] All synthetic price ticks processed cleanly.")
          break
        elif broker.sim_step >= len(broker.sim_prices) + 8:
          last_ltp = state[active_sym]["last_quote"]["ltp"] if state[active_sym]["last_quote"] else entry_price
          ok, daily_pnl, trades_today = _execute_exit(
              broker, active_sym, exchange, qty, entry_price, highest_price,
              stage, "SIM_END_SQUAREOFF", last_ltp, charges_per_trade,
              daily_pnl, trades_today, now,
              telemetry=telemetry, direction=current_direction,
          )
          if ok:
            risk_guard.release_open_position(active_sym)
          in_trade = False
          print("\n[SIMULATION COMPLETE] Closed open simulated trade at series end.")
          break

      # 3. Poll active strike (WebSocket primary + FeedHealthMachine + Reconciled Failsafe Exit)
      q = broker.get_quote(active_sym, exchange)
      fh_state = feed_health.process_quote(active_sym, q)
      if fh_state == FEED_LIVE and q and q.get("ltp", 0) > 0:
        consecutive_quote_failures = 0
        if feed_paused_logged:
          print(f"\n[FEED RESUMED] Live quotes restored for {active_sym} @ ₹{q['ltp']:.2f}.")
          feed_paused_logged = False
        if feed_health.needs_reconciliation(active_sym):
          outage_sec = feed_health.mark_reconciled(active_sym)
          rec_res = reconcile_options_broker_state(
              broker, strikes, exchange, in_trade=in_trade, active_sym=active_sym, qty=qty
          )
          entry_reconciliation_blocked = bool(rec_res.get("entry_blocked", False))
          if rec_res.get("status") == "FLAT" and in_trade:
            in_trade = False
            stage = "IDLE"
            risk_guard.release_open_position(active_sym)
          elif rec_res.get("adopted_orphan"):
            in_trade = True
            qty = abs(int(rec_res["adopted_orphan"]["quantity"]))
          if outage_sec >= 60.0:
            sync_strike_indicators(broker, state, active_sym, exchange, force_rehydrate=True)
          _persist_v3_state()
        st_active = state[active_sym]
        st_active["last_quote"] = q
        st_active["ticks"].append(q["ltp"])
        cur_vol = float(q.get("volume", 0.0) or 0.0)
        if st_active["candle_start_vol"] is None:
          st_active["candle_start_vol"] = cur_vol
        if not in_trade and now_t < window_start:
          sp_txt = (
              f"₹{q['spread']:.2f}"
              if q.get("valid_depth", True)
              else ("NO_DEPTH(LTP)" if allow_no_depth_fallback else "NO_DEPTH")
          )
          print(
              f"  [LIVE TICK] {active_sym} LTP: ₹{q['ltp']:.2f} | VWAP: ₹{st_active['session_vwap']:.2f} | Spread: {sp_txt}   ",
              end="\r",
              flush=True,
          )
      elif getattr(broker, "is_rate_limited", None) and broker.is_rate_limited():
        if not feed_paused_logged:
          print("\n[FEED PAUSED - 429 COOLDOWN] Waiting on passive WebSocket ticks (sleeping 5s)...")
          feed_paused_logged = True
        time.sleep(5.0)
        continue
      else:
        feed_paused_logged = False
        fh_state = feed_health.attempt_recovery(active_sym, broker, exchange)
        consecutive_quote_failures += 1
        if fh_state == FEED_DEAD or consecutive_quote_failures >= MAX_QUOTE_FAILURES:
          print(f"\n[CRITICAL FEED ALERT] {consecutive_quote_failures} consecutive quote failures / {fh_state} on {active_sym}!")
          now_m_fs = time.monotonic()
          if in_trade and (now_m_fs - last_failsafe_exit_mono) >= 15.0:
            last_failsafe_exit_mono = now_m_fs
            print("[FAIL-SAFE EXIT] Reconciling and attempting immediate MARKET exit due to broken data feed...")
            last_ltp = (
                state[active_sym]["last_quote"]["ltp"]
                if state[active_sym]["last_quote"]
                else entry_price
            )
            ok, daily_pnl, trades_today = _execute_exit(
                broker,
                active_sym,
                exchange,
                qty,
                entry_price,
                highest_price,
                stage,
                "FEED_FAILURE_FAILSAFE",
                last_ltp,
                charges_per_trade,
                daily_pnl,
                trades_today,
                now,
                telemetry=telemetry,
                direction=current_direction,
            )
            if ok:
              risk_guard.release_open_position(active_sym)
              in_trade = False
              stage = "IDLE"
              locked_floor = 0.0
              climax_armed = False
              climax_trigger_price = None
              _persist_v3_state()
            else:
              print(
                  f"[FATAL ORDER ALERT] Failsafe SELL pending/failed for {active_sym}!"
                  " Position STILL OPEN/UNVERIFIED at broker — keeping in_trade=True and reconciling!"
              )
          consecutive_quote_failures = 0
        time.sleep(2.0)
        continue

      # 4. Dynamic OTM Strike Auto-Rotation (Zero REST / Zero 429 via upfront WS subscription)
      if (
          not in_trade
          and len(strikes) > 1
          and state[active_sym]["last_quote"]
          and (time.time() - last_rotation_check_ts) >= 15.0
      ):
        curr_ltp = state[active_sym]["last_quote"]["ltp"]
        allow_rot_rest = not broker.ws_connected
        if curr_ltp > max_prem and active_idx + 1 < len(strikes):
          last_rotation_check_ts = time.time()
          for next_i in range(active_idx + 1, len(strikes)):
            cand_s = strikes[next_i]
            cand_q = broker.get_quote(cand_s, exchange, advance_sim=False, allow_rest=allow_rot_rest)
            state[cand_s]["last_quote"] = cand_q
            cand_depth_ok = bool(
                cand_q
                and cand_q["ltp"] > 0
                and cand_q["ltp"] <= max_prem
                and (
                    (cand_q.get("valid_depth", False) and cand_q["spread"] <= round(cand_q["ltp"] * 0.005, 4))
                    or (not cand_q.get("valid_depth", False) and allow_no_depth_fallback)
                )
            )
            if cand_depth_ok:
              print(
                  f"\n>>> [OTM ROTATE UP] {active_sym} LTP ₹{curr_ltp:.2f} > ₹{max_prem:.2f}."
                  f" Switching to {cand_s} @ ₹{cand_q['ltp']:.2f} <<<"
              )
              state[active_sym]["ticks"].clear()
              state[active_sym]["hydrated"] = False
              active_idx = next_i
              active_sym = cand_s
              sync_strike_indicators(broker, state, active_sym, exchange)
              state[active_sym]["candle_start_vol"] = float(cand_q.get("volume", 0.0) or 0.0)
              break
        elif curr_ltp < min_prem and active_idx - 1 >= 0:
          last_rotation_check_ts = time.time()
          for prev_i in range(active_idx - 1, -1, -1):
            cand_s = strikes[prev_i]
            cand_q = broker.get_quote(cand_s, exchange, advance_sim=False, allow_rest=allow_rot_rest)
            state[cand_s]["last_quote"] = cand_q
            cand_depth_ok = bool(
                cand_q
                and min_prem <= cand_q["ltp"] <= max_prem
                and (
                    (cand_q.get("valid_depth", False) and cand_q["spread"] <= round(cand_q["ltp"] * 0.005, 4))
                    or (not cand_q.get("valid_depth", False) and allow_no_depth_fallback)
                )
            )
            if cand_depth_ok:
              print(
                  f"\n>>> [OTM ROTATE DOWN] {active_sym} LTP ₹{curr_ltp:.2f} < ₹{min_prem:.2f}."
                  f" Switching back to {cand_s} @ ₹{cand_q['ltp']:.2f} <<<"
              )
              state[active_sym]["ticks"].clear()
              state[active_sym]["hydrated"] = False
              active_idx = prev_i
              active_sym = cand_s
              sync_strike_indicators(broker, state, active_sym, exchange)
              state[active_sym]["candle_start_vol"] = float(cand_q.get("volume", 0.0) or 0.0)
              break

        # Spot-MSS CE<->PE reassessment checkpoints when flat (enabled by default, 429-safe)
        if not in_trade and not entry_reconciliation_blocked and midday_reassessment_enabled:
          is_rl = getattr(broker, "is_rate_limited", None)
          if not (callable(is_rl) and is_rl()):
            slot_key = (
                "1230" if now_t >= datetime.time(12, 30)
                else ("1130" if now_t >= datetime.time(11, 30)
                else ("1030" if now_t >= datetime.time(10, 30)
                else ("1000" if now_t >= datetime.time(10, 0) else None)))
            )
            if slot_key and slot_key not in reassessed_slots:
              reassessed_slots.add(slot_key)
              spot_sym = "SENSEX" if exchange == "BFO" else "NIFTY"
              spot_exch = "BSE_INDEX" if spot_sym == "SENSEX" else "NSE_INDEX"
              today_str = now.date().strftime("%Y-%m-%d")
              spot_hist = broker.fetch_intraday_history(spot_sym, spot_exch, "3m", today_str, today_str) if hasattr(broker, "fetch_intraday_history") else []
              spot_hist = [c for c in (spot_hist or []) if _is_today_candle(c.get("timestamp", ""), today_str)] or list(spot_hist or [])
              new_dir, changed, reason_mss = evaluate_midday_direction_reassessment(
                  now_t=now_t,
                  current_direction=current_direction,
                  spot_candles=spot_hist,
                  enabled=midday_reassessment_enabled,
              )
              if changed:
                res = strike_screener.screen_strikes(index_name=spot_sym, opt_type=new_dir, auto=True, broker=broker)
                if res and res.get("candidate_strikes"):
                  prev_dir = current_direction
                  strikes = list(res["candidate_strikes"])
                  for ns in strikes:
                    if ns not in state:
                      state[ns] = {
                          "ticks": [], "candles": [], "sum_pv": 0.0, "sum_vol": 0.0,
                          "session_vwap": 0.0, "candle_start_vol": None, "hydrated": False, "last_quote": None,
                      }
                    feed_health._ensure(ns)
                  broker.subscribe_batch(strikes, exchange)
                  active_idx = 0
                  active_sym = strikes[0]
                  state[active_sym]["ticks"].clear()
                  sync_strike_indicators(broker, state, active_sym, exchange, force_rehydrate=True)
                  current_direction = new_dir
                  _persist_v3_state()
                  _v3_emit(
                      telemetry,
                      state=EnginePhase.HUNTING_SETUP,
                      event="MIDDAY_DIRECTION_REASSESSED",
                      symbol=active_sym,
                      direction=new_dir,
                      daily_pnl=daily_pnl,
                      extra={
                          "slot": slot_key,
                          "previous_direction": prev_dir,
                          "new_direction": new_dir,
                          "reason": reason_mss,
                          "strikes": strikes,
                      },
                  )
                  print(f"\n>>> [MIDDAY REASSESSMENT | {slot_key}] Flipped {prev_dir} -> {new_dir} ({reason_mss}) | Active: {active_sym} <<<")

      # 5. Intra-Candle Tick Exit Management
      if in_trade and state[active_sym]["last_quote"]:
        ltp = state[active_sym]["last_quote"]["ltp"]
        if ltp > highest_price:
          highest_price = ltp

        # Stage 1 (>= 1.5R profit): Move SL to cost-adjusted Breakeven (entry_price + 0.30)
        if stage == "INITIAL_SL" and ltp >= breakeven_trigger:
          be_sl = round(entry_price + 0.30, 2)
          stop_loss = max(stop_loss, be_sl)
          stage = "STAGE1_1.5R_BREAKEVEN"
          _v3_emit(
              telemetry,
              state=EnginePhase.IN_POSITION,
              substate=EngineSubstate.BREAKEVEN,
              event="BREAKEVEN_ARMED",
              symbol=active_sym,
              direction=current_direction,
              daily_pnl=daily_pnl,
              extra={"new_sl": stop_loss, "curr_ltp": ltp},
          )
          print(
              f"\n[STAGE 1: 1.5R BREAKEVEN] {active_sym} hit ₹{ltp:.2f} (>= ₹{breakeven_trigger:.2f})."
              f" SL moved to Breakeven: ₹{stop_loss:.2f}"
          )

        # Stage 2 (>= +50% premium gain OR >= 2.0R profit): Lock minimum +25% floor & activate candle trail
        pct25_floor = round(entry_price * 1.25, 2)
        if stage != "STAGE2_PROFIT_TRAIL" and (ltp >= stage2_pct_trigger or ltp >= stage2_r_trigger):
          # Guard against setting SL above LTP when 2.0R < +25% (tight structural SL)
          locked_floor = pct25_floor if ltp >= pct25_floor + 0.50 else round(entry_price + initial_risk_pts, 2)
          stop_loss = max(stop_loss, locked_floor)
          stage = "STAGE2_PROFIT_TRAIL"
          _v3_emit(
              telemetry,
              state=EnginePhase.IN_POSITION,
              substate=EngineSubstate.PROFIT_TRAIL,
              event="PROFIT_TRAIL_ARMED",
              symbol=active_sym,
              direction=current_direction,
              daily_pnl=daily_pnl,
              extra={"new_sl": stop_loss, "locked_floor": locked_floor},
          )
          print(
              f"\n[STAGE 2: PROFIT TRAIL ACTIVE] {active_sym} hit ₹{ltp:.2f}."
              f" Floor SL locked at ₹{stop_loss:.2f}"
          )
        elif stage == "STAGE2_PROFIT_TRAIL" and locked_floor < pct25_floor and (ltp >= stage2_pct_trigger or ltp >= pct25_floor + 0.50):
          locked_floor = pct25_floor
          stop_loss = max(stop_loss, locked_floor)
          print(f"\n[STAGE 2: +25% FLOOR LOCKED] {active_sym} hit ₹{ltp:.2f}. Floor raised to ₹{locked_floor:.2f}")

        exit_reason = None
        if ltp <= stop_loss:
          exit_reason = f"STOP_LOSS ({stage})"
        elif ltp >= entry_price * 2.00:
          exit_reason = "TARGET_2X_DOUBLED"
        elif now_t >= eod_exit_time:
          exit_reason = "EOD_SQUARE_OFF"

        if exit_reason:
          ok, daily_pnl, trades_today = _execute_exit(
              broker,
              active_sym,
              exchange,
              qty,
              entry_price,
              highest_price,
              stage,
              exit_reason,
              ltp,
              charges_per_trade,
              daily_pnl,
              trades_today,
              now,
              telemetry=telemetry,
              direction=current_direction,
          )
          if ok:
            risk_guard.release_open_position(active_sym)
            in_trade = False
            stage = "IDLE"
            locked_floor = 0.0
            climax_armed = False
            climax_trigger_price = None
            continue
          else:
            print(f"[EXIT RETRY ALERT] SELL order rejected for {active_sym} on {exit_reason} — will retry next tick!")

      # 6. Check 3-Minute Candle Close Boundary
      sim_ticks_in_bucket += 1
      if config.MODE == "SIMULATION":
        candle_closed = sim_ticks_in_bucket >= 4
      else:
        curr_bucket = current_candle_bucket()
        candle_closed = curr_bucket != last_bucket
        if candle_closed:
          last_bucket = curr_bucket

      if candle_closed:
        sim_ticks_in_bucket = 0
        st = state[active_sym]
        if not st["ticks"]:
          continue

        if discard_first_partial_bucket:
          discard_first_partial_bucket = False
          st["ticks"].clear()
          if st["last_quote"]:
            st["candle_start_vol"] = float(st["last_quote"].get("volume", 0.0) or 0.0)
          print("\n[SYNC] Discarded truncated startup candle; aligned to clean 3-minute boundary.")
          continue

        c_open = st["ticks"][0]
        c_high = max(st["ticks"])
        c_low = min(st["ticks"])
        c_close = st["ticks"][-1]
        st["ticks"].clear()

        cur_vol = float(st["last_quote"].get("volume", 0.0) or 0.0) if st["last_quote"] else 0.0
        start_vol = st["candle_start_vol"] if st["candle_start_vol"] is not None else cur_vol
        c_volume = max(0.0, cur_vol - start_vol) if cur_vol >= start_vol else 0.0
        if cur_vol > 0:
          st["candle_start_vol"] = cur_vol

        # Ignore pre-observe_start opening bell ticks
        if now_t < observe_start:
          continue

        candle = {
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "open": c_open,
            "high": c_high,
            "low": c_low,
            "close": c_close,
            "volume": c_volume,
        }
        prior_candles = list(st["candles"])
        st["candles"].append(candle)

        # Incrementally update Session VWAP on every closed 3m candle
        if c_volume > 0:
          typ_px = (c_high + c_low + c_close) / 3.0
          st["sum_pv"] += typ_px * c_volume
          st["sum_vol"] += c_volume
        if st["sum_vol"] > 0:
          st["session_vwap"] = round(st["sum_pv"] / st["sum_vol"], 2)
        elif st["session_vwap"] <= 0:
          st["session_vwap"] = round(c_close, 2)

        closes = [c["close"] for c in st["candles"]]
        ema9 = compute_ema(closes, period=9)
        ema21 = compute_ema(closes, period=21)
        vol_sma20 = compute_sma([c.get("volume", 0.0) for c in prior_candles], period=20)
        session_vwap = st["session_vwap"]

        # PHASE A: Pre-Window Observation (e.g. 09:15 - 09:30)
        if now_t < window_start:
          print(
              f"\n[PRE-WINDOW 3M | {active_sym}] Close: {c_close:.2f} | VWAP: {session_vwap:.2f}"
              f" | 9EMA: {ema9:.2f} | 21EMA: {ema21:.2f} | Vol: {int(c_volume)} / SMA20: {int(vol_sma20)}"
          )

        # PHASE B: VWAP + 9/21 EMA + Volume Confluence Entry Hunting
        elif not in_trade:
          q_now = st["last_quote"]
          ext_pct = ((c_close - ema9) / ema9) * 100.0 if ema9 > 0 else 0.0
          vol_ratio = (c_volume / vol_sma20) if vol_sma20 > 0 else 0.0

          midday_vol_mult = float(getattr(config, "MIDDAY_VOLUME_SURGE_MULT", MIDDAY_VOLUME_SURGE_MULT))
          conf = evaluate_confluence_conditions(
              c_open=c_open,
              c_close=c_close,
              session_vwap=session_vwap,
              ema9=ema9,
              ema21=ema21,
              closes_count=len(closes),
              c_volume=c_volume,
              vol_sma20=vol_sma20,
              now_t=now_t,
              morning_vol_mult=vol_surge_mult,
              midday_vol_mult=midday_vol_mult,
              max_ema_ext_pct=max_ema_ext_pct,
          )
          cond_vwap = conf["cond_vwap"]
          cond_ema = conf["cond_ema"]
          cond_bullish = conf["cond_bullish"]
          cond_vol = conf["cond_vol"]
          cond_ext = conf["cond_ext"]
          cond_non_depth = conf["cond_non_depth"]
          eff_vol_mult = conf["eff_vol_mult"]

          cond_spread, q_now, sp_disp, spread_reason = evaluate_option_spread_and_depth(
              broker,
              active_sym,
              exchange,
              q_now,
              allow_no_depth_fallback=allow_no_depth_fallback,
              fetch_depth_on_miss=bool(cond_non_depth),
          )
          if q_now is not None:
            st["last_quote"] = q_now
          if not cond_spread and spread_reason == "SPREAD_TOO_WIDE" and isinstance(q_now, dict):
            print(f"[SPREAD REJECT] {active_sym}: spread ₹{q_now.get('spread', 0.0):.2f} > 0.5% of ₹{q_now.get('ltp', c_close):.2f}")

          print(
              f"[SCANNING 3M | {active_sym}] C:{c_close:.2f} | VWAP:{session_vwap:.2f}"
              f" | 9E:{ema9:.2f} | 21E:{ema21:.2f} | Ext:{ext_pct:+.1f}%"
              f" | Vol:{vol_ratio:.2f}x | Spr:{sp_disp}"
          )

          evaluate_and_emit_candidate_telemetry(
              telemetry,
              symbol=active_sym,
              direction=current_direction,
              c_open=c_open,
              c_close=c_close,
              session_vwap=session_vwap,
              ema9=ema9,
              ema21=ema21,
              c_volume=c_volume,
              vol_sma20=vol_sma20,
              conf=conf,
              cond_spread=cond_spread,
              spread_status=sp_disp,
              spread_reason=spread_reason,
              daily_pnl=daily_pnl,
          )

          if cond_non_depth and cond_spread:
            order_resp, _ = execute_validated_entry(
                broker,
                active_sym,
                exchange,
                qty,
                cached_quote=q_now,
                min_cap=min_cap,
                max_cap=max_cap,
                risk_guard=risk_guard,
                daily_pnl=daily_pnl,
                candles=st["candles"],
                ema21=ema21,
                max_sl_pct=max_sl_pct,
                charges_per_trade=charges_per_trade,
                entry_blocked=(entry_reconciliation_blocked or feed_health.needs_reconciliation(active_sym)),
                telemetry=telemetry,
                direction=current_direction,
            )
            if getattr(risk_guard, "entry_reconciliation_blocked", False):
              entry_reconciliation_blocked = True
              _persist_v3_state()
            if order_resp and order_resp.get("status") == "success":
              in_trade = True
              entry_price = (
                  order_resp["fill_price"]
                  if order_resp["fill_price"] > 0
                  else c_close
              )
              highest_price = entry_price

              initial_sl, structural_sl, pct_cap_sl = compute_initial_sl(
                  entry_price, st["candles"], ema21=ema21, max_sl_pct=max_sl_pct
              )

              stop_loss = initial_sl
              initial_risk_pts = max(0.50, round(entry_price - initial_sl, 2))
              breakeven_trigger = round(entry_price + (1.5 * initial_risk_pts), 2)
              stage2_r_trigger = round(entry_price + (2.0 * initial_risk_pts), 2)
              stage2_pct_trigger = round(entry_price * 1.50, 2)
              locked_floor = 0.0
              stage = "INITIAL_SL"
              climax_armed = False
              climax_trigger_price = None
              _v3_emit(
                  telemetry,
                  state=EnginePhase.IN_POSITION,
                  substate=EngineSubstate.INITIAL_SL,
                  event="ENTRY_FILLED",
                  symbol=active_sym,
                  direction=current_direction,
                  daily_pnl=daily_pnl,
                  extra={"entry": entry_price, "sl": stop_loss, "qty": qty},
              )
              print(
                  f"\n>>> [CONFLUENCE ENTRY] BUY {qty} {active_sym} @ ₹{entry_price:.2f}"
                  f" | Structural SL: ₹{structural_sl:.2f} | 25% Cap: ₹{pct_cap_sl:.2f}"
                  f" | Active SL: ₹{stop_loss:.2f} (R: {initial_risk_pts:.2f} pts / ₹{initial_risk_pts*qty:.0f})"
                  f" | 1.5R BE: ₹{breakeven_trigger:.2f} | Stage2: ₹{min(stage2_r_trigger, stage2_pct_trigger):.2f} <<<"
              )
          elif cond_vwap and cond_ema:
            reasons = []
            if not cond_bullish:
              reasons.append(f"Bearish/Doji C:{c_close:.2f} <= O:{c_open:.2f}")
            if not cond_vol:
              reasons.append(f"Vol {vol_ratio:.2f}x < {eff_vol_mult:.2f}x")
            if not cond_ext:
              reasons.append(f"Ext {ext_pct:+.1f}% > +{max_ema_ext_pct*100:.0f}% (wait 9EMA pullback)")
            if not cond_spread:
              reasons.append(f"Spread/Depth invalid ({sp_disp})")
            if reasons:
              print(f"[SKIP CONFLUENCE | {active_sym}] " + " | ".join(reasons))

        # PHASE C: Candle-Close Staged Trailing & Climax-Wick Protection
        else:
          candles = st["candles"]
          if stage == "STAGE2_PROFIT_TRAIL" and len(candles) >= 2:
            prev_2_candle_low = min(candles[-1]["low"], candles[-2]["low"])
            trail_candidate = round(max(locked_floor, min(prev_2_candle_low, ema9 - 1.50)), 2)
            if trail_candidate > stop_loss:
              stop_loss = trail_candidate
              print(
                  f"\n[STAGE 2 TRAIL | {active_sym}] SL raised to ₹{stop_loss:.2f}"
                  f" (Floor: ₹{locked_floor:.2f} | 2C-Low: ₹{prev_2_candle_low:.2f} | 9EMA-1.50: ₹{ema9 - 1.50:.2f})"
              )

          # 1-Candle Climax Wick Verification (auto-disarms if next candle holds above trigger)
          if climax_armed:
            if c_close < climax_trigger_price:
              ok, daily_pnl, trades_today = _execute_exit(
                  broker,
                  active_sym,
                  exchange,
                  qty,
                  entry_price,
                  highest_price,
                  stage,
                  "CLIMAX_WICK_EXIT",
                  c_close,
                  charges_per_trade,
                  daily_pnl,
                  trades_today,
                  now,
                  telemetry=telemetry,
                  direction=current_direction,
              )
              if ok:
                risk_guard.release_open_position(active_sym)
                in_trade = False
                stage = "IDLE"
                locked_floor = 0.0
                climax_armed = False
                climax_trigger_price = None
                continue
            else:
              print(
                  f"[CLIMAX WICK DISARMED] Close {c_close:.2f} >= {climax_trigger_price:.2f}."
                  " Trend intact."
              )
              climax_armed = False
              climax_trigger_price = None

          # Arm Climax Wick ONLY for the immediately following candle
          body = abs(c_close - c_open)
          upper_wick = c_high - max(c_open, c_close)
          candle_range = c_high - c_low
          if (
              candle_range > 0
              and body > 0
              and upper_wick >= (2.0 * body)
              and upper_wick >= (0.50 * candle_range)
              and c_close > entry_price * 1.25
          ):
            climax_armed = True
            climax_trigger_price = c_low
            print(
                f"[CLIMAX WICK ARMED] Exit armed ONLY for next candle if close < {climax_trigger_price:.2f}"
            )

      if in_trade and state[active_sym]["last_quote"]:
        ltp = state[active_sym]["last_quote"]["ltp"]
        unrealized = round((ltp - entry_price) * qty, 2)
        pct = ((ltp - entry_price) / entry_price) * 100.0
        print(
            f"[{stage} | {active_sym}] LTP: {ltp:.2f} ({pct:+.1f}%)"
            f" | SL: {stop_loss:.2f} | 1.5R BE: {breakeven_trigger:.2f} | P&L: ₹{unrealized:.1f}"
        )

      time.sleep(0.05 if config.MODE == "SIMULATION" else 1.5)
     except Exception as loop_exc:
      print(f"\n[LOOP EXCEPTION GUARD] V3 iteration error: {loop_exc} — retaining state and retrying in 5s.")
      _v3_emit(
          telemetry,
          state=(EnginePhase.IN_POSITION if in_trade else EnginePhase.HUNTING_SETUP),
          event="LOOP_TRANSIENT_EXCEPTION",
          symbol=active_sym,
          direction=current_direction,
          daily_pnl=daily_pnl,
          reject_reason=str(loop_exc),
      )
      _persist_v3_state()
      time.sleep(5.0)

  except KeyboardInterrupt:
    print("\n[STOPPED] Engine manually terminated by user.")
  finally:
    broker.shutdown()


if __name__ == "__main__":
  run_v3_engine()
