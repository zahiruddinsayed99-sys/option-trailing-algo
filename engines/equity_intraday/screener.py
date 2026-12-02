import datetime
import json
import os
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import broker_adapter
import config

IST = ZoneInfo("Asia/Kolkata")
ATR_PERIOD = 14
ATR_EXHAUSTION_MULT = 1.5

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


def _compute_rvol(symbol: str, volume: float) -> float:
    """Computes time-of-day normalized Relative Volume (RVOL)."""
    now = datetime.datetime.now()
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


def _fetch_daily_candles(broker, sym: str, exchange: str, today_date: datetime.date, prev_close: float) -> list:
    """Fetches completed prior daily bars (< today) for ATR calculation."""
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

    if getattr(broker, "is_rate_limited", None) and broker.is_rate_limited():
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
        completed.append(c)
    return completed


def _compute_pre_1015_move(broker, sym: str, exchange: str, quote: dict, prev_close: float, now_ist: datetime.datetime) -> float:
    """Computes the stock's price excursion before 10:15 IST."""
    if (
        now_ist.time() > datetime.time(10, 15)
        and getattr(broker, "mode", "").upper() != "SIMULATION"
        and not (getattr(broker, "is_rate_limited", None) and broker.is_rate_limited())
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
    now_ist: datetime.datetime = None,
) -> tuple:
    """Returns (exhausted, pre_1015_move, atr14) when pre-10:15 move exceeds 1.5x 14-day ATR."""
    ref_ist = now_ist or datetime.datetime.now(IST)
    daily_bars = _fetch_daily_candles(broker, sym, exchange, ref_ist.date(), prev_close)
    atr14 = compute_atr(daily_bars, period=atr_period)
    if atr14 <= 0.0:
        return False, 0.0, 0.0
    pre_move = _compute_pre_1015_move(broker, sym, exchange, quote, prev_close, ref_ist)
    exhausted = pre_move > (float(atr_mult) * atr14)
    return exhausted, round(pre_move, 2), round(atr14, 2)


def _fetch_sensex30_quotes(broker, symbols: list[str], exchange: str) -> dict:
    """Fetches all Sensex-30 quotes in a single batched broker.get_multiquotes() call."""
    try:
        res = broker.get_multiquotes(symbols, exchange)
        return res if isinstance(res, dict) else {}
    except Exception as e:
        print(f"[SCREENER WARN] Batched multiquotes failed: {e}")
        return {}


def select_trending_sensex_stocks(broker, return_details=False):
    """Checks Sensex-30 basket market regime and selects top 3 trending stocks.

    Returns:
        tuple or dict: (regime, direction, selected_symbols) or details dict if return_details=True
    """
    print("\n" + "=" * 84)
    print("   NSE CASH EQUITY INTRADAY MOMENTUM ENGINE (V1.0) - SENSEX 30 SCREENER")
    print("=" * 84)

    trend_threshold = getattr(config, "MARKET_TREND_THRESHOLD_PCT", 0.30)
    symbols = getattr(config, "SENSEX_30_SYMBOLS", list(SENSEX_30_BASE_VOL.keys()))
    exchange = getattr(config, "EQUITY_EXCHANGE", "NSE")
    stock_min_move = getattr(config, "STOCK_MIN_MOVE_PCT", 0.80)
    max_notional = getattr(config, "EQUITY_MAX_NOTIONAL", 25000.0)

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
        print("[TIP] If OpenAlgo was restarted mid-day, restart OpenAlgo cleanly and verify broker login.")
        if return_details:
            return {
                "regime": "SIDEWAYS",
                "direction": "NONE",
                "avg_move_pct": 0.0,
                "watchlist": [],
                "valid_quotes": valid_equity_quotes,
            }
        return "SIDEWAYS", "NONE", []

    index_pct_change = sum(pct_moves) / len(pct_moves)
    advancers = sum(1 for m in pct_moves if m > 0)
    decliners = sum(1 for m in pct_moves if m < 0)

    print(
        f"[MARKET REGIME] SENSEX-30 Basket ({len(pct_moves)}/30): "
        f"Avg Move {index_pct_change:+.2f}% | Adv: {advancers} / Dec: {decliners}"
    )

    if index_pct_change >= trend_threshold:
        regime = "BULLISH"
        direction = "LONG"
    elif index_pct_change <= -trend_threshold:
        regime = "BEARISH"
        direction = "SHORT"
    else:
        regime = "SIDEWAYS"
        direction = "NONE"

    print(f"[REGIME VERDICT] {regime} (Direction: {direction} | Threshold: ±{trend_threshold:.2f}%)")

    if regime == "SIDEWAYS":
        print(f"\n[ACTION REQUIRED] Standing down: SENSEX-30 basket is sideways (< ±{trend_threshold:.2f}%). No trades.")
        print("=" * 84)
        if return_details:
            return {
                "regime": regime,
                "direction": direction,
                "avg_move_pct": round(index_pct_change, 4),
                "watchlist": [],
                "valid_quotes": valid_equity_quotes,
            }
        return regime, direction, []

    max_affordable_price = max_notional / 5.0
    candidates = []

    for sym in symbols:
        q = quotes_map.get(sym)
        if not isinstance(q, dict):
            continue

        ltp = float(q.get("ltp", 0) or 0)
        prev_close = _extract_prev_close(q)
        bid = float(q.get("bid", 0) or 0)
        ask = float(q.get("ask", 0) or 0)
        volume = float(q.get("volume", 0) or 0)

        if ltp <= 0 or prev_close <= 0:
            continue

        if bid <= 0 or ask <= 0 or ask < bid:
            continue

        spread_pct = ((ask - bid) / ltp) * 100.0
        if spread_pct > 0.10:
            continue

        if ltp > max_affordable_price:
            continue

        pct_change = ((ltp - prev_close) / prev_close) * 100.0
        rvol = _compute_rvol(sym, volume)

        if regime == "BULLISH" and pct_change >= stock_min_move:
            exhausted, pre_move, atr14 = is_atr_exhausted(broker, sym, exchange, q, prev_close)
            if exhausted:
                print(
                    f"[ATR EXHAUSTION FILTER | {sym}] Pre-10:15 move ₹{pre_move:.2f} "
                    f"> {ATR_EXHAUSTION_MULT:.1f}x ATR{ATR_PERIOD} (₹{ATR_EXHAUSTION_MULT * atr14:.2f}) — skipping."
                )
                continue
            score = round(pct_change * max(rvol, 0.5), 2)
            candidates.append({
                "symbol": sym,
                "ltp": ltp,
                "pct_change": pct_change,
                "volume": int(volume),
                "rvol": rvol,
                "spread_pct": spread_pct,
                "direction": "LONG",
                "score": score,
            })
        elif regime == "BEARISH" and pct_change <= -stock_min_move:
            exhausted, pre_move, atr14 = is_atr_exhausted(broker, sym, exchange, q, prev_close)
            if exhausted:
                print(
                    f"[ATR EXHAUSTION FILTER | {sym}] Pre-10:15 move ₹{pre_move:.2f} "
                    f"> {ATR_EXHAUSTION_MULT:.1f}x ATR{ATR_PERIOD} (₹{ATR_EXHAUSTION_MULT * atr14:.2f}) — skipping."
                )
                continue
            score = round(abs(pct_change) * max(rvol, 0.5), 2)
            candidates.append({
                "symbol": sym,
                "ltp": ltp,
                "pct_change": pct_change,
                "volume": int(volume),
                "rvol": rvol,
                "spread_pct": spread_pct,
                "direction": "SHORT",
                "score": score,
            })

    candidates.sort(key=lambda x: x["score"], reverse=True)
    top_3 = candidates[:3]

    if not top_3:
        print(f"\n[NOTE] No Sensex-30 stocks met >= ±{stock_min_move:.2f}% move with <= 0.10% spread & <= ₹{max_affordable_price:.0f} LTP.")
        print("=" * 84)
        if return_details:
            return {
                "regime": regime,
                "direction": direction,
                "avg_move_pct": round(index_pct_change, 4),
                "watchlist": [],
                "valid_quotes": valid_equity_quotes,
            }
        return regime, direction, []

    print(f"\n{'SYMBOL':<14} | {'LTP':>9} | {'% CHG':>7} | {'VOLUME':>10} | {'RVOL':>5} | {'SPREAD %':>8} | {'DIR':<5} | {'SCORE':>6}")
    print("-" * 84)
    for c in top_3:
        print(
            f"{c['symbol']:<14} | ₹{c['ltp']:>8.2f} | {c['pct_change']:>+6.2f}% | "
            f"{c['volume']:>10,d} | {c['rvol']:>4.1f}x | {c['spread_pct']:>7.3f}% | "
            f"{c['direction']:<5} | {c['score']:>6.2f}"
        )

    selected_symbols = [c["symbol"] for c in top_3]
    print("\n" + "=" * 84)
    print(f"SELECTED TOP {len(selected_symbols)} ({direction}): {selected_symbols}")
    print("=" * 84 + "\n")

    if return_details:
        return {
            "regime": regime,
            "direction": direction,
            "avg_move_pct": round(index_pct_change, 4),
            "watchlist": selected_symbols,
            "valid_quotes": valid_equity_quotes,
        }
    return regime, direction, selected_symbols


if __name__ == "__main__":
    broker = broker_adapter.BrokerAdapter()
    try:
        select_trending_sensex_stocks(broker)
    finally:
        broker.shutdown()