"""Regime-agnostic Sensex-30 Top-4 screener with lazy ATR & PDH/PDL disk caching."""

from __future__ import annotations

import datetime
import json
import os
import sys
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import broker_adapter
import config
from engines.common.feed_health import (
    REST_RATE_LIMIT_LOCK_PATH,
    is_cross_process_rate_limited,
)

IST = ZoneInfo("Asia/Kolkata")
ATR_PERIOD = 14
ATR_EXHAUSTION_MULT = 1.5
DEFAULT_ATR_CACHE_PATH = getattr(
    config, "EQUITY_ATR_CACHE_PATH", os.path.join(REPO_ROOT, "logs", "equity_atr_cache.json")
)
DEFAULT_PDH_PDL_CACHE_PATH = getattr(
    config, "EQUITY_PDH_PDL_CACHE_PATH", os.path.join(REPO_ROOT, "logs", "equity_pdh_pdl_cache.json")
)

# Historical average daily volume baseline for Sensex 30 constituents
SENSEX_30_BASE_VOL = {
    "HDFCBANK": 15000000,
    "ICICIBANK": 12000000,
    "RELIANCE": 8000000,
    "BHARTIARTL": 6000000,
    "LT": 2500000,
    "SBIN": 14000000,
    "INFY": 7000000,
    "AXISBANK": 8500000,
    "KOTAKBANK": 4500000,
    "BAJFINANCE": 1200000,
    "M&M": 3000000,
    "ITC": 13000000,
    "ETERNAL": 25000000,
    "TCS": 2500000,
    "SUNPHARMA": 2500000,
    "TITAN": 1200000,
    "HINDUNILVR": 2000000,
    "TATASTEEL": 30000000,
    "MARUTI": 600000,
    "NTPC": 12000000,
    "ADANIPORTS": 4000000,
    "BEL": 15000000,
    "HCLTECH": 3000000,
    "ULTRACEMCO": 400000,
    "POWERGRID": 11000000,
    "INDIGO": 1000000,
    "ASIANPAINT": 1500000,
    "BAJAJFINSV": 1800000,
    "TECHM": 2200000,
    "TRENT": 1000000,
}


def _extract_prev_close(q: dict) -> float:
    """Safely extracts prior close across OpenAlgo/Fyers field variations."""
    return float(
        q.get("prev_close")
        or q.get("prevclose")
        or q.get("close")
        or q.get("open")
        or 0
    )


def _compute_rvol(symbol: str, volume: float, now_ist: Optional[datetime.datetime] = None) -> float:
    """Computes time-of-day normalized Relative Volume (RVOL)."""
    now = now_ist or datetime.datetime.now(IST)
    market_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
    if now <= market_open:
        return 1.0

    elapsed_minutes = max(1.0, (now - market_open).total_seconds() / 60.0)
    elapsed_fraction = min(1.0, elapsed_minutes / 375.0)

    base_vol = SENSEX_30_BASE_VOL.get(symbol, 3000000)
    expected_vol = base_vol * elapsed_fraction

    if expected_vol > 0 and volume > 0:
        return round(volume / expected_vol, 2)
    return 1.0


def compute_atr(daily_candles: list, period: int = ATR_PERIOD) -> float:
    """Computes 14-day Average True Range (ATR) from completed daily candles."""
    if not daily_candles or len(daily_candles) < 2:
        return 0.0
    trs = []
    prev_close = None
    for c in daily_candles:
        h = float(c.get("high", 0) or 0)
        l = float(c.get("low", 0) or 0)
        cl = float(c.get("close", 0) or 0)
        if h <= 0 or l <= 0 or cl <= 0:
            continue
        if prev_close is None:
            prev_close = cl
            continue
        tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
        prev_close = cl
    if not trs:
        return 0.0
    window = trs[-int(period):]
    return round(sum(window) / len(window), 4)


def _parse_ts_ist(ts_val):
    if not ts_val:
        return None
    s = str(ts_val).strip()
    try:
        iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.datetime.fromisoformat(iso_s)
        return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d-%m-%Y %H:%M:%S"):
        try:
            return datetime.datetime.strptime(s[:19], fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _read_json_dict(path: str) -> dict:
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: str, payload: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp_path, path)


def load_atr_cache(
    today_date: Optional[datetime.date] = None,
    cache_path: str = DEFAULT_ATR_CACHE_PATH,
) -> Dict[str, dict]:
    """Loads today's cached ATR14 entries from logs/equity_atr_cache.json."""
    ref_day = (today_date or datetime.datetime.now(IST).date()).strftime("%Y-%m-%d")
    data = _read_json_dict(cache_path)
    day_map = data.get(ref_day)
    return dict(day_map) if isinstance(day_map, dict) else {}


def save_atr_cache_entry(
    symbol: str,
    atr14: float,
    today_date: Optional[datetime.date] = None,
    cache_path: str = DEFAULT_ATR_CACHE_PATH,
    source: str = "history",
) -> None:
    if atr14 <= 0.0:
        return
    ref_day = (today_date or datetime.datetime.now(IST).date()).strftime("%Y-%m-%d")
    data = _read_json_dict(cache_path)
    if not isinstance(data.get(ref_day), dict):
        data[ref_day] = {}
    data[ref_day][str(symbol).upper()] = {
        "atr14": round(float(atr14), 4),
        "source": source,
        "updated_at": datetime.datetime.now(IST).isoformat(),
    }
    _write_json_atomic(cache_path, data)


def load_equity_pdh_pdl_cache(
    today_date: Optional[datetime.date] = None,
    cache_path: str = DEFAULT_PDH_PDL_CACHE_PATH,
) -> Dict[str, dict]:
    """Loads today's equity PDH/PDL map from logs/equity_pdh_pdl_cache.json."""
    ref_day = (today_date or datetime.datetime.now(IST).date()).strftime("%Y-%m-%d")
    data = _read_json_dict(cache_path)
    day_map = data.get(ref_day)
    return dict(day_map) if isinstance(day_map, dict) else {}


def seed_pdh_pdl_cache(
    pdh_pdl_map: Dict[str, dict],
    today_date: Optional[datetime.date] = None,
    cache_path: str = DEFAULT_PDH_PDL_CACHE_PATH,
) -> Dict[str, dict]:
    """Persists Top-4 equity PDH/PDL entries cleanly into logs/equity_pdh_pdl_cache.json."""
    if not isinstance(pdh_pdl_map, dict) or not pdh_pdl_map:
        return {}
    ref_day = (today_date or datetime.datetime.now(IST).date()).strftime("%Y-%m-%d")
    data = _read_json_dict(cache_path)
    if not isinstance(data.get(ref_day), dict):
        data[ref_day] = {}
    seeded = {}
    for sym, entry in pdh_pdl_map.items():
        if not isinstance(entry, dict):
            continue
        pdh = float(entry.get("pdh", 0.0) or 0.0)
        pdl = float(entry.get("pdl", 0.0) or 0.0)
        if pdh > 0.0 and pdl > 0.0 and pdh >= pdl:
            rec = {
                "pdh": round(pdh, 2),
                "pdl": round(pdl, 2),
                "prev_ts": str(entry.get("prev_ts") or ""),
                "source": str(entry.get("source") or "seed"),
                "updated_at": datetime.datetime.now(IST).isoformat(),
            }
            data[ref_day][str(sym).upper()] = rec
            seeded[str(sym).upper()] = rec
    if seeded:
        _write_json_atomic(cache_path, data)
    return seeded


def _is_broker_or_lock_rate_limited(broker) -> bool:
    if getattr(broker, "is_rate_limited", None) and broker.is_rate_limited():
        return True
    if getattr(broker, "mode", "").upper() != "SIMULATION" and is_cross_process_rate_limited(
        lock_path=REST_RATE_LIMIT_LOCK_PATH
    ):
        return True
    return False


def _fetch_daily_candles(broker, sym: str, exchange: str, today_date: datetime.date, prev_close: float) -> list:
    """Fetches completed prior daily bars (< today) for ATR & PDH/PDL calculation."""
    if getattr(broker, "mode", "").upper() == "SIMULATION":
        ref = prev_close if prev_close > 0 else 1000.0
        half_rng = round(ref * 0.009, 2)
        bars = []
        for i in range(20, 0, -1):
            d = today_date - datetime.timedelta(days=i)
            bars.append({
                "timestamp": d.strftime("%Y-%m-%d"),
                "open": ref,
                "high": round(ref + half_rng, 2),
                "low": round(ref - half_rng, 2),
                "close": ref,
            })
        return bars

    if _is_broker_or_lock_rate_limited(broker):
        return []

    start_str = (today_date - datetime.timedelta(days=35)).strftime("%Y-%m-%d")
    end_str = today_date.strftime("%Y-%m-%d")
    try:
        raw = broker.fetch_intraday_history(sym, exchange, interval="D", start_date=start_str, end_date=end_str)
    except TypeError:
        raw = broker.fetch_intraday_history(sym, exchange, interval="D")
    except Exception:
        return []

    today_str = today_date.strftime("%Y-%m-%d")
    completed = []
    for c in (raw or []):
        ts = str(c.get("timestamp", ""))
        if ts.startswith(today_str):
            continue
        if float(c.get("high", 0) or 0) > 0 and float(c.get("low", 0) or 0) > 0:
            completed.append(c)
    return completed


def _extract_pdh_pdl_from_daily(daily_bars: list) -> Optional[Tuple[float, float, str]]:
    if not daily_bars:
        return None
    last_bar = daily_bars[-1]
    pdh = float(last_bar.get("high", 0.0) or 0.0)
    pdl = float(last_bar.get("low", 0.0) or 0.0)
    if pdh > 0.0 and pdl > 0.0 and pdh >= pdl:
        return round(pdh, 2), round(pdl, 2), str(last_bar.get("timestamp", ""))
    return None


def _compute_pre_1015_move(broker, sym: str, exchange: str, quote: dict, prev_close: float, now_ist: datetime.datetime) -> float:
    """Computes the stock's price excursion before 10:15 IST."""
    if (
        now_ist.time() > datetime.time(10, 15)
        and getattr(broker, "mode", "").upper() != "SIMULATION"
        and not _is_broker_or_lock_rate_limited(broker)
    ):
        try:
            today_str = now_ist.date().strftime("%Y-%m-%d")
            bars_3m = broker.fetch_intraday_history(sym, exchange, interval="3m", start_date=today_str, end_date=today_str)
            pre_bars = []
            for b in (bars_3m or []):
                dt_ist = _parse_ts_ist(b.get("timestamp"))
                if dt_ist is not None and dt_ist.date() == now_ist.date() and dt_ist.time() < datetime.time(10, 15):
                    pre_bars.append(b)
            if pre_bars:
                pre_high = max(float(b.get("high", 0) or 0) for b in pre_bars)
                pre_low = min(float(b.get("low", 0) or 0) for b in pre_bars if float(b.get("low", 0) or 0) > 0)
                return max(
                    pre_high - pre_low,
                    abs(pre_high - prev_close),
                    abs(pre_low - prev_close),
                )
        except Exception:
            pass

    ltp = float(quote.get("ltp", 0) or 0)
    day_high = float(quote.get("high", 0) or 0)
    day_low = float(quote.get("low", 0) or 0)
    rng = (day_high - day_low) if (day_high >= day_low > 0) else 0.0
    return max(
        rng,
        abs(day_high - prev_close) if day_high > 0 else 0.0,
        abs(day_low - prev_close) if day_low > 0 else 0.0,
        abs(ltp - prev_close),
    )


def is_atr_exhausted(
    broker,
    sym: str,
    exchange: str,
    quote: dict,
    prev_close: float,
    atr_mult: float = ATR_EXHAUSTION_MULT,
    atr_period: int = ATR_PERIOD,
    now_ist: Optional[datetime.datetime] = None,
    atr_cache_path: Optional[str] = None,
    pdh_pdl_cache_path: Optional[str] = None,
) -> tuple:
    """Returns (exhausted, pre_1015_move, atr14) using lazy ATR cache before REST history."""
    ref_ist = now_ist or datetime.datetime.now(IST)
    sym_u = str(sym).upper()

    atr14 = 0.0
    if atr_cache_path:
        cached = load_atr_cache(ref_ist.date(), cache_path=atr_cache_path).get(sym_u)
        if isinstance(cached, dict):
            atr14 = float(cached.get("atr14", 0.0) or 0.0)

    if atr14 <= 0.0:
        daily_bars = _fetch_daily_candles(broker, sym, exchange, ref_ist.date(), prev_close)
        atr14 = compute_atr(daily_bars, period=atr_period)
        if atr_cache_path and atr14 > 0.0:
            save_atr_cache_entry(sym_u, atr14, today_date=ref_ist.date(), cache_path=atr_cache_path)
        if pdh_pdl_cache_path:
            pd_pair = _extract_pdh_pdl_from_daily(daily_bars)
            if pd_pair is not None:
                pdh, pdl, prev_ts = pd_pair
                seed_pdh_pdl_cache(
                    {sym_u: {"pdh": pdh, "pdl": pdl, "prev_ts": prev_ts, "source": "daily_history"}},
                    today_date=ref_ist.date(),
                    cache_path=pdh_pdl_cache_path,
                )

    if atr14 <= 0.0:
        return False, 0.0, 0.0
    pre_move = _compute_pre_1015_move(broker, sym, exchange, quote, prev_close, ref_ist)
    exhausted = pre_move > (float(atr_mult) * atr14)
    return exhausted, round(pre_move, 2), round(atr14, 2)


def fetch_top4_pdh_pdl(
    broker,
    symbols: List[str],
    exchange: str = "NSE",
    quotes_map: Optional[Dict[str, dict]] = None,
    today_date: Optional[datetime.date] = None,
    cache_path: str = DEFAULT_PDH_PDL_CACHE_PATH,
    atr_cache_path: Optional[str] = None,
) -> Dict[str, dict]:
    """Fetches PDH/PDL for at most Top-4 watchlist stocks (<=4 REST calls) with disk cache."""
    ref_day = today_date or datetime.datetime.now(IST).date()
    cached_day = load_equity_pdh_pdl_cache(ref_day, cache_path=cache_path)
    out: Dict[str, dict] = {}
    rest_calls = 0

    for sym in list(symbols)[:4]:
        sym_u = str(sym).upper()
        if sym_u in cached_day and float(cached_day[sym_u].get("pdh", 0.0) or 0.0) > 0.0:
            out[sym_u] = dict(cached_day[sym_u])
            continue

        if rest_calls >= 4 or _is_broker_or_lock_rate_limited(broker):
            continue

        prev_close = 0.0
        if quotes_map and isinstance(quotes_map.get(sym), dict):
            prev_close = _extract_prev_close(quotes_map[sym])
        daily_bars = _fetch_daily_candles(broker, sym_u, exchange, ref_day, prev_close)
        rest_calls += 1
        if atr_cache_path:
            atr14 = compute_atr(daily_bars, period=ATR_PERIOD)
            if atr14 > 0.0:
                save_atr_cache_entry(sym_u, atr14, today_date=ref_day, cache_path=atr_cache_path)
        pd_pair = _extract_pdh_pdl_from_daily(daily_bars)
        if pd_pair is not None:
            pdh, pdl, prev_ts = pd_pair
            seeded = seed_pdh_pdl_cache(
                {sym_u: {"pdh": pdh, "pdl": pdl, "prev_ts": prev_ts, "source": "history"}},
                today_date=ref_day,
                cache_path=cache_path,
            )
            if sym_u in seeded:
                out[sym_u] = seeded[sym_u]

    return out


def _fetch_sensex30_quotes(broker, symbols: list[str], exchange: str) -> dict:
    """Fetches all Sensex-30 quotes in a single batched broker.get_multiquotes() call."""
    try:
        res = broker.get_multiquotes(symbols, exchange)
        return res if isinstance(res, dict) else {}
    except Exception as e:
        print(f"[SCREENER WARN] Batched multiquotes failed: {e}")
        return {}


def select_trending_sensex_stocks(
    broker,
    return_details: bool = False,
    now_ist: Optional[datetime.datetime] = None,
    atr_cache_path: Optional[str] = None,
    pdh_pdl_cache_path: Optional[str] = None,
):
    """Regime-agnostic Top-4 Sensex-30 screener with lazy ATR cache & Top-4 PDH/PDL seeding."""
    print("\n" + "=" * 84)
    print("   NSE CASH EQUITY LIQUIDITY SWEEP (V2.1) - REGIME-AGNOSTIC TOP-4 SCREENER")
    print("=" * 84)

    ref_ist = now_ist or datetime.datetime.now(IST)
    if ref_ist.tzinfo is None:
        ref_ist = ref_ist.replace(tzinfo=IST)
    else:
        ref_ist = ref_ist.astimezone(IST)

    trend_threshold = getattr(config, "MARKET_TREND_THRESHOLD_PCT", 0.30)
    symbols = getattr(config, "SENSEX_30_SYMBOLS", list(SENSEX_30_BASE_VOL.keys()))
    exchange = getattr(config, "EQUITY_EXCHANGE", "NSE")
    max_ltp = float(getattr(config, "EQUITY_MAX_LTP", 5000.0))
    max_gap_pct = float(getattr(config, "EQUITY_MAX_GAP_PCT", 1.50))
    max_spread_pct = float(getattr(config, "EQUITY_MAX_SPREAD_PCT", 0.10))
    watchlist_size = int(getattr(config, "EQUITY_WATCHLIST_SIZE", 4))

    use_disk_cache = (
        atr_cache_path is not None
        or pdh_pdl_cache_path is not None
        or getattr(broker, "client", None) is not None
        or getattr(broker, "mode", "").upper() == "SIMULATION"
    )
    eff_atr_cache = atr_cache_path or (DEFAULT_ATR_CACHE_PATH if use_disk_cache else None)
    eff_pdh_cache = pdh_pdl_cache_path or (DEFAULT_PDH_PDL_CACHE_PATH if use_disk_cache else None)

    quotes_map = _fetch_sensex30_quotes(broker, symbols, exchange)
    valid_equity_quotes = sum(
        1 for q in quotes_map.values()
        if isinstance(q, dict) and float(q.get("ltp", 0) or 0) > 0
    )

    pct_moves = []
    for sym, q in quotes_map.items():
        if not isinstance(q, dict):
            continue
        ltp = float(q.get("ltp", 0) or 0)
        prev = _extract_prev_close(q)
        if ltp > 0 and prev > 0:
            pct_moves.append(((ltp - prev) / prev) * 100.0)

    if len(pct_moves) < 15:
        print(
            f"[ERROR] Insufficient Sensex-30 breadth ({len(pct_moves)}/30 valid quotes). Standing down."
        )
        if return_details:
            return {
                "regime": "SIDEWAYS",
                "direction": "BOTH",
                "avg_move_pct": 0.0,
                "watchlist": [],
                "valid_quotes": valid_equity_quotes,
                "pdh_pdl": {},
            }
        return "SIDEWAYS", "BOTH", []

    index_pct_change = sum(pct_moves) / len(pct_moves)
    advancers = sum(1 for m in pct_moves if m > 0)
    decliners = sum(1 for m in pct_moves if m < 0)

    if index_pct_change >= trend_threshold:
        regime = "BULLISH"
        direction = "LONG"
    elif index_pct_change <= -trend_threshold:
        regime = "BEARISH"
        direction = "SHORT"
    else:
        regime = "SIDEWAYS"
        direction = "BOTH"

    print(
        f"[MARKET BREADTH] SENSEX-30 ({len(pct_moves)}/30): Avg {index_pct_change:+.2f}% "
        f"| Adv: {advancers} / Dec: {decliners} | Regime: {regime} (Equity Sweep: Regime-Agnostic)"
    )

    enforce_preopen_gap = ref_ist.time() >= datetime.time(9, 8)
    ranked_pool = []

    for sym in symbols:
        q = quotes_map.get(sym)
        if not isinstance(q, dict):
            continue

        ltp = float(q.get("ltp", 0) or 0)
        prev_close = _extract_prev_close(q)
        open_px = float(q.get("open", 0) or 0)
        bid = float(q.get("bid", 0) or 0)
        ask = float(q.get("ask", 0) or 0)
        volume = float(q.get("volume", 0) or 0)

        if ltp <= 0 or prev_close <= 0:
            continue
        if bid <= 0 or ask <= 0 or ask < bid:
            continue

        spread_pct = ((ask - bid) / ltp) * 100.0
        if spread_pct > max_spread_pct:
            continue
        if ltp > max_ltp:
            continue

        gap_pct = abs((open_px - prev_close) / prev_close) * 100.0 if (enforce_preopen_gap and open_px > 0) else 0.0
        if enforce_preopen_gap and open_px > 0 and gap_pct > max_gap_pct:
            continue

        pct_change = ((ltp - prev_close) / prev_close) * 100.0
        rvol = _compute_rvol(sym, volume, now_ist=ref_ist)
        liquidity_score = round((abs(pct_change) + 0.25) * max(rvol, 0.5) / max(spread_pct, 0.01), 2)

        ranked_pool.append({
            "symbol": sym,
            "quote": q,
            "ltp": ltp,
            "prev_close": prev_close,
            "gap_pct": round(gap_pct, 3),
            "pct_change": pct_change,
            "volume": int(volume),
            "rvol": rvol,
            "spread_pct": spread_pct,
            "direction": "BOTH",
            "score": liquidity_score,
        })

    ranked_pool.sort(key=lambda x: x["score"], reverse=True)

    # Lazy ATR exhaustion evaluation ONLY on top-ranked candidates until Top-4 are chosen (0 30-stock bursts)
    top_selected = []
    for item in ranked_pool:
        if len(top_selected) >= watchlist_size:
            break
        sym = item["symbol"]
        exhausted, pre_move, atr14 = is_atr_exhausted(
            broker,
            sym,
            exchange,
            item["quote"],
            item["prev_close"],
            now_ist=ref_ist,
            atr_cache_path=eff_atr_cache,
            pdh_pdl_cache_path=eff_pdh_cache,
        )
        if exhausted:
            print(
                f"[ATR EXHAUSTION FILTER | {sym}] Pre-10:15 move ₹{pre_move:.2f} "
                f"> {ATR_EXHAUSTION_MULT:.1f}x ATR{ATR_PERIOD} (₹{ATR_EXHAUSTION_MULT * atr14:.2f}) — skipping."
            )
            continue
        item["atr14"] = atr14
        top_selected.append(item)

    if not top_selected:
        print(f"\n[NOTE] No Sensex-30 stocks met LTP <= ₹{max_ltp:.0f}, |Gap| <= {max_gap_pct:.2f}%, Spread <= {max_spread_pct:.2f}%.")
        print("=" * 84)
        if return_details:
            return {
                "regime": regime,
                "direction": direction,
                "avg_move_pct": round(index_pct_change, 4),
                "watchlist": [],
                "valid_quotes": valid_equity_quotes,
                "pdh_pdl": {},
            }
        return regime, direction, []

    selected_symbols = [c["symbol"] for c in top_selected]
    pdh_pdl_map = {}
    if eff_pdh_cache:
        pdh_pdl_map = fetch_top4_pdh_pdl(
            broker,
            selected_symbols,
            exchange=exchange,
            quotes_map=quotes_map,
            today_date=ref_ist.date(),
            cache_path=eff_pdh_cache,
            atr_cache_path=eff_atr_cache,
        )

    print(f"\n{'SYMBOL':<14} | {'LTP':>9} | {'% CHG':>7} | {'GAP %':>6} | {'VOLUME':>10} | {'RVOL':>5} | {'SPREAD %':>8} | {'SCORE':>7}")
    print("-" * 84)
    for c in top_selected:
        print(
            f"{c['symbol']:<14} | ₹{c['ltp']:>8.2f} | {c['pct_change']:>+6.2f}% | {c['gap_pct']:>5.2f}% | "
            f"{c['volume']:>10,d} | {c['rvol']:>4.1f}x | {c['spread_pct']:>7.3f}% | {c['score']:>7.2f}"
        )

    print("\n" + "=" * 84)
    print(f"SELECTED TOP {len(selected_symbols)} (REGIME-AGNOSTIC): {selected_symbols}")
    print("=" * 84 + "\n")

    if return_details:
        return {
            "regime": regime,
            "direction": direction,
            "avg_move_pct": round(index_pct_change, 4),
            "watchlist": selected_symbols,
            "valid_quotes": valid_equity_quotes,
            "pdh_pdl": pdh_pdl_map,
            "candidates": [
                {k: v for k, v in c.items() if k != "quote"} for c in top_selected
            ],
        }
    return regime, direction, selected_symbols


if __name__ == "__main__":
    broker = broker_adapter.BrokerAdapter()
    try:
        select_trending_sensex_stocks(broker)
    finally:
        broker.shutdown()
