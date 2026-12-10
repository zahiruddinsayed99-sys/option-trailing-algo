#!/usr/bin/env python3
"""
SwingPilot Manual Trade Co-Pilot (Strictly Read-Only CLI)
Modes:
  1. scan  : Pre-entry setup radar (VWAP, 9/21 EMA, Volume ratio, CE/PE direction)
  2. check : Instant mid-trade snapshot (P&L %, R-multiple, SL trail & target advice)
  3. watch : Continuous 3m-bar trailing SL & exit alert monitor
"""

import argparse
import datetime
import os
import sys
import time
from zoneinfo import ZoneInfo

# Ensure project root is importable
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from broker_adapter import BrokerAdapter

IST = ZoneInfo("Asia/Kolkata")

INDEX_EXCHANGE_MAP = {
    "NIFTY": "NSE_INDEX",
    "BANKNIFTY": "NSE_INDEX",
    "FINNIFTY": "NSE_INDEX",
    "MIDCPNIFTY": "NSE_INDEX",
    "SENSEX": "BSE_INDEX",
    "BANKEX": "BSE_INDEX",
}


def resolve_exchange(symbol: str, explicit_exchange: str | None = None) -> str:
    if explicit_exchange:
        return explicit_exchange.upper()
    sym = symbol.upper()
    if sym in INDEX_EXCHANGE_MAP:
        return INDEX_EXCHANGE_MAP[sym]
    has_digits = any(ch.isdigit() for ch in sym)
    if has_digits and (sym.endswith("CE") or sym.endswith("PE") or sym.endswith("FUT")):
        return "BFO" if sym.startswith(("SENSEX", "BANKEX")) else "NFO"
    return "NSE"


def _parse_bar_ts(ts_val) -> datetime.datetime | None:
    if not ts_val:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(ts_val))
        return dt if dt.tzinfo else dt.replace(tzinfo=IST)
    except ValueError:
        return None


def _interval_minutes(interval: str) -> int:
    s = interval.strip().lower()
    if s.endswith("m") and s[:-1].isdigit():
        return int(s[:-1])
    if s.endswith("h") and s[:-1].isdigit():
        return int(s[:-1]) * 60
    return 3


def compute_indicators(
    bars: list[dict], exchange: str = "NSE", interval: str = "3m"
) -> dict | None:
    if not bars or len(bars) < 5:
        return None

    now_ist = datetime.datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    session_bars = [b for b in bars if str(b.get("timestamp", "")).startswith(today_str)]
    calc_bars = session_bars if len(session_bars) >= 3 else bars[-40:]

    # Separate closed bars from an in-progress forming tail bar
    bar_mins = _interval_minutes(interval)
    last_ts = _parse_bar_ts(calc_bars[-1].get("timestamp"))
    has_forming_bar = (
        last_ts is not None
        and (last_ts + datetime.timedelta(minutes=bar_mins)) > now_ist
        and len(calc_bars) >= 4
    )
    closed_bars = calc_bars[:-1] if has_forming_bar else calc_bars

    closes = [float(b["close"]) for b in calc_bars]
    closed_opens = [float(b["open"]) for b in closed_bars]
    closed_highs = [float(b["high"]) for b in closed_bars]
    closed_lows = [float(b["low"]) for b in closed_bars]
    closed_closes = [float(b["close"]) for b in closed_bars]
    closed_vols = [float(b.get("volume", 0) or 0) for b in closed_bars]

    # EMA helper
    def ema_series(vals: list[float], period: int) -> list[float]:
        k = 2.0 / (period + 1)
        out = [vals[0]]
        for v in vals[1:]:
            out.append(v * k + out[-1] * (1.0 - k))
        return out

    ema9 = ema_series(closes, 9)[-1]
    ema21 = ema_series(closes, 21)[-1]

    # Session VWAP (spot indices have no real exchange volume)
    is_index = exchange.upper().endswith("INDEX")
    cum_pv = 0.0
    cum_v = 0.0
    tp_list = []
    for b in calc_bars:
        tp = (float(b["high"]) + float(b["low"]) + float(b["close"])) / 3.0
        v = 0.0 if is_index else float(b.get("volume", 0) or 0)
        tp_list.append(tp)
        cum_pv += tp * v
        cum_v += v
    vwap = (cum_pv / cum_v) if cum_v > 0 else (sum(tp_list) / len(tp_list))

    # Completed-bar volume ratio vs SMA20 (suppressed for spot indices)
    if not is_index and len(closed_vols) >= 2 and sum(closed_vols) > 0:
        lookback = closed_vols[-21:-1] if len(closed_vols) > 20 else closed_vols[:-1]
        avg_vol = (sum(lookback) / len(lookback)) if lookback else 0.0
        vol_ratio = (closed_vols[-1] / avg_vol) if avg_vol > 0 else 1.0
    else:
        vol_ratio = None

    last_close = closes[-1]
    prev_low = closed_lows[-2] if len(closed_lows) >= 2 else closed_lows[-1]
    prev_high = closed_highs[-2] if len(closed_highs) >= 2 else closed_highs[-1]
    ext_pct = ((last_close - ema9) / ema9 * 100.0) if ema9 > 0 else 0.0

    return {
        "ts": closed_bars[-1].get("timestamp", ""),
        "open": closed_opens[-1],
        "high": closed_highs[-1],
        "low": closed_lows[-1],
        "close": last_close,
        "prev_low": prev_low,
        "prev_high": prev_high,
        "vwap": round(vwap, 2),
        "ema9": round(ema9, 2),
        "ema21": round(ema21, 2),
        "ext_pct": round(ext_pct, 2),
        "vol_ratio": round(vol_ratio, 2) if vol_ratio is not None else None,
        "bullish_candle": closed_closes[-1] > closed_opens[-1],
        "bearish_candle": closed_closes[-1] < closed_opens[-1],
    }


def fetch_snapshot(
    adapter: BrokerAdapter, symbol: str, exchange: str, interval: str = "3m"
) -> tuple[float | None, dict | None]:
    if adapter.is_rate_limited():
        print("[429 GUARD] BrokerAdapter is in active 429 cooldown — waiting before polling.")
        return None, None

    q = adapter.get_quote(symbol, exchange, advance_sim=False, allow_rest=True, for_order_entry=False)
    ltp = float(q["ltp"]) if isinstance(q, dict) and q.get("ltp") else None

    bars = adapter.fetch_intraday_history(symbol, exchange=exchange, interval=interval)
    ind = compute_indicators(bars, exchange=exchange, interval=interval) if bars else None
    if ltp is None and ind:
        ltp = ind["close"]
    return ltp, ind


def run_scan(adapter: BrokerAdapter, symbols: list[str], interval: str) -> None:
    now_str = datetime.datetime.now(IST).strftime("%H:%M:%S IST")
    print(f"\n=== SWINGPILOT MANUAL SETUP RADAR [{now_str} | {interval}] ===")
    for raw_sym in symbols:
        sym = raw_sym.upper()
        exch = resolve_exchange(sym)
        ltp, ind = fetch_snapshot(adapter, sym, exch, interval=interval)
        if ltp is None or ind is None:
            print(f"[{sym} ({exch})] DATA_UNAVAILABLE (check symbol or wait for 429 cooldown)")
            continue

        vwap, e9, e21, ext = ind["vwap"], ind["ema9"], ind["ema21"], ind["ext_pct"]
        vol_txt = f"{ind['vol_ratio']:.2f}x" if ind["vol_ratio"] is not None else "N/A(Index)"
        vol_ok = (ind["vol_ratio"] is None) or (ind["vol_ratio"] >= 1.25)
        dist_vwap_pct = abs(ltp - vwap) / vwap * 100.0 if vwap > 0 else 99.0

        if ltp > vwap and e9 > e21 and ind["bullish_candle"] and vol_ok:
            if ext > 1.2 and exch.endswith("INDEX"):
                status = f"EXTENDED BULLISH (CE) — Wait pullback near 9EMA ({e9})"
            else:
                status = f"TRIGGERED: BUY CE | Spot SL < {min(vwap, e21):.2f}"
        elif ltp < vwap and e9 < e21 and ind["bearish_candle"] and vol_ok:
            if ext < -1.2 and exch.endswith("INDEX"):
                status = f"EXTENDED BEARISH (PE) — Wait bounce near 9EMA ({e9})"
            else:
                status = f"TRIGGERED: BUY PE | Spot SL > {max(vwap, e21):.2f}"
        elif dist_vwap_pct <= 0.15 or abs(e9 - e21) / e21 * 100.0 <= 0.08:
            if ltp > vwap and e9 >= e21:
                bias = f"CE WATCH (Above VWAP {vwap}, wait bullish 3m close + >=1.25x vol)"
            elif ltp < vwap and e9 <= e21:
                bias = f"PE WATCH (Below VWAP {vwap}, wait bearish 3m close + >=1.25x vol)"
            else:
                bias = f"COILING AT VWAP ({vwap}) — Wait clean break above/below VWAP + 9/21 EMA alignment"
            status = f"GET READY — {bias}"
        else:
            status = "NO SETUP / CHOPPY — Stand down"

        print(
            f"\n[{sym} ({exch})] LTP: {ltp:.2f} | VWAP: {vwap:.2f} | 9E: {e9:.2f} | 21E: {e21:.2f} | Vol: {vol_txt}"
            f"\n  -> {status}"
        )
        time.sleep(0.4)  # Gentle pacing to protect OpenAlgo REST limits


def evaluate_position(
    symbol: str,
    exchange: str,
    entry: float,
    qty: int,
    sl: float,
    ltp: float,
    ind: dict | None,
) -> tuple[str, float]:
    risk_per_unit = max(entry - sl, entry * 0.05)
    pnl_pts = ltp - entry
    pnl_pct = (pnl_pts / entry) * 100.0
    pnl_rs = pnl_pts * qty
    r_mult = pnl_pts / risk_per_unit

    suggested_sl = sl
    advice = []

    if ltp <= sl:
        advice.append(f"EXIT IMMEDIATELY — Hard SL ({sl:.2f}) breached!")
    elif r_mult >= 2.0:
        trail_ref = max(ind["ema9"], ind["prev_low"]) if ind else round(entry + 1.25 * risk_per_unit, 2)
        suggested_sl = max(sl, round(trail_ref, 2))
        advice.append(f"RUNNER (+{r_mult:.2f}R) — Trail SL up to {suggested_sl:.2f} (9EMA/Prev Low); book partial if desired.")
    elif r_mult >= 1.5:
        suggested_sl = max(sl, round(entry + 0.75 * risk_per_unit, 2))
        advice.append(f"PROFIT LOCK (+{r_mult:.2f}R) — Shift SL to {suggested_sl:.2f} (+0.75R locked). Target 2R @ {entry + 2*risk_per_unit:.2f}.")
    elif r_mult >= 1.0:
        suggested_sl = max(sl, round(entry * 1.005, 2))
        advice.append(f"BREAKEVEN LOCK (+{r_mult:.2f}R) — Shift SL to Cost+Charges ({suggested_sl:.2f}). Trade is now risk-free.")
    elif pnl_pct >= 10.0:
        if ind and ind["close"] > ind["vwap"] and ind["ema9"] >= ind["ema21"]:
            tight_sl = round(max(sl, min(ind["vwap"], ind["prev_low"]) * 0.99), 2)
            suggested_sl = tight_sl
            advice.append(
                f"HOLD (+{pnl_pct:.1f}% / +{r_mult:.2f}R) — Structure healthy above VWAP ({ind['vwap']}). "
                f"Keep SL {sl:.2f} (or aggressive trail {suggested_sl:.2f}; wait for +1R @ {entry + risk_per_unit:.2f} before cost-to-cost)."
            )
        else:
            suggested_sl = max(sl, round(entry * 0.96, 2))
            advice.append(
                f"CAUTION (+{pnl_pct:.1f}% gain fading below VWAP/EMA) — Tighten SL to {suggested_sl:.2f} or book scalp profit."
            )
    else:
        if ind and ind["close"] < ind["vwap"] and ind["close"] < ind["ema21"] and pnl_pct < 0:
            advice.append(f"WEAK STRUCTURE (< VWAP {ind['vwap']} & 21EMA {ind['ema21']}) — Consider early exit @ {ltp:.2f} before full SL ({sl:.2f}).")
        else:
            advice.append(f"HOLD — Active SL: {sl:.2f} | Breakeven Trigger (+1R): {entry + risk_per_unit:.2f} | Target (+2R): {entry + 2*risk_per_unit:.2f}")

    header = (
        f"\n[{symbol} ({exchange})] Entry: {entry:.2f} | LTP: {ltp:.2f} "
        f"({pnl_pct:+.2f}% | {pnl_rs:+.2f} INR | {r_mult:+.2f}R) | Active SL: {sl:.2f}"
    )
    if ind:
        header += f"\n  3m Bars -> VWAP: {ind['vwap']:.2f} | 9EMA: {ind['ema9']:.2f} | 21EMA: {ind['ema21']:.2f} | PrevLow: {ind['prev_low']:.2f}"
    print(header)
    for line in advice:
        print(f"  >> {line}")
    return advice[0], suggested_sl


def main() -> None:
    parser = argparse.ArgumentParser(description="SwingPilot Read-Only Manual Trade Co-Pilot")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_scan = sub.add_parser("scan", help="Scan symbols for CE/PE setup triggers")
    p_scan.add_argument("--symbols", nargs="+", default=["NIFTY", "SENSEX", "ICICIBANK", "HDFCBANK", "BAJFINANCE", "TECHM"])
    p_scan.add_argument("--interval", default="3m")

    for mode_name in ("check", "watch"):
        p = sub.add_parser(mode_name, help=f"{mode_name.capitalize()} active long option/equity position")
        p.add_argument("--symbol", required=True, help="e.g. NIFTY15DEC2626300CE")
        p.add_argument("--exchange", default=None, help="NFO, BFO, NSE (auto-detected if omitted)")
        p.add_argument("--entry", type=float, required=True, help="Entry fill price")
        p.add_argument("--qty", type=int, default=65, help="Quantity (default: 65)")
        p.add_argument("--current-sl", type=float, default=None, help="Current SL price (default: -20%% from entry)")
        p.add_argument("--interval", default="3m")
        if mode_name == "watch":
            p.add_argument("--poll-sec", type=int, default=15, help="Polling interval in seconds (default: 15)")

    args = parser.parse_args()
    adapter = BrokerAdapter()

    if args.mode == "scan":
        run_scan(adapter, args.symbols, args.interval)
        return

    sym = args.symbol.upper()
    exch = resolve_exchange(sym, args.exchange)
    sl = args.current_sl if args.current_sl is not None else round(args.entry * 0.80, 2)

    if args.mode == "check":
        ltp, ind = fetch_snapshot(adapter, sym, exch, interval=args.interval)
        if ltp is None:
            print(f"[{sym}] Unable to fetch LTP right now.")
            return
        evaluate_position(sym, exch, args.entry, args.qty, sl, ltp, ind)
    elif args.mode == "watch":
        print(f"Watching {sym} ({exch}) | Entry: {args.entry:.2f} | Initial SL: {sl:.2f} | Ctrl+C to stop")
        while True:
            try:
                ltp, ind = fetch_snapshot(adapter, sym, exch, interval=args.interval)
                if ltp is not None:
                    _, suggested_sl = evaluate_position(sym, exch, args.entry, args.qty, sl, ltp, ind)
                    if suggested_sl > sl:
                        print(f"  [TRAIL ACTION] Update broker SL from {sl:.2f} -> {suggested_sl:.2f} (ratcheted in memory)")
                        sl = suggested_sl
                time.sleep(max(10, args.poll_sec))
            except KeyboardInterrupt:
                print("\nStopped watch mode.")
                break


if __name__ == "__main__":
    main()
