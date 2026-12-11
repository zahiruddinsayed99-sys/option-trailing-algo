#!/usr/bin/env python3
"""
SwingPilot Option Chain & Strike Finder Snapshot (Strictly Read-Only CLI)

Modes:
1. Default 11-Row Chain : ATM +/- 5 strikes (CE LTP, CE Day Low, PE LTP, PE Day Low) with --tsv
2. Find by Premium      : --target-capital <INR> or --target-ltp <INR> (nearest 1 CE + 1 PE pair per spot, 1 lot)
3. Find by Day Low      : --target-daylow <INR> (nearest 1 CE + 1 PE pair per spot by session Day Low, 1 lot)
"""

import argparse
import datetime
import json
import os
import sys
import time
from zoneinfo import ZoneInfo

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from broker_adapter import BrokerAdapter

IST = ZoneInfo("Asia/Kolkata")

INDEX_SPECS = {
    "NIFTY": {
        "spot_exchange": "NSE_INDEX",
        "opt_exchange": "NFO",
        "step": 50,
        "lot_size": 65,
        "weekday": 1,  # Tuesday (adjust via --expiry or active_options_config.json if needed)
    },
    "SENSEX": {
        "spot_exchange": "BSE_INDEX",
        "opt_exchange": "BFO",
        "step": 100,
        "lot_size": 20,
        "weekday": 3,  # Thursday
    },
    "BANKNIFTY": {
        "spot_exchange": "NSE_INDEX",
        "opt_exchange": "NFO",
        "step": 100,
        "lot_size": 30,
        "weekday": 2,
    },
}


def normalize_expiry(exp_str: str) -> str:
    """Normalizes '17-DEC-26', '17DEC26', or '2026-12-17' -> '17DEC26'."""
    s = exp_str.strip().upper().replace("-", "")
    if len(s) == 8 and s.isdigit():
        dt = datetime.datetime.strptime(s, "%Y%m%d").date()
        return dt.strftime("%d%b%y").upper()
    return s


def load_active_config() -> dict:
    cfg_path = os.path.join(ROOT_DIR, "logs", "active_options_config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def resolve_expiry_and_lot(
    index_name: str, explicit_expiry: str | None, min_dte: int = 2
) -> tuple[str, int, str]:
    """Resolves (expiry_compact, lot_size, opt_exchange) respecting MIN_DTE >= 2."""
    spec = INDEX_SPECS[index_name]
    cfg = load_active_config()
    today = datetime.datetime.now(IST).date()

    # Lot size: 1 lot V1 rule
    if cfg.get("index", "").upper() == index_name and cfg.get("lot_size"):
        lot_size = int(cfg["lot_size"])
    else:
        lot_size = int(spec["lot_size"])

    opt_exchange = spec["opt_exchange"]

    if explicit_expiry:
        return normalize_expiry(explicit_expiry), lot_size, opt_exchange

    # Try strike_screener helper if available in repo
    try:
        import strike_screener  # type: ignore

        for fn_name in ("get_next_valid_expiry", "resolve_expiry", "find_valid_expiry"):
            fn = getattr(strike_screener, fn_name, None)
            if callable(fn):
                res = fn(index_name, min_dte=min_dte)
                if isinstance(res, tuple) and res:
                    res = res[0]
                if isinstance(res, datetime.date):
                    return res.strftime("%d%b%y").upper(), lot_size, opt_exchange
                if isinstance(res, str) and res.strip():
                    return normalize_expiry(res), lot_size, opt_exchange
    except Exception:
        pass

    # Check active_options_config.json if matching index and DTE >= min_dte
    if cfg.get("index", "").upper() == index_name and cfg.get("expiry"):
        exp_compact = normalize_expiry(str(cfg["expiry"]))
        try:
            exp_dt = datetime.datetime.strptime(exp_compact, "%d%b%y").date()
            if (exp_dt - today).days >= min_dte:
                return exp_compact, lot_size, opt_exchange
        except ValueError:
            return exp_compact, lot_size, opt_exchange

    # Fallback calendar calculation for upcoming expiry with DTE >= min_dte
    target_wd = spec["weekday"]
    days_ahead = (target_wd - today.weekday()) % 7
    cand = today + datetime.timedelta(days=days_ahead)
    while (cand - today).days < min_dte:
        cand += datetime.timedelta(days=7)
    return cand.strftime("%d%b%y").upper(), lot_size, opt_exchange


def parse_spots(spot_arg: str | None) -> list[float]:
    if not spot_arg:
        return []
    spots = []
    for part in spot_arg.split(","):
        p = part.strip()
        if not p:
            continue
        val = float(p)
        if val <= 0:
            raise ValueError(f"Spot must be positive: {p}")
        spots.append(val)
    return spots


def round_to_atm(spot: float, step: int) -> int:
    return int(round(spot / step) * step)


def build_option_symbol(index_name: str, expiry_compact: str, strike: int, side: str) -> str:
    return f"{index_name}{expiry_compact}{strike}{side}"


def _extract_ltp_and_low(q: dict | None) -> tuple[float | None, float | None]:
    if not isinstance(q, dict):
        return None, None
    raw_ltp = q.get("ltp") or q.get("last_price") or q.get("close")
    raw_low = q.get("low") or q.get("day_low") or q.get("l")
    ltp = float(raw_ltp) if raw_ltp is not None and float(raw_ltp) > 0 else None
    low = float(raw_low) if raw_low is not None and float(raw_low) > 0 else None
    return ltp, low


def fmt_num(val: float | None) -> str:
    return f"{val:.2f}" if val is not None else "N/A"


def fetch_pair_quotes(
    broker: BrokerAdapter,
    index_name: str,
    expiry_compact: str,
    opt_exchange: str,
    pairs: list[tuple[int, str]],
) -> dict[tuple[int, str], tuple[float | None, float | None]]:
    """Fetches fresh quotes in 10-symbol batches with backoff retries and coverage check."""
    sym_map: dict[str, tuple[int, str]] = {}
    req_symbols: list[dict] = []
    for st, side in pairs:
        sym = build_option_symbol(index_name, expiry_compact, st, side)
        sym_map[sym] = (st, side)
        req_symbols.append({"symbol": sym, "exchange": opt_exchange})

    raw_quotes: dict = {}
    batch_size = 10
    for idx in range(0, len(req_symbols), batch_size):
        if idx > 0:
            time.sleep(1.6)
        chunk = req_symbols[idx : idx + batch_size]
        part = {}
        for attempt in range(3):
            part = broker.get_multiquotes(chunk, exchange=opt_exchange) or {}
            if isinstance(part, dict) and len(part) >= len(chunk) // 2:
                break
            time.sleep(2.5 * (attempt + 1))
        if isinstance(part, dict):
            raw_quotes.update(part)

    parsed: dict[tuple[int, str], tuple[float | None, float | None]] = {}
    missing = 0
    for sym, (st, side) in sym_map.items():
        q = raw_quotes.get(sym) or raw_quotes.get(f"{opt_exchange}:{sym}")
        ltp, low = _extract_ltp_and_low(q)
        if ltp is None:
            missing += 1
        parsed[(st, side)] = (ltp, low)
    if missing:
        print(f"[WARN] Partial quote coverage: {len(sym_map) - missing}/{len(sym_map)} contracts fetched.", file=sys.stderr)
    return parsed


def find_nearest_pair(
    strikes_for_spot: list[int],
    quotes: dict[tuple[int, str], tuple[float | None, float | None]],
    index_name: str,
    expiry_compact: str,
    lot_size: int,
    target_val: float,
    metric: str,  # "ltp" or "low"
) -> dict[str, dict | None]:
    best: dict[str, dict | None] = {"CE": None, "PE": None}
    for side in ("CE", "PE"):
        best_diff = float("inf")
        for st in strikes_for_spot:
            ltp, low = quotes.get((st, side), (None, None))
            val = ltp if metric == "ltp" else low
            if val is None or val <= 0:
                continue
            diff = abs(val - target_val)
            if diff < best_diff:
                best_diff = diff
                best[side] = {
                    "side": side,
                    "strike": st,
                    "symbol": build_option_symbol(index_name, expiry_compact, st, side),
                    "ltp": ltp,
                    "low": low,
                    "lot_cost": (ltp * lot_size) if ltp is not None else None,
                    "signed_diff": val - target_val,
                }
    return best


def run_once(broker: BrokerAdapter, args: argparse.Namespace) -> None:
    index_name = args.index.upper()
    spec = INDEX_SPECS[index_name]
    step = spec["step"]
    expiry_compact, lot_size, opt_exchange = resolve_expiry_and_lot(
        index_name, args.expiry, min_dte=2
    )

    spots = parse_spots(args.spot)
    if not spots:
        spot_q = broker.get_quote(
            index_name, spec["spot_exchange"], advance_sim=False, allow_rest=True, for_order_entry=False
        )
        live_spot, _ = _extract_ltp_and_low(spot_q)
        if live_spot is None:
            raise RuntimeError(
                f"Unable to fetch live spot for {spec['spot_exchange']}:{index_name}. Pass --spot explicitly."
            )
        spots = [live_spot]

    is_finder = (
        args.target_capital is not None
        or args.target_ltp is not None
        or args.target_daylow is not None
    )
    half_span = args.scan_steps if is_finder else 5  # Default 11 rows = ATM +/- 5

    per_spot_strikes: dict[float, list[int]] = {}
    needed_pairs: set[tuple[int, str]] = set()
    for sp in spots:
        atm = round_to_atm(sp, step)
        grid = [atm + i * step for i in range(-half_span, half_span + 1)]
        per_spot_strikes[sp] = grid
        for st in grid:
            if not is_finder or args.include_itm:
                needed_pairs.add((st, "CE"))
                needed_pairs.add((st, "PE"))
            else:
                if st >= atm:
                    needed_pairs.add((st, "CE"))
                if st <= atm:
                    needed_pairs.add((st, "PE"))

    quotes = fetch_pair_quotes(broker, index_name, expiry_compact, opt_exchange, sorted(needed_pairs))
    now_str = datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    # Mode 2 or Mode 3: Nearest 1 CE + 1 PE pair per input spot
    if is_finder:
        if args.target_capital is not None:
            target_ltp = args.target_capital / lot_size
            metric = "ltp"
            mode_label = f"TARGET_CAPITAL=₹{args.target_capital:.2f} (1 Lot={lot_size}, Target LTP=₹{target_ltp:.2f})"
            target_val = target_ltp
        elif args.target_ltp is not None:
            metric = "ltp"
            mode_label = f"TARGET_LTP=₹{args.target_ltp:.2f} (1 Lot={lot_size})"
            target_val = args.target_ltp
        else:
            metric = "low"
            mode_label = f"TARGET_DAYLOW=₹{args.target_daylow:.2f} (1 Lot={lot_size})"
            target_val = float(args.target_daylow)

        if args.tsv:
            print("Spot\tSide\tStrike\tSymbol\tLTP\t1-Lot Cost\tDay Low\tDiff")
            for sp in spots:
                pair = find_nearest_pair(
                    per_spot_strikes[sp], quotes, index_name, expiry_compact, lot_size, target_val, metric
                )
                for side in ("CE", "PE"):
                    row = pair[side]
                    if not row:
                        print(f"{sp:.2f}\t{side}\tN/A\tN/A\tN/A\tN/A\tN/A\tN/A")
                    else:
                        print(
                            f"{sp:.2f}\t{side}\t{row['strike']}\t{row['symbol']}\t"
                            f"{fmt_num(row['ltp'])}\t{fmt_num(row['lot_cost'])}\t"
                            f"{fmt_num(row['low'])}\t{row['signed_diff']:+.2f}"
                        )
            return

        print(f"[{now_str}] {index_name} ({opt_exchange}) | Expiry: {expiry_compact} | {mode_label}")
        print("-" * 92)
        print(f"{'Spot':>10} | {'Side':<4} | {'Strike':>7} | {'Symbol':<22} | {'LTP':>8} | {'1-Lot Cost':>10} | {'Day Low':>8} | {'Diff':>8}")
        print("-" * 92)
        for sp in spots:
            pair = find_nearest_pair(
                per_spot_strikes[sp], quotes, index_name, expiry_compact, lot_size, target_val, metric
            )
            for side in ("CE", "PE"):
                row = pair[side]
                if not row:
                    print(f"{sp:>10.2f} | {side:<4} | {'N/A':>7} | {'N/A':<22} | {'N/A':>8} | {'N/A':>10} | {'N/A':>8} | {'N/A':>8}")
                else:
                    print(
                        f"{sp:>10.2f} | {side:<4} | {row['strike']:>7} | {row['symbol']:<22} | "
                        f"{fmt_num(row['ltp']):>8} | {fmt_num(row['lot_cost']):>10} | "
                        f"{fmt_num(row['low']):>8} | {row['signed_diff']:>+8.2f}"
                    )
        return

    # Mode 1: Standard 11-Row Option Chain (ATM +/- 5)
    for idx, sp in enumerate(spots):
        atm = round_to_atm(sp, step)
        grid = per_spot_strikes[sp]
        if args.tsv:
            if len(spots) > 1:
                if idx > 0:
                    print()
                print(f"# {index_name} | Expiry: {expiry_compact} | Spot: {sp:.2f} | ATM: {atm}")
            print("Strike\tCE LTP\tCE Day Low\tPE LTP\tPE Day Low")
            for st in grid:
                ce_ltp, ce_low = quotes.get((st, "CE"), (None, None))
                pe_ltp, pe_low = quotes.get((st, "PE"), (None, None))
                print(f"{st}\t{fmt_num(ce_ltp)}\t{fmt_num(ce_low)}\t{fmt_num(pe_ltp)}\t{fmt_num(pe_low)}")
        else:
            if idx > 0:
                print()
            print(f"[{now_str}] {index_name} ({opt_exchange}) | Expiry: {expiry_compact} | Spot: {sp:.2f} | ATM: {atm}")
            print("-" * 60)
            print(f"{'Strike':>8} | {'CE LTP':>10} | {'CE Day Low':>10} | {'PE LTP':>10} | {'PE Day Low':>10}")
            print("-" * 60)
            for st in grid:
                ce_ltp, ce_low = quotes.get((st, "CE"), (None, None))
                pe_ltp, pe_low = quotes.get((st, "PE"), (None, None))
                marker = "*" if st == atm else " "
                print(
                    f"{st:>7}{marker} | {fmt_num(ce_ltp):>10} | {fmt_num(ce_low):>10} | "
                    f"{fmt_num(pe_ltp):>10} | {fmt_num(pe_low):>10}"
                )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="SwingPilot Read-Only Option Chain Snapshot & Strike Finder CLI"
    )
    parser.add_argument(
        "--index",
        default="NIFTY",
        choices=sorted(INDEX_SPECS.keys()),
        help="Underlying index (default: NIFTY)",
    )
    parser.add_argument(
        "--spot",
        default=None,
        help="Single spot or comma-separated spots (e.g., 25928 or 84200,84500,84800). Omit for live spot.",
    )
    parser.add_argument(
        "--expiry",
        default=None,
        help="Optional expiry override (e.g., 15DEC26 or 17DEC26). Defaults to DTE >= 2.",
    )
    parser.add_argument(
        "--target-capital",
        type=float,
        default=None,
        help="Find nearest 1 CE + 1 PE pair for 1-lot capital in INR (e.g., 6000).",
    )
    parser.add_argument(
        "--target-ltp",
        type=float,
        default=None,
        help="Find nearest 1 CE + 1 PE pair for per-unit option LTP in INR (e.g., 300).",
    )
    parser.add_argument(
        "--target-daylow",
        type=float,
        default=None,
        help="Find nearest 1 CE + 1 PE pair by session Day Low in INR (e.g., 65).",
    )
    parser.add_argument(
        "--include-itm",
        action="store_true",
        help="Include ITM strikes in Mode 2/3 search (default scans ATM + OTM to stay within API limits).",
    )
    parser.add_argument(
        "--scan-steps",
        type=int,
        default=10,
        help="Half-span strikes around each spot for Mode 2/3 search (default: 15 => ATM +/- 15).",
    )
    parser.add_argument(
        "--tsv",
        action="store_true",
        help="Output copy-paste ready tab-separated values (TSV).",
    )
    parser.add_argument(
        "--watch",
        type=int,
        default=0,
        help="Optional continuous refresh interval in seconds (minimum 15s; 0 = single run).",
    )
    args = parser.parse_args()

    if args.watch and args.watch < 15:
        parser.error("--watch interval must be >= 15 seconds to protect broker API rate limits.")

    broker = BrokerAdapter()
    try:
        while True:
            run_once(broker, args)
            if not args.watch:
                break
            time.sleep(args.watch)
            print()
    finally:
        if hasattr(broker, "shutdown"):
            broker.shutdown()


if __name__ == "__main__":
    main()