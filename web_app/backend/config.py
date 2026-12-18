"""V2.4 Pre-Trade Decision Cockpit constants and guardrails."""

from __future__ import annotations

import os
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# OpenAlgo SQLite Symbol Master path (read-only ?mode=ro)
OPENALGO_DB_PATH = os.getenv(
    "OPENALGO_DB_PATH",
    "/home/zahsay/trading-projects/openalgo/db/openalgo.db",
)

# Regime & Routing Thresholds
VIX_THRESHOLD = 16.0
INDEX_SHORT_DTE_MAX = 2
STOCK_MIN_DTE = 4

# Progressive Budget Waterfall (1-Lot Cost in INR)
BUDGET_TIERS_INR: tuple[int, ...] = (6000, 8000, 10000)

# Fixed 11-Row Grid (ATM +/- 5)
ATM_HALF_SPAN = 5

# Stock Option Guardrails
STOCK_MAX_OTM_PCT = 3.5
STOCK_MAX_SPREAD_PCT = 2.5
STOCK_MAX_SPREAD_ABS = 1.50

# Trading Window (IST)
TRADING_WINDOW_START_HHMM = (9, 20)
TRADING_WINDOW_END_HHMM = (14, 45)

# Stage 3 Setup Thresholds
MIN_VOLUME_RATIO = 1.25
MAX_EXTENSION_PCT = 1.2
MAX_SL_PCT = 0.25
MIN_SL_PCT = 0.05
MIN_LATE_ENTRY_RR = 1.25

# Curated 12 Liquid Stocks for V2.4 Momentum Ranker
CURATED_LIQUID_STOCKS: tuple[str, ...] = (
    "RELIANCE",
    "INFY",
    "TCS",
    "HDFCBANK",
    "ICICIBANK",
    "SBIN",
    "AXISBANK",
    "BAJFINANCE",
    "BHARTIARTL",
    "LT",
    "NTPC",
    "SUNPHARMA",
)

INDEX_SPECS: dict[str, dict[str, str | int]] = {
    "NIFTY": {
        "spot_exchange": "NSE_INDEX",
        "opt_exchange": "NFO",
        "default_step": 50,
    },
    "SENSEX": {
        "spot_exchange": "BSE_INDEX",
        "opt_exchange": "BFO",
        "default_step": 100,
    },
}

# TTL Cache Durations (seconds)
TTL_QUOTE_SEC = 3.0
TTL_BATCH_SEC = 5.0
TTL_REGIME_SEC = 15.0
TTL_BARS_SEC = 15.0
TTL_SYMB_MASTER_SEC = 120.0

# V3.0 Freshness, Pricing & Cost Constants
MAX_QUOTE_AGE_SEC = 10.0
MAX_BAR_AGE_SEC = 300.0
RISK_FREE_RATE = 0.065
EST_ROUNDTRIP_CHARGES_RS = 60.0
