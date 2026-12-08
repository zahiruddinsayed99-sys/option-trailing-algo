import datetime
import json
import os
import re

# --- EXECUTION MODE ---
# "SIMULATION" = Local dry-run with synthetic ticks (0 API calls)
# "OPENALGO"   = Live/Paper routing via local OpenAlgo server (Analyze Mode)
MODE = os.getenv("OPENALGO_MODE", "OPENALGO")
AUTO_START = os.getenv("AUTO_START", "FALSE").upper() == "TRUE"
ENABLE_LIQUIDITY_VWAP_ENGINE = os.getenv("ENABLE_LIQUIDITY_VWAP_ENGINE", "TRUE").upper() == "TRUE"
LIQUIDITY_VWAP_PAPER_MODE = os.getenv("LIQUIDITY_VWAP_PAPER_MODE", "TRUE").upper() == "TRUE"

# --- OPENALGO LOCAL GATEWAY ---
OPENALGO_HOST = os.getenv("OPENALGO_HOST", "http://127.0.0.1:5000")
try:
  from config_local import OPENALGO_API_KEY
except ImportError:
  OPENALGO_API_KEY = os.getenv("OPENALGO_API_KEY", "YOUR_OPENALGO_API_KEY_HERE")

# --- DEFAULT CONTRACT & MULTI-STRIKE WATCHLIST ---

# --- DYNAMIC INDEX ROTATION (SENSEX primary -> NIFTY fallback when DTE < MIN_DTE) ---
MIN_DTE = int(os.getenv("MIN_DTE", "2"))
AUTO_INDEX_ROTATION = os.getenv("AUTO_INDEX_ROTATION", "TRUE").upper() == "TRUE"
PRIMARY_INDEX = "SENSEX"
PRIMARY_EXCHANGE = "BFO"
FALLBACK_INDEX = "NIFTY"
FALLBACK_EXCHANGE = "NFO"

# --- DEFAULT STRATEGY PARAMETERS ---
UNDERLYING = "NIFTY"
EXCHANGE = "NFO"
QTY = 65
CANDIDATE_STRIKES = [
    "NIFTY01DEC2626200CE",
    "NIFTY01DEC2626250CE",
    "NIFTY01DEC2626300CE",
    "NIFTY01DEC2626350CE",
]
SYMBOL = CANDIDATE_STRIKES[0]
EQUITY_WATCHLIST = ['BAJFINANCE', 'HINDUNILVR', 'BAJAJFINSV']
EQUITY_DIRECTION = "BOTH" # Regime-agnostic bi-directional sweep ("LONG", "SHORT", or "BOTH")
EQUITY_PAPER_MODE = os.getenv("EQUITY_PAPER_MODE", "TRUE").upper() == "TRUE"
OPTIONS_OBSERVE_START = "09:15"   # Session VWAP/EMA hydration & tick collection start (IST)
OPTIONS_WINDOW_START  = "09:30"   # Confluence entry window start (IST)
OPTIONS_WINDOW_END    = "13:30"   # Entry window cutoff (IST)
OPTIONS_EOD_EXIT      = "15:15"   # MIS square-off time (IST)

EQUITY_OBSERVE_START = os.getenv("EQUITY_OBSERVE_START", "09:15")   # OR observe start (IST)
EQUITY_WINDOW_START  = os.getenv("EQUITY_WINDOW_START", "10:15")    # OR lock & entry window start (IST)
EQUITY_WINDOW_END    = os.getenv("EQUITY_WINDOW_END", "13:15")      # Entry window & pending-limit cutoff (IST)
EQUITY_HARD_EXIT     = os.getenv("EQUITY_HARD_EXIT", "13:30")       # Hard flatten cutoff (IST)
EQUITY_EOD_EXIT      = os.getenv("EQUITY_EOD_EXIT", EQUITY_HARD_EXIT)  # MIS square-off time (IST)

# --- DAILY RISK & CONFLUENCE PARAMETERS ---
MAX_TRADES_PER_DAY = 3
MAX_SL_PCT = 0.25                 # Max structural SL cap = 25% of entry premium
MAX_EMA_EXTENSION_PCT = 0.08      # Block entries >8% above 9 EMA (wait for pullback)
VOLUME_SURGE_MULT = 1.3           # Require 3m candle volume >= 1.3x 20-period Volume SMA
OPTIONS_DAILY_MAX_LOSS = -1200.0  # Accommodates 1 full 25% structural SL on 1 lot
MAX_DAILY_LOSS = OPTIONS_DAILY_MAX_LOSS
ESTIMATED_CHARGES_PER_TRADE = 55.0

# --- V3.4 CAPITAL-NORMALIZED POSITION SIZING ---
# Standard Non-Expiry Days: ₹4,000 - ₹5,500 per lot (SENSEX: ₹200-₹275 | NIFTY: ₹61.55-₹84.60)
# Expiry Days (0-DTE): ₹1,500 - ₹2,500 per lot if trading 0-DTE, or switch to Next-Week Expiry
IS_EXPIRY_DAY = os.getenv("IS_EXPIRY_DAY", "FALSE").upper() == "TRUE"
if IS_EXPIRY_DAY:
  MIN_CAPITAL_PER_LOT = 1500.0
  MAX_CAPITAL_PER_LOT = 2500.0
else:
  MIN_CAPITAL_PER_LOT = 4000.0
  MAX_CAPITAL_PER_LOT = 5500.0

# --- NSE CASH EQUITY LIQUIDITY SWEEP ENGINE (V2.1) ---
EQUITY_EXCHANGE = os.getenv("EQUITY_EXCHANGE", "NSE")
SENSEX_30_SYMBOLS = [
    "HDFCBANK", "ICICIBANK", "RELIANCE", "BHARTIARTL", "LT",
    "SBIN", "INFY", "AXISBANK", "KOTAKBANK", "BAJFINANCE",
    "M&M", "ITC", "ETERNAL", "TCS", "SUNPHARMA",
    "TITAN", "HINDUNILVR", "TATASTEEL", "MARUTI", "NTPC",
    "ADANIPORTS", "BEL", "HCLTECH", "ULTRACEMCO", "POWERGRID",
    "INDIGO", "ASIANPAINT", "BAJAJFINSV", "TECHM", "TRENT",
]

EQUITY_MAX_RISK_PER_TRADE = float(os.getenv("EQUITY_MAX_RISK_PER_TRADE", "400.0"))
EQUITY_MAX_NOTIONAL = float(os.getenv("EQUITY_MAX_NOTIONAL", "25000.0"))
EQUITY_MAX_TRADES_PER_DAY = int(os.getenv("EQUITY_MAX_TRADES_PER_DAY", "2"))
EQUITY_MAX_DAILY_LOSS = float(os.getenv("EQUITY_MAX_DAILY_LOSS", "-800.0"))
EQUITY_ESTIMATED_CHARGES = float(os.getenv("EQUITY_ESTIMATED_CHARGES", "35.0"))
EQUITY_COST_BUFFER_PCT = float(os.getenv("EQUITY_COST_BUFFER_PCT", "0.12"))  # 0.12% round-trip cost/slippage buffer
EQUITY_WATCHLIST_SIZE = int(os.getenv("EQUITY_WATCHLIST_SIZE", "4"))
EQUITY_MAX_LTP = float(os.getenv("EQUITY_MAX_LTP", "5000.0"))
EQUITY_MAX_GAP_PCT = float(os.getenv("EQUITY_MAX_GAP_PCT", "1.50"))
EQUITY_MAX_SPREAD_PCT = float(os.getenv("EQUITY_MAX_SPREAD_PCT", "0.10"))
EQUITY_SWEEP_MIN_PCT = float(os.getenv("EQUITY_SWEEP_MIN_PCT", "0.10"))
EQUITY_SWEEP_MAX_PCT = float(os.getenv("EQUITY_SWEEP_MAX_PCT", "0.60"))
EQUITY_MSS_INVALIDATE_PCT = float(os.getenv("EQUITY_MSS_INVALIDATE_PCT", "0.60"))
EQUITY_EQ_CLUSTER_PCT = float(os.getenv("EQUITY_EQ_CLUSTER_PCT", "0.05"))
EQUITY_LEVEL_CLUSTER_PCT = float(os.getenv("EQUITY_LEVEL_CLUSTER_PCT", "0.08"))
EQUITY_VOL_SMA_MULT = float(os.getenv("EQUITY_VOL_SMA_MULT", "1.0"))
EQUITY_CLIMACTIC_VOL_MULT = float(os.getenv("EQUITY_CLIMACTIC_VOL_MULT", "2.5"))
EQUITY_MIN_RR = float(os.getenv("EQUITY_MIN_RR", "1.5"))
EQUITY_LIMIT_TTL_BARS = int(os.getenv("EQUITY_LIMIT_TTL_BARS", "2"))
EQUITY_MIN_RS_PCT = float(os.getenv("EQUITY_MIN_RS_PCT", "0.0"))
EQUITY_INDEX_SYMBOL = os.getenv("EQUITY_INDEX_SYMBOL", "SENSEX")
EQUITY_INDEX_EXCHANGE = os.getenv("EQUITY_INDEX_EXCHANGE", "BSE_INDEX")

_REPO_DIR = os.path.dirname(os.path.abspath(__file__))
EQUITY_ATR_CACHE_PATH = os.path.join(_REPO_DIR, "logs", "equity_atr_cache.json")
EQUITY_PDH_PDL_CACHE_PATH = os.path.join(_REPO_DIR, "logs", "equity_pdh_pdl_cache.json")
EQUITY_STATE_PATH = os.path.join(_REPO_DIR, "logs", "equity_sweep_state.json")
MARKET_REGIME_STATE_PATH = os.path.join(_REPO_DIR, "logs", "market_regime_state.json")
EQUITY_TELEMETRY_PATH = os.path.join(_REPO_DIR, "logs", "equity_sweep_telemetry.jsonl")
V3_TELEMETRY_PATH = os.path.join(_REPO_DIR, "logs", "v3_telemetry.jsonl")
OPTIONS_ENABLE_MIDDAY_REASSESSMENT = (
    os.getenv("OPTIONS_ENABLE_MIDDAY_REASSESSMENT", "TRUE").upper() == "TRUE"
)
OPTIONS_ALLOW_NO_DEPTH_FALLBACK = (
    os.getenv("OPTIONS_ALLOW_NO_DEPTH_FALLBACK", "TRUE").upper() == "TRUE"
)

MARKET_TREND_THRESHOLD_PCT = float(os.getenv("MARKET_TREND_THRESHOLD_PCT", "0.30"))
STOCK_MIN_MOVE_PCT = float(os.getenv("STOCK_MIN_MOVE_PCT", "0.80"))

# --- LOT-SIZE CALENDAR ROLLOVER GUARD ---
# SENSEX = 20 for all Dec 2026 expiries; automatically switches to 25 for expiries >= 2027-01-01.
# NIFTY remains 65 unchanged.
SENSEX_LOT_ROLLOVER_DATE = datetime.date(2027, 1, 1)
SENSEX_LOT_PRE_ROLLOVER = 20
SENSEX_LOT_POST_ROLLOVER = 25
NIFTY_LOT_SIZE = 65


def parse_expiry_date(expiry_val):
  """Parses expiry date string, date/datetime, or option symbol (e.g. SENSEX07JAN2785000PE) into date."""
  if expiry_val is None:
    return None
  if isinstance(expiry_val, datetime.datetime):
    return expiry_val.date()
  if isinstance(expiry_val, datetime.date):
    return expiry_val

  s = str(expiry_val).strip().upper()
  if not s:
    return None

  for fmt in ("%d-%b-%y", "%d-%b-%Y", "%Y-%m-%d", "%d%b%y"):
    try:
      return datetime.datetime.strptime(s, fmt).date()
    except ValueError:
      continue

  m = re.match(r"^(?:SENSEX|NIFTY)(\d{2}[A-Z]{3}\d{2})", s)
  if m:
    try:
      return datetime.datetime.strptime(m.group(1), "%d%b%y").date()
    except ValueError:
      pass
  return None


def get_lot_size(underlying, expiry_date=None, db_lotsize=None, ref_today=None) -> int:
  """Returns calendar-aware lot size: SENSEX=20 (<2027-01-01), SENSEX=25 (>=2027-01-01), NIFTY=65."""
  idx = str(underlying or "").strip().upper()
  if idx == "NIFTY":
    return NIFTY_LOT_SIZE
  if idx == "SENSEX":
    exp_dt = parse_expiry_date(expiry_date)
    if exp_dt is not None:
      return SENSEX_LOT_POST_ROLLOVER if exp_dt >= SENSEX_LOT_ROLLOVER_DATE else SENSEX_LOT_PRE_ROLLOVER
    if db_lotsize is not None and int(db_lotsize) > 0:
      return int(db_lotsize)
    today_dt = ref_today or datetime.date.today()
    return SENSEX_LOT_POST_ROLLOVER if today_dt >= SENSEX_LOT_ROLLOVER_DATE else SENSEX_LOT_PRE_ROLLOVER
  if db_lotsize is not None and int(db_lotsize) > 0:
    return int(db_lotsize)
  return 1


# --- DAILY TARGETS AUTO-LOADER (populated by morning_launch.py) ---
DAILY_TARGETS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "daily_targets.json")
DAILY_TARGETS_LOADED = False
DAILY_OPTIONS_LOADED = False
DAILY_EQUITY_LOADED = False
DAILY_EQUITY_PDH_PDL = {}


def load_daily_targets(path=DAILY_TARGETS_PATH):
  """Overrides daily strikes/watchlist/regime from daily_targets.json if dated for today."""
  global UNDERLYING, EXCHANGE, QTY, CANDIDATE_STRIKES, SYMBOL, EQUITY_WATCHLIST, EQUITY_DIRECTION
  global DAILY_TARGETS_LOADED, DAILY_OPTIONS_LOADED, DAILY_EQUITY_LOADED, DAILY_EQUITY_PDH_PDL
  DAILY_TARGETS_LOADED = False
  DAILY_OPTIONS_LOADED = False
  DAILY_EQUITY_LOADED = False
  DAILY_EQUITY_PDH_PDL = {}
  if not os.path.isfile(path):
    return False
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
    if not isinstance(data, dict):
      return False
    today_str = datetime.date.today().strftime("%Y-%m-%d")
    if data.get("date") != today_str:
      return False

    opts = data.get("options") or {}
    strikes = opts.get("candidate_strikes")
    if isinstance(strikes, list) and strikes:
      CANDIDATE_STRIKES = [str(s).strip() for s in strikes if str(s).strip()]
      if CANDIDATE_STRIKES:
        SYMBOL = CANDIDATE_STRIKES[0]
        DAILY_OPTIONS_LOADED = True
    if DAILY_OPTIONS_LOADED:
      underlying_val = opts.get("underlying") or opts.get("index")
      if underlying_val:
        UNDERLYING = str(underlying_val).strip().upper()
      if opts.get("exchange"):
        EXCHANGE = str(opts["exchange"]).strip().upper()
      elif UNDERLYING == "SENSEX":
        EXCHANGE = "BFO"
      elif UNDERLYING == "NIFTY":
        EXCHANGE = "NFO"
      if not underlying_val:
        UNDERLYING = "SENSEX" if EXCHANGE == "BFO" else "NIFTY"
      exp_ref = opts.get("expiry") or SYMBOL
      raw_qty = opts.get("qty")
      if UNDERLYING in ("SENSEX", "NIFTY"):
        QTY = get_lot_size(UNDERLYING, expiry_date=exp_ref, db_lotsize=raw_qty)
      elif raw_qty and int(raw_qty) > 0:
        QTY = int(raw_qty)

    eq = data.get("equity") or {}
    wl = eq.get("watchlist")
    if isinstance(wl, list) and wl:
      EQUITY_WATCHLIST = [str(s).strip().upper() for s in wl if str(s).strip()]
      DAILY_EQUITY_LOADED = True
    eq_dir = str(eq.get("direction", "")).strip().upper()
    if eq_dir in ("LONG", "SHORT", "BOTH"):
      EQUITY_DIRECTION = eq_dir
    pdh_pdl = eq.get("pdh_pdl")
    if isinstance(pdh_pdl, dict):
      DAILY_EQUITY_PDH_PDL = pdh_pdl

    DAILY_TARGETS_LOADED = DAILY_OPTIONS_LOADED or DAILY_EQUITY_LOADED
    return DAILY_TARGETS_LOADED
  except Exception:
    return False


load_daily_targets()

