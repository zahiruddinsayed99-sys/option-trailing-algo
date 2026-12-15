"""Read-only OpenAlgo SQLite (`symtoken`) symbol master resolver."""

from __future__ import annotations

import datetime
import os
import re
import sqlite3
from dataclasses import dataclass

from web_app.backend.cache import SingleFlightTTLCache
from web_app.backend.config import (
    ATM_HALF_SPAN,
    INDEX_SPECS,
    IST,
    OPENALGO_DB_PATH,
    STOCK_MIN_DTE,
    TTL_SYMB_MASTER_SEC,
)


@dataclass(frozen=True)
class ContractSpec:
    symbol: str
    name: str
    exchange: str
    expiry: str
    expiry_date: datetime.date
    strike: float
    lot_size: int
    side: str
    tick_size: float


@dataclass(frozen=True)
class ExpiryChainMeta:
    name: str
    exchange: str
    expiry: str
    expiry_date: datetime.date
    dte: int
    lot_size: int
    strike_step: float
    strikes: list[float]
    contracts: dict[tuple[float, str], str]


def parse_symtoken_expiry(exp_str: str) -> datetime.date | None:
    """Parses OpenAlgo `symtoken.expiry` ('15-DEC-26' or '15DEC26') to `date`."""
    s = exp_str.strip().upper().replace("-", "")
    for fmt in ("%d%b%y", "%d%b%Y", "%Y%m%d"):
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def infer_strike_step(strikes: list[float], spot: float | None = None) -> float:
    """Infers the local strike step around spot (or median positive diff)."""
    uniq = sorted(set(strikes))
    if len(uniq) < 2:
        return 0.0
    if spot is not None:
        near = sorted(uniq, key=lambda st: abs(st - spot))[:6]
        near.sort()
        diffs = [round(near[i + 1] - near[i], 4) for i in range(len(near) - 1) if near[i + 1] > near[i]]
        if diffs:
            return min(diffs)
    diffs = [round(uniq[i + 1] - uniq[i], 4) for i in range(len(uniq) - 1) if uniq[i + 1] > uniq[i]]
    return min(diffs) if diffs else 0.0


def select_atm_window(strikes: list[float], spot: float, half_span: int = ATM_HALF_SPAN) -> tuple[float, list[float]]:
    """Selects ATM strike and strictly `2 * half_span + 1` (11) centered strikes."""
    uniq = sorted(set(strikes))
    if not uniq:
        raise ValueError("No strikes available for ATM window selection.")
    atm_idx = min(range(len(uniq)), key=lambda i: (abs(uniq[i] - spot), uniq[i]))
    start = max(0, atm_idx - half_span)
    end = start + (2 * half_span + 1)
    if end > len(uniq):
        end = len(uniq)
        start = max(0, end - (2 * half_span + 1))
    window = uniq[start:end]
    return uniq[atm_idx], window


class SymbolMasterService:
    """Reads OpenAlgo's SQLite `symtoken` table in strict `?mode=ro` mode."""

    def __init__(
        self,
        db_path: str = OPENALGO_DB_PATH,
        cache: SingleFlightTTLCache | None = None,
    ) -> None:
        self.db_path = db_path
        self.cache = cache or SingleFlightTTLCache()

    def is_available(self) -> bool:
        return os.path.exists(self.db_path)

    def _connect_ro(self) -> sqlite3.Connection:
        uri = f"file:{self.db_path}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=2.0)

    def resolve_exchange_for_underlying(self, underlying: str) -> str:
        u = underlying.strip().upper()
        if u in INDEX_SPECS:
            return str(INDEX_SPECS[u]["opt_exchange"])
        return "NFO"

    def get_valid_expiries(
        self,
        underlying: str,
        today_ist: datetime.date | None = None,
        min_dte: int | None = None,
    ) -> list[tuple[str, datetime.date, int, int]]:
        """Returns sorted `(expiry_str, expiry_date, dte, lot_size)` with `dte >= min_dte`."""
        u = underlying.strip().upper()
        exch = self.resolve_exchange_for_underlying(u)
        today = today_ist or datetime.datetime.now(IST).date()
        effective_min_dte = min_dte if min_dte is not None else (1 if u in INDEX_SPECS else STOCK_MIN_DTE)

        cache_key = f"symmaster:expiries:{exch}:{u}:{today.isoformat()}"

        def _load() -> list[tuple[str, datetime.date, int, int]] | None:
            if not self.is_available():
                return None
            with self._connect_ro() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT expiry, lotsize FROM symtoken "
                    "WHERE name=? AND exchange=? AND instrumenttype IN ('CE', 'PE')",
                    (u, exch),
                ).fetchall()
            parsed: list[tuple[str, datetime.date, int, int]] = []
            for exp_str, lot_sz in rows:
                exp_dt = parse_symtoken_expiry(str(exp_str))
                if exp_dt is None or lot_sz is None:
                    continue
                dte = (exp_dt - today).days
                if dte >= 0:
                    parsed.append((str(exp_str), exp_dt, dte, int(lot_sz)))
            parsed.sort(key=lambda item: item[1])
            return parsed

        all_expiries, _ = self.cache.get_or_load(cache_key, TTL_SYMB_MASTER_SEC, _load)
        if not all_expiries:
            return []
        return [item for item in all_expiries if item[2] >= effective_min_dte]

    def get_nearest_expiry_info(
        self,
        underlying: str,
        today_ist: datetime.date | None = None,
    ) -> tuple[str, datetime.date, int, int] | None:
        """Returns nearest non-expired `(expiry, date, dte, lot_size)` including `dte == 0`."""
        exps = self.get_valid_expiries(underlying, today_ist=today_ist, min_dte=0)
        return exps[0] if exps else None

    def get_chain_meta(
        self,
        underlying: str,
        spot: float,
        today_ist: datetime.date | None = None,
        min_dte: int | None = None,
    ) -> ExpiryChainMeta | None:
        """Resolves nearest eligible expiry, dynamic lot_size, strike_step, and ATM±5 contracts."""
        u = underlying.strip().upper()
        exch = self.resolve_exchange_for_underlying(u)
        today = today_ist or datetime.datetime.now(IST).date()
        valid = self.get_valid_expiries(u, today_ist=today, min_dte=min_dte)
        if not valid:
            return None
        exp_str, exp_dt, dte, lot_size = valid[0]

        cache_key = f"symmaster:chain:{exch}:{u}:{exp_str}"

        def _load_chain() -> dict[tuple[float, str], str] | None:
            if not self.is_available():
                return None
            with self._connect_ro() as conn:
                rows = conn.execute(
                    "SELECT strike, instrumenttype, symbol FROM symtoken "
                    "WHERE name=? AND exchange=? AND expiry=? AND instrumenttype IN ('CE', 'PE')",
                    (u, exch, exp_str),
                ).fetchall()
            mapping: dict[tuple[float, str], str] = {}
            for st, side, sym in rows:
                if st is not None and side in ("CE", "PE") and sym:
                    mapping[(float(st), str(side))] = str(sym)
            return mapping

        contracts, _ = self.cache.get_or_load(cache_key, TTL_SYMB_MASTER_SEC, _load_chain)
        if not contracts:
            return None

        # Only include actual strikes from symtoken where both CE and PE contracts exist
        paired_strikes = sorted(
            st
            for st in {s for s, _ in contracts.keys()}
            if (st, "CE") in contracts and (st, "PE") in contracts
        )
        if not paired_strikes:
            return None

        step = infer_strike_step(paired_strikes, spot=spot)
        _, window = select_atm_window(paired_strikes, spot=spot, half_span=ATM_HALF_SPAN)
        window_set = set(window)
        window_contracts = {
            (st, side): sym
            for (st, side), sym in contracts.items()
            if st in window_set
        }
        return ExpiryChainMeta(
            name=u,
            exchange=exch,
            expiry=exp_str,
            expiry_date=exp_dt,
            dte=dte,
            lot_size=lot_size,
            strike_step=step,
            strikes=window,
            contracts=window_contracts,
        )

    def resolve_contract_query(
        self,
        query: str,
        today_ist: datetime.date | None = None,
        min_dte: int | None = None,
    ) -> dict[str, object] | None:
        """Resolves natural-language query ('nifty 26000 ce', 'NTPC26DEC315PE') or exact symbol."""
        raw = query.strip().upper()
        if not raw or not self.is_available():
            return None

        today = today_ist or datetime.datetime.now(IST).date()

        # Check exact symbol match in symtoken first so explicit expiry symbols resolve directly
        with self._connect_ro() as conn:
            row = conn.execute(
                "SELECT symbol, name, exchange, expiry, strike, lotsize, instrumenttype "
                "FROM symtoken WHERE symbol=? AND instrumenttype IN ('CE', 'PE') LIMIT 1",
                (raw,),
            ).fetchone()
        if row:
            sym, name, exch, exp_str, strike, lot_sz, side = row
            exp_dt = parse_symtoken_expiry(str(exp_str))
            if exp_dt is None:
                return None
            dte = (exp_dt - today).days
            other_side = "PE" if side == "CE" else "CE"
            with self._connect_ro() as conn:
                other_row = conn.execute(
                    "SELECT symbol FROM symtoken WHERE name=? AND exchange=? AND expiry=? AND strike=? AND instrumenttype=? LIMIT 1",
                    (name, exch, exp_str, float(strike), other_side),
                ).fetchone()
            ce_sym = sym if side == "CE" else (other_row[0] if other_row else sym)
            pe_sym = sym if side == "PE" else (other_row[0] if other_row else sym)
            return {
                "underlying": str(name),
                "underlying_exchange": str(INDEX_SPECS[name]["spot_exchange"]) if name in INDEX_SPECS else "NSE",
                "option_exchange": str(exch),
                "expiry": str(exp_str),
                "dte": dte,
                "lot_size": int(lot_sz),
                "strike": float(strike),
                "side": str(side),
                "ce_symbol": str(ce_sym),
                "pe_symbol": str(pe_sym),
                "selected_symbol": str(sym),
            }

        parsed = parse_contract_query(raw)
        if parsed is None:
            return None

        underlying, strike_val, side = parsed
        exch = self.resolve_exchange_for_underlying(underlying)
        valid = self.get_valid_expiries(underlying, today_ist=today, min_dte=min_dte)
        if not valid:
            return None
        exp_str, _, dte, lot_size = valid[0]

        with self._connect_ro() as conn:
            rows = conn.execute(
                "SELECT symbol, strike, instrumenttype FROM symtoken "
                "WHERE name=? AND exchange=? AND expiry=? AND instrumenttype IN ('CE', 'PE')",
                (underlying, exch, exp_str),
            ).fetchall()
        if not rows:
            return None

        # Snap to nearest strike if exact strike is slightly off
        available_strikes = sorted({float(r[1]) for r in rows if r[1] is not None})
        snapped_strike = min(available_strikes, key=lambda s: abs(s - strike_val))
        pair = {str(r[2]): str(r[0]) for r in rows if float(r[1]) == snapped_strike}
        selected_sym = pair.get(side)
        if not selected_sym:
            return None

        return {
            "underlying": underlying,
            "underlying_exchange": str(INDEX_SPECS[underlying]["spot_exchange"]) if underlying in INDEX_SPECS else "NSE",
            "option_exchange": exch,
            "expiry": exp_str,
            "dte": dte,
            "lot_size": lot_size,
            "strike": snapped_strike,
            "side": side,
            "ce_symbol": pair.get("CE", selected_sym),
            "pe_symbol": pair.get("PE", selected_sym),
            "selected_symbol": selected_sym,
        }


_MONTHS_RE = r"(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
_EXPIRY_TOKEN_RE = (
    rf"(?:"
    rf"\d{{2}}\s+{_MONTHS_RE}\s+\d{{2}}(?=\s)"
    rf"|"
    rf"\d{{2}}{_MONTHS_RE}(?:2\d)?"
    rf")"
)
_CONTRACT_QUERY_RE = re.compile(
    rf"^\s*([A-Z&]+?)\s*(?:{_EXPIRY_TOKEN_RE}\s*)?([1-9]\d*(?:\.\d+)?|0\.\d+)\s*(CE|PE|CALL|PUT)\s*$"
)


def parse_contract_query(query: str) -> tuple[str, float, str] | None:
    """Parses e.g. 'nifty 26000 ce', 'NTPC26DEC315PE', 'SENSEX17DEC2685200CE' -> (underlying, strike, side)."""
    cleaned = re.sub(r"[,:/\-]+", " ", query.strip().upper())
    m = _CONTRACT_QUERY_RE.match(cleaned)
    if not m:
        return None
    underlying = m.group(1)
    strike = float(m.group(2))
    raw_side = m.group(3)
    side = "CE" if raw_side in ("CE", "CALL") else "PE"
    return underlying, strike, side
