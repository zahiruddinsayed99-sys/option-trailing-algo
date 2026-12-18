import argparse
import datetime
import json
import os
import sqlite3
import sys
import time
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import broker_adapter
import config

OPENALGO_DB_PATH = os.path.expanduser("~/trading-projects/openalgo/db/openalgo.db")
ACTIVE_OPTIONS_CONFIG_PATH = os.path.join(
    REPO_ROOT, "logs", "active_options_config.json"
)


def _save_active_options_config(result: dict, path: str = None) -> None:
    """Persists selected index, exchange, lot_size, and candidate_strikes atomically for v3_momentum_engine."""
    target_path = path or ACTIVE_OPTIONS_CONFIG_PATH
    if not result or not result.get("candidate_strikes"):
        return
    out_dir = os.path.dirname(target_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    now = datetime.datetime.now()
    payload = {
        "date": now.strftime("%Y-%m-%d"),
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "index": result.get("underlying") or result.get("index"),
        "underlying": result.get("underlying") or result.get("index"),
        "exchange": result.get("exchange"),
        "lot_size": int(result.get("lotsize") or result.get("qty") or 0),
        "qty": int(result.get("qty") or result.get("lotsize") or 0),
        "expiry": result.get("expiry"),
        "dte": result.get("dte"),
        "direction": result.get("direction"),
        "spot": result.get("spot"),
        "candidate_strikes": list(result.get("candidate_strikes") or []),
    }
    tmp_path = f"{target_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp_path, target_path)
    print(f"[SAVED] Active options config written to {target_path}")


def _parse_expiry_date(expiry_str: str):
    """Parses OpenAlgo symtoken expiry formats like '26-NOV-26' or '2026-11-26'."""
    if not expiry_str:
        return None
    for fmt in ("%d-%b-%y", "%d-%b-%Y", "%Y-%m-%d", "%d%b%y"):
        try:
            return datetime.datetime.strptime(expiry_str.strip().upper(), fmt).date()
        except ValueError:
            continue
    return None


def _open_symtoken_ro(db_path: str):
    """Opens OpenAlgo SQLite DB in read-only mode, with immutable fallback for WSL/9p locks."""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.execute("SELECT 1 FROM symtoken LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        return sqlite3.connect(f"file:{db_path}?immutable=1", uri=True)


def _query_index_expiries(conn, index_name: str, exchange: str, today: datetime.date):
    """Returns sorted list of (expiry_date, expiry_str, lot_size) for upcoming expiries."""
    rows = conn.execute(
        """
        SELECT DISTINCT expiry, lotsize
        FROM symtoken
        WHERE exchange = ? AND name = ? AND instrumenttype IN ('CE', 'PE')
        """,
        (exchange, index_name),
    ).fetchall()
    parsed = {}
    for exp_str, lotsize in rows:
        exp_dt = _parse_expiry_date(exp_str)
        if exp_dt is not None and exp_dt >= today:
            lot = config.get_lot_size(index_name, expiry_date=exp_dt, db_lotsize=lotsize, ref_today=today)
            if exp_dt not in parsed or lot > 0:
                parsed[exp_dt] = (exp_str, lot)
    return [(dt, parsed[dt][0], parsed[dt][1]) for dt in sorted(parsed)]


def resolve_active_index(db_path: str = OPENALGO_DB_PATH, min_dte: int = 2, today: datetime.date = None) -> dict:
    """Selects SENSEX (BFO) if nearest expiry DTE >= min_dte, else rotates to NIFTY (NFO)."""
    ref_today = today or datetime.date.today()
    min_dte = int(min_dte)

    def _fallback(underlying: str, sensex_dte=None, sensex_exp=None, rotated: bool = False):
        is_sensex = underlying == "SENSEX"
        return {
            "underlying": underlying,
            "exchange": "BFO" if is_sensex else "NFO",
            "spot_symbol": underlying,
            "spot_exchange": "BSE_INDEX" if is_sensex else "NSE_INDEX",
            "lot_size": config.get_lot_size(underlying, ref_today=ref_today),
            "expiry": None,
            "expiry_date": None,
            "dte": None,
            "sensex_dte": sensex_dte,
            "sensex_expiry": sensex_exp,
            "rotated": rotated,
            "min_dte": min_dte,
        }

    if not db_path or not os.path.isfile(db_path):
        print(f"[WARNING] OpenAlgo DB not found at {db_path}; defaulting to SENSEX (BFO).")
        return _fallback("SENSEX")

    conn = _open_symtoken_ro(db_path)
    try:
        sensex_expiries = _query_index_expiries(conn, "SENSEX", "BFO", ref_today)
        nifty_expiries = _query_index_expiries(conn, "NIFTY", "NFO", ref_today)
    finally:
        conn.close()

    sensex_dte = None
    sensex_exp_str = None
    if sensex_expiries:
        s_dt, sensex_exp_str, s_lot = sensex_expiries[0]
        sensex_dte = (s_dt - ref_today).days
        if sensex_dte >= min_dte:
            return {
                "underlying": "SENSEX",
                "exchange": "BFO",
                "spot_symbol": "SENSEX",
                "spot_exchange": "BSE_INDEX",
                "lot_size": config.get_lot_size("SENSEX", expiry_date=s_dt, db_lotsize=s_lot, ref_today=ref_today),
                "expiry": sensex_exp_str,
                "expiry_date": s_dt,
                "dte": sensex_dte,
                "sensex_dte": sensex_dte,
                "sensex_expiry": sensex_exp_str,
                "rotated": False,
                "min_dte": min_dte,
            }

    eligible_nifty = [e for e in nifty_expiries if (e[0] - ref_today).days >= min_dte]
    chosen_nifty = eligible_nifty[0] if eligible_nifty else (nifty_expiries[-1] if nifty_expiries else None)
    if chosen_nifty:
        n_dt, n_exp_str, n_lot = chosen_nifty
        n_dte = (n_dt - ref_today).days
        return {
            "underlying": "NIFTY",
            "exchange": "NFO",
            "spot_symbol": "NIFTY",
            "spot_exchange": "NSE_INDEX",
            "lot_size": config.get_lot_size("NIFTY", expiry_date=n_dt, db_lotsize=n_lot, ref_today=ref_today),
            "expiry": n_exp_str,
            "expiry_date": n_dt,
            "dte": n_dte,
            "sensex_dte": sensex_dte,
            "sensex_expiry": sensex_exp_str,
            "rotated": True,
            "min_dte": min_dte,
        }

    if sensex_expiries:
        s_dt, sensex_exp_str, s_lot = sensex_expiries[0]
        return {
            "underlying": "SENSEX",
            "exchange": "BFO",
            "spot_symbol": "SENSEX",
            "spot_exchange": "BSE_INDEX",
            "lot_size": config.get_lot_size("SENSEX", expiry_date=s_dt, db_lotsize=s_lot, ref_today=ref_today),
            "expiry": sensex_exp_str,
            "expiry_date": s_dt,
            "dte": sensex_dte,
            "sensex_dte": sensex_dte,
            "sensex_expiry": sensex_exp_str,
            "rotated": False,
            "min_dte": min_dte,
        }

    return _fallback("NIFTY", sensex_dte=sensex_dte, sensex_exp=sensex_exp_str, rotated=True)


def _get_expiry_strikes(
    index_name: str,
    opt_type: str,
    spot: float,
    auto: bool = False,
    target_expiry_date: datetime.date = None,
):
    """Queries local OpenAlgo SQLite symtoken table with 0-DTE expiry guardrail."""
    exchange = "BFO" if index_name == "SENSEX" else "NFO"
    if not os.path.isfile(OPENALGO_DB_PATH):
        print(f"[ERROR] OpenAlgo SQLite master database not found at {OPENALGO_DB_PATH}")
        return exchange, None, 0, []

    now = datetime.datetime.now()
    today = now.date()
    min_valid_date = today + datetime.timedelta(days=1) if now.time() >= datetime.time(15, 30) else today

    # Read-only URI mode prevents SQLite lock contention with live OpenAlgo server
    conn = _open_symtoken_ro(OPENALGO_DB_PATH)
    try:
        rows = conn.execute(
            """
            SELECT symbol, strike, expiry, lotsize
            FROM symtoken
            WHERE exchange = ? AND name = ? AND instrumenttype = ? AND symbol LIKE ?
            """,
            (exchange, index_name, opt_type, f"{index_name}%{opt_type}"),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return exchange, None, 0, []

    valid_rows = []
    for sym, strike, exp_str, lotsize in rows:
        exp_dt = _parse_expiry_date(exp_str)
        if exp_dt is not None and exp_dt >= min_valid_date and strike is not None:
            valid_rows.append((exp_dt, exp_str, float(strike), sym, int(lotsize or 1)))

    if not valid_rows:
        return exchange, None, 0, []

    distinct_expiries = sorted(set(r[0] for r in valid_rows))
    if target_expiry_date is not None and target_expiry_date in distinct_expiries:
        selected_exp = target_expiry_date
    else:
        selected_exp = distinct_expiries[0]

    # 0-DTE Expiry-Day Gamma/Theta Guardrail
    if selected_exp == today:
        min_cap = getattr(config, "MIN_CAPITAL_PER_LOT", 4000.0)
        max_cap = getattr(config, "MAX_CAPITAL_PER_LOT", 5500.0)
        is_expiry_day = getattr(config, "IS_EXPIRY_DAY", False)
        print(f"\n[0-DTE EXPIRY WARNING] Nearest expiry ({selected_exp}) is TODAY!")
        if is_expiry_day:
            print(f"  IS_EXPIRY_DAY=TRUE is active (Band: ₹{min_cap:,.0f}-₹{max_cap:,.0f}/lot); watch for 0-DTE spreads & gamma.")
        else:
            print(
                f"  On 0-DTE, ₹{min_cap/1000:.1f}K-₹{max_cap/1000:.1f}K/lot forces Deep ITM/ATM strikes "
                "with wide spreads & extreme gamma."
            )
        if len(distinct_expiries) > 1:
            next_exp = distinct_expiries[1]
            if auto:
                if not is_expiry_day:
                    selected_exp = next_exp
                    print(f"  [AUTO] Switching to Next-Week Expiry ({next_exp}).")
            else:
                choice = input(f"  Switch to Next-Week Expiry ({next_exp})? [Y/n]: ").strip().lower()
                if choice != "n":
                    selected_exp = next_exp
        else:
            print("  [NOTE] No further expiry contracts found in DB; proceeding with today's 0-DTE expiry.")

    expiry_rows = [r for r in valid_rows if r[0] == selected_exp]
    selected_exp_str = expiry_rows[0][1]
    lotsize = config.get_lot_size(index_name, expiry_date=selected_exp, db_lotsize=expiry_rows[0][4])

    # Start near ATM/1-strike OTM and scan 12 strikes outward in one single batch
    otm_offset = 100 if index_name == "SENSEX" else 50
    if opt_type == "CE":
        filtered = [r for r in expiry_rows if r[2] >= (spot + otm_offset)]
        filtered.sort(key=lambda x: x[2])
    else:
        filtered = [r for r in expiry_rows if r[2] <= (spot - otm_offset)]
        filtered.sort(key=lambda x: x[2], reverse=True)

    candidates = [(r[3], r[2], r[1], lotsize) for r in filtered[:12]]
    return exchange, selected_exp_str, lotsize, candidates


def _fetch_multiquotes_direct(candidates, exchange):
    """Calls OpenAlgo /api/v1/multiquotes via stdlib urllib with a 6-second timeout."""
    host = getattr(config, "OPENALGO_HOST", "http://127.0.0.1:5000").rstrip("/")
    api_key = getattr(config, "OPENALGO_API_KEY", "")
    url = f"{host}/api/v1/multiquotes"
    body = json.dumps({
        "apikey": api_key,
        "symbols": [{"symbol": r[0], "exchange": exchange} for r in candidates],
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=6) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    mq_map = {}
    if isinstance(data, dict):
        for item in data.get("results", []):
            if isinstance(item, dict) and item.get("symbol") and isinstance(item.get("data"), dict):
                mq_map[item["symbol"]] = item["data"]
    return mq_map


def _fetch_spot_price(
    index_name: str,
    broker=None,
    spot_symbol: str = None,
    spot_exchange: str = None,
) -> float:
    """Fetches live spot price strictly via OpenAlgo index exchanges (BSE_INDEX / NSE_INDEX)."""
    sym = spot_symbol or index_name
    exch = spot_exchange or ("BSE_INDEX" if index_name == "SENSEX" else "NSE_INDEX")
    own_broker = False
    if broker is None:
        broker = broker_adapter.BrokerAdapter()
        own_broker = True
    try:
        q = broker.get_quote(sym, exch, advance_sim=False)
        if q and float(q.get("ltp", 0) or 0) > 0:
            return float(q["ltp"])
    except Exception:
        pass
    finally:
        if own_broker:
            broker.shutdown()
    fallback_spot = 84350.0 if index_name == "SENSEX" else 26100.0
    print(f"[SPOT WARNING] Live {sym} ({exch}) spot unavailable; falling back to {fallback_spot:.2f}.")
    return fallback_spot


def _build_screener_result(
    underlying: str,
    opt_type: str,
    exchange: str,
    spot_symbol: str,
    spot_exchange: str,
    expiry_str,
    dte,
    lotsize: int,
    spot: float,
    candidate_strikes: list,
    live_quotes_ok: bool,
) -> dict:
    return {
        "index": underlying,
        "underlying": underlying,
        "direction": opt_type,
        "exchange": exchange,
        "spot_symbol": spot_symbol,
        "spot_exchange": spot_exchange,
        "expiry": expiry_str,
        "dte": dte,
        "lotsize": lotsize,
        "qty": lotsize,
        "spot": spot,
        "candidate_strikes": candidate_strikes,
        "live_quotes_ok": live_quotes_ok,
    }


def _load_cached_index_levels(index_name: str, cache_path: str = None, today: datetime.date = None) -> dict:
    """Loads prior-day PDH/PDL levels for `index_name` from logs/pdh_pdl_cache.json if present."""
    path = cache_path or os.path.join(REPO_ROOT, "logs", "pdh_pdl_cache.json")
    if not path or not os.path.isfile(path):
        return {}
    ref_today = (today or datetime.date.today()).strftime("%Y-%m-%d")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        day_entry = data.get(ref_today)
        if isinstance(day_entry, dict):
            idx_entry = day_entry.get(index_name.upper())
            if isinstance(idx_entry, dict):
                return dict(idx_entry)
    except Exception:
        pass
    return {}


def resolve_regime_direction(default: str = "PE", regime_path: str = None, today: datetime.date = None) -> str:
    """Reads today's market_regime_state.json if available to infer CE/PE when opt_type='AUTO'."""
    target = regime_path or getattr(config, "MARKET_REGIME_STATE_PATH", None)
    if not target or not os.path.isfile(target):
        return default
    ref_today = (today or datetime.date.today()).strftime("%Y-%m-%d")
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("date") != ref_today:
            return default
        reg = str(data.get("regime") or data.get("market_regime") or "").strip().upper()
        if "BULL" in reg:
            return "CE"
        if "BEAR" in reg:
            return "PE"
    except Exception:
        pass
    return default


def resolve_market_structure_direction(
    *,
    equity_regime: str = "SIDEWAYS",
    avg_move_pct: float = 0.0,
    spot: float = 0.0,
    pdh: float = 0.0,
    pdl: float = 0.0,
    prev_close: float = 0.0,
    intraday_candles: list = None,
    trend_threshold_pct: float = None,
    regime_path: str = None,
    today: datetime.date = None,
    default: str = "PE",
) -> tuple[str, str]:
    """
    Resolves CE/PE options bias using Sensex-30 breadth when directional, or index market structure
    (spot vs PDH/PDL, prior close/midpoint, intraday candle trend, and today's regime state) when SIDEWAYS.
    Returns (direction, reason).
    """
    reg_u = str(equity_regime or "SIDEWAYS").strip().upper()
    thresh = float(
        trend_threshold_pct
        if trend_threshold_pct is not None
        else getattr(config, "MARKET_TREND_THRESHOLD_PCT", 0.30)
    )
    if reg_u == "BULLISH" or float(avg_move_pct or 0.0) >= thresh:
        return "CE", f"breadth_bullish({avg_move_pct:+.3f}%)"
    if reg_u == "BEARISH" or float(avg_move_pct or 0.0) <= -thresh:
        return "PE", f"breadth_bearish({avg_move_pct:+.3f}%)"

    score = 0
    reasons = []
    spot_f = float(spot or 0.0)
    pdh_f = float(pdh or 0.0)
    pdl_f = float(pdl or 0.0)
    prev_c = float(prev_close or 0.0)

    if spot_f > 0.0 and pdh_f > 0.0 and pdl_f > 0.0 and pdh_f >= pdl_f:
        if spot_f > pdh_f:
            score += 2
            reasons.append(f"spot_gt_pdh({spot_f:.2f}>{pdh_f:.2f})")
        elif spot_f < pdl_f:
            score -= 2
            reasons.append(f"spot_lt_pdl({spot_f:.2f}<{pdl_f:.2f})")
        else:
            pd_mid = (pdh_f + pdl_f) * 0.5
            if spot_f > pd_mid:
                score += 1
                reasons.append("spot_gt_pd_mid")
            elif spot_f < pd_mid:
                score -= 1
                reasons.append("spot_lt_pd_mid")

    if spot_f > 0.0 and prev_c > 0.0:
        if spot_f > prev_c:
            score += 1
            reasons.append("spot_gt_prev_close")
        elif spot_f < prev_c:
            score -= 1
            reasons.append("spot_lt_prev_close")

    bars = list(intraday_candles or [])
    if len(bars) >= 2:
        try:
            first_o = float(bars[0].get("open") or bars[0].get("close") or 0.0)
            last_c = float(bars[-1].get("close") or 0.0)
            hi = max(float(b.get("high") or last_c) for b in bars)
            lo = min(float(b.get("low") or last_c) for b in bars)
            mid = (hi + lo) * 0.5
            if first_o > 0.0 and last_c > 0.0:
                if last_c > first_o and last_c >= mid:
                    score += 1
                    reasons.append("intraday_bullish_structure")
                elif last_c < first_o and last_c <= mid:
                    score -= 1
                    reasons.append("intraday_bearish_structure")
        except Exception:
            pass

    reg_dir = resolve_regime_direction(default="NONE", regime_path=regime_path, today=today)
    if reg_dir == "CE":
        score += 1
        reasons.append("regime_state_bull")
    elif reg_dir == "PE":
        score -= 1
        reasons.append("regime_state_bear")

    if score > 0:
        return "CE", "structure:" + "+".join(reasons)
    if score < 0:
        return "PE", "structure:" + "+".join(reasons)

    if spot_f > 0.0 and prev_c > 0.0:
        return ("CE" if spot_f >= prev_c else "PE"), "tie_break_prev_close"
    if reasons:
        return default, "structure_neutral_default"
    return ("CE" if float(avg_move_pct or 0.0) >= 0.0 else "PE"), "fallback_breadth_sign"


def screen_strikes(index_name: str = None, opt_type: str = "PE", spot: float = None, auto: bool = False, broker=None):
    """Screens up to 4 OTM strikes in the target capital band and returns structured result dict."""
    raw_opt = (opt_type or "PE").strip().upper()
    if raw_opt != "AUTO" and raw_opt not in ("CE", "PE"):
        print(f"[ERROR] Unsupported direction '{raw_opt}'. Use CE, PE, or AUTO.")
        return None

    min_dte = int(getattr(config, "MIN_DTE", 2))
    auto_rotation = getattr(config, "AUTO_INDEX_ROTATION", True)
    raw_idx = index_name.strip().upper() if isinstance(index_name, str) and index_name.strip() else "AUTO"

    resolved = None
    if raw_idx == "AUTO":
        if auto_rotation:
            resolved = resolve_active_index(OPENALGO_DB_PATH, min_dte=min_dte)
            idx_in = resolved["underlying"]
            spot_symbol = resolved["spot_symbol"]
            spot_exchange = resolved["spot_exchange"]
            s_dte_disp = str(resolved["sensex_dte"]) if resolved["sensex_dte"] is not None else "N/A"
            if resolved["rotated"]:
                print(
                    f"[INDEX ROTATION] SENSEX DTE={s_dte_disp} (< {min_dte}) -> "
                    f"Switched to {idx_in} ({resolved['exchange']} | Expiry: {resolved['expiry']} | "
                    f"{resolved['dte']} DTE | Lot: {resolved['lot_size']})"
                )
            else:
                print(
                    f"[INDEX ROTATION] SENSEX DTE={s_dte_disp} (>= {min_dte}) -> "
                    f"Active: {idx_in} ({resolved['exchange']} | Expiry: {resolved['expiry']} | "
                    f"{resolved['dte']} DTE | Lot: {resolved['lot_size']})"
                )
        else:
            idx_in = getattr(config, "PRIMARY_INDEX", "SENSEX")
            spot_symbol = idx_in
            spot_exchange = "BSE_INDEX" if idx_in == "SENSEX" else "NSE_INDEX"
            print(f"[INDEX SELECTION] AUTO_INDEX_ROTATION=False -> Active: {idx_in}")
    elif raw_idx in ("SENSEX", "NIFTY"):
        idx_in = raw_idx
        spot_symbol = idx_in
        spot_exchange = "BSE_INDEX" if idx_in == "SENSEX" else "NSE_INDEX"
        exch_disp = "BFO" if idx_in == "SENSEX" else "NFO"
        print(f"[INDEX SELECTION] Manual index={idx_in} ({exch_disp})")
    else:
        print(f"[ERROR] Unsupported index '{raw_idx}'. Use AUTO, SENSEX, or NIFTY.")
        return None

    if spot is None or spot <= 0:
        spot = _fetch_spot_price(idx_in, broker=broker, spot_symbol=spot_symbol, spot_exchange=spot_exchange)
        print(f"[SPOT AUTO-FETCH] {idx_in} Spot: {spot:.2f}")

    if raw_opt == "AUTO":
        cached_lvl = _load_cached_index_levels(idx_in)
        pdh_val = float(cached_lvl.get("pdh") or 0.0)
        pdl_val = float(cached_lvl.get("pdl") or 0.0)
        prev_c_val = float(cached_lvl.get("prev_close") or 0.0)
        intraday_bars = []
        if broker is not None and not (getattr(broker, "is_rate_limited", None) and broker.is_rate_limited()):
            today_str = datetime.date.today().strftime("%Y-%m-%d")
            if (pdh_val <= 0 or pdl_val <= 0) and hasattr(broker, "fetch_multi_day_history"):
                try:
                    d_bars = broker.fetch_multi_day_history(spot_symbol, spot_exchange, interval="D", lookback_days=5) or []
                    prior_bars = [b for b in d_bars if not str(b.get("timestamp", "")).startswith(today_str)]
                    if prior_bars:
                        pdh_val = float(prior_bars[-1].get("high") or 0.0)
                        pdl_val = float(prior_bars[-1].get("low") or 0.0)
                        prev_c_val = float(prior_bars[-1].get("close") or 0.0)
                except Exception:
                    pass
            if hasattr(broker, "fetch_intraday_history"):
                try:
                    intraday_bars = broker.fetch_intraday_history(spot_symbol, spot_exchange, "3m", today_str, today_str) or []
                except Exception:
                    intraday_bars = []
        opt_in, bias_why = resolve_market_structure_direction(
            spot=spot,
            pdh=pdh_val,
            pdl=pdl_val,
            prev_close=prev_c_val,
            intraday_candles=intraday_bars,
        )
        print(f"[AUTO DIRECTION] Resolved {opt_in} ({bias_why})")
    else:
        opt_in = raw_opt

    t0 = time.perf_counter()
    target_exp_dt = resolved["expiry_date"] if resolved else None
    exchange, expiry_str, lotsize, candidates = _get_expiry_strikes(
        idx_in,
        opt_in,
        spot,
        auto=auto,
        target_expiry_date=target_exp_dt,
    )
    db_elapsed = time.perf_counter() - t0

    exp_dt = _parse_expiry_date(expiry_str)
    lotsize = config.get_lot_size(
        idx_in,
        expiry_date=exp_dt or expiry_str,
        db_lotsize=lotsize if lotsize > 0 else (resolved["lot_size"] if resolved else None),
    )
    dte = (exp_dt - datetime.date.today()).days if exp_dt else (resolved["dte"] if resolved else None)

    if not candidates:
        print(f"[ERROR] No active {idx_in} {opt_in} contracts found in {OPENALGO_DB_PATH}.")
        return _build_screener_result(
            idx_in, opt_in, exchange, spot_symbol, spot_exchange, expiry_str, dte, lotsize, spot, [], False
        )

    min_cap = getattr(config, "MIN_CAPITAL_PER_LOT", 4000.0)
    max_cap = getattr(config, "MAX_CAPITAL_PER_LOT", 5500.0)
    min_prem = min_cap / lotsize
    max_prem = max_cap / lotsize

    print(
        f"\n[DB LOOKUP: {db_elapsed:.3f}s] {idx_in} ({exchange}) | Expiry: {expiry_str} ({dte} DTE) | Lot: {lotsize} | "
        f"Band (₹{min_cap:.0f}-₹{max_cap:.0f}/lot): ₹{min_prem:.2f}-₹{max_prem:.2f} | "
        f"Checking {len(candidates)} OTM strikes...\n"
    )

    if getattr(config, "MODE", "OPENALGO").upper() == "SIMULATION":
        mid_prem = round((min_prem + max_prem) / 2.0, 2)
        mq_map = {}
        for i, (sym, _, _, _) in enumerate(candidates):
            sim_ltp = max(10.0, round(mid_prem + (2 - i) * (mid_prem * 0.10), 2))
            mq_map[sym] = {
                "ltp": sim_ltp,
                "bid": round(sim_ltp - 0.15, 2),
                "ask": round(sim_ltp + 0.15, 2),
            }
    else:
        own_broker = False
        active_broker = broker
        if active_broker is None:
            active_broker = broker_adapter.BrokerAdapter()
            own_broker = True
        try:
            mq_map = active_broker.get_multiquotes([r[0] for r in candidates], exchange=exchange)
        except Exception as e:
            print(f"[ERROR] OpenAlgo multiquotes failed or timed out: {e}")
            print("[TIP] Verify OpenAlgo server is running at http://127.0.0.1:5000 and logged in.")
            return _build_screener_result(
                idx_in, opt_in, exchange, spot_symbol, spot_exchange, expiry_str, dte, lotsize, spot, [], False
            )
        finally:
            if own_broker:
                active_broker.shutdown()

    if not mq_map:
        print(f"[ERROR] OpenAlgo returned empty quotes for {exchange}. Restart OpenAlgo to refresh {exchange} master contracts.")
        return _build_screener_result(
            idx_in, opt_in, exchange, spot_symbol, spot_exchange, expiry_str, dte, lotsize, spot, [], False
        )

    sweet_spots = []
    all_valid = []
    valid_quote_count = 0
    allow_no_depth_fallback = bool(getattr(config, "OPTIONS_ALLOW_NO_DEPTH_FALLBACK", True))

    print(f"{'SYMBOL':<24} | {'STRIKE':<8} | {'LTP':<8} | {'CAPITAL/LOT':<11} | {'SPREAD':<7} | STATUS")
    print("-" * 82)

    for sym, strike, expiry, lot in candidates:
        d = mq_map.get(sym)
        if not d:
            continue

        ltp = float(d.get("ltp", 0) or 0)
        bid = float(d.get("bid", 0) or 0)
        ask = float(d.get("ask", 0) or 0)
        if ltp <= 0:
            continue
        valid_quote_count += 1

        valid_depth = bid > 0 and ask > 0 and ask >= bid
        spread = round(ask - bid, 2) if valid_depth else 999.0
        cap_per_lot = ltp * lot
        eff_max_spread = round(ltp * 0.005, 2)

        if not valid_depth and not allow_no_depth_fallback:
            status = "NO DEPTH"
        elif cap_per_lot > max_cap:
            status = (
                f"EXPENSIVE (>₹{max_cap/1000:.1f}K)"
                if valid_depth
                else f"EXPENSIVE (>₹{max_cap/1000:.1f}K) [NO_DEPTH_LTP_ONLY]"
            )
        elif cap_per_lot < min_cap:
            status = (
                f"DEEP OTM (<₹{min_cap/1000:.1f}K)"
                if valid_depth
                else f"DEEP OTM (<₹{min_cap/1000:.1f}K) [NO_DEPTH_LTP_ONLY]"
            )
        elif valid_depth and spread > eff_max_spread:
            status = f"WIDE SPREAD (>₹{eff_max_spread:.2f})"
        else:
            status = "SWEET SPOT" if valid_depth else "NO_DEPTH_LTP_ONLY"
            sweet_spots.append(sym)

        if (valid_depth and spread <= eff_max_spread) or (not valid_depth and allow_no_depth_fallback):
            all_valid.append((sym, strike, cap_per_lot))

        spread_disp = f"₹{spread:<6.2f}" if valid_depth else "N/A    "
        print(
            f"{sym:<24} | {int(strike):<8} | ₹{ltp:<7.2f} | ₹{cap_per_lot:<10.0f} | "
            f"{spread_disp} | {status}"
        )

    ladder = []
    print("\n" + "=" * 82)
    if sweet_spots:
        idx_first = next((i for i, x in enumerate(all_valid) if x[0] == sweet_spots[0]), 0)
        ladder = [x[0] for x in all_valid[idx_first : idx_first + 4]]
        print("RECOMMENDED CANDIDATE_STRIKES FOR config.py (WITH AUTO-ROTATION LADDER):")
        print(f"CANDIDATE_STRIKES = {ladder}")
    else:
        print(
            f"[NOTE] No strikes fell inside ₹{min_prem:.2f}–₹{max_prem:.2f} "
            f"(₹{min_cap:.0f}-₹{max_cap:.0f}/lot) with valid depth."
        )
    print("=" * 82 + "\n")

    res = _build_screener_result(
        idx_in,
        opt_in,
        exchange,
        spot_symbol,
        spot_exchange,
        expiry_str,
        dte,
        lotsize,
        spot,
        ladder,
        valid_quote_count > 0,
    )
    _save_active_options_config(res)
    return res


def run_strike_screener():
    parser = argparse.ArgumentParser(description="Pre-Market Option Strike Screener")
    parser.add_argument("--auto", action="store_true", help="Run non-interactively using defaults/CLI args")
    parser.add_argument("--index", default="AUTO", choices=["AUTO", "SENSEX", "NIFTY"])
    parser.add_argument("--direction", default="PE", choices=["CE", "PE"])
    parser.add_argument("--spot", type=float, default=None)
    args, _ = parser.parse_known_args()

    is_auto = args.auto or getattr(config, "AUTO_START", False) or (not sys.stdin.isatty())
    print("\n=== V4.0 INSTANT PRE-MARKET STRIKE SCREENER ===")

    if is_auto:
        return screen_strikes(
            index_name=args.index,
            opt_type=args.direction,
            spot=args.spot,
            auto=True,
        )

    idx_in = input("Index [AUTO / SENSEX / NIFTY] (default AUTO): ").strip().upper() or "AUTO"
    opt_in = input("Direction [CE / PE] (default PE): ").strip().upper() or "PE"
    if idx_in == "AUTO" and getattr(config, "AUTO_INDEX_ROTATION", True):
        resolved_preview = resolve_active_index(OPENALGO_DB_PATH, min_dte=int(getattr(config, "MIN_DTE", 2)))
        preview_idx = resolved_preview["underlying"]
    else:
        preview_idx = getattr(config, "PRIMARY_INDEX", "SENSEX") if idx_in == "AUTO" else idx_in
    default_spot = "84350" if preview_idx == "SENSEX" else "26100"
    spot_str = input(f"Current {preview_idx} Spot Level (Enter for live, or e.g., {default_spot}): ").strip()
    spot = None
    if spot_str:
        try:
            spot = float(spot_str)
        except ValueError:
            print("[ERROR] Invalid spot level.")
            return None

    return screen_strikes(index_name=idx_in, opt_type=opt_in, spot=spot, auto=False)


if __name__ == "__main__":
    run_strike_screener()
