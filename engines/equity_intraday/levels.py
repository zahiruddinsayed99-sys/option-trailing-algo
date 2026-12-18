"""Liquidity level engine: ORH/ORL, 5-bar fractals, EQH/EQL, isolated clustering, and MSS."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
from enum import Enum
import json
import os
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_MARKET_REGIME_PATH = os.path.join(REPO_ROOT, "logs", "market_regime_state.json")


class LevelType(str, Enum):
    PDH = "PDH"
    PDL = "PDL"
    EQH = "EQH"
    EQL = "EQL"
    ORH = "ORH"
    ORL = "ORL"
    FSH = "FSH"
    FSL = "FSL"


TIER_MAP: Dict[LevelType, int] = {
    LevelType.PDH: 1,
    LevelType.PDL: 1,
    LevelType.EQH: 1,
    LevelType.EQL: 1,
    LevelType.ORH: 2,
    LevelType.ORL: 2,
    LevelType.FSH: 3,
    LevelType.FSL: 3,
}

SUB_PRIORITY_MAP: Dict[LevelType, int] = {
    LevelType.PDH: 0,
    LevelType.PDL: 0,
    LevelType.EQH: 1,
    LevelType.EQL: 1,
    LevelType.ORH: 2,
    LevelType.ORL: 2,
    LevelType.FSH: 3,
    LevelType.FSL: 3,
}


@dataclass
class Candle3m:
    timestamp: datetime.datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class EquityLevel:
    level_id: str
    liq_type: LevelType
    price: float
    is_high: bool
    tier: int
    created_at: datetime.datetime
    confirmed_at: Optional[datetime.datetime] = None
    swept: bool = False
    used: bool = False
    superseded_by: Optional[str] = None
    clustered_ids: List[str] = field(default_factory=list)
    mss_invalidated: bool = False
    status: str = "ACTIVE"


def cluster_levels(
    levels: List[EquityLevel],
    cluster_pct: float = 0.08,
) -> List[EquityLevel]:
    """
    Isolated High-vs-Low clustering within `cluster_pct` (0.08%) anchored to highest tier:
    Tier 1 (PDH/PDL/EQH/EQL) > Tier 2 (ORH/ORL) > Tier 3 (FSH/FSL).
    """
    active = [lvl for lvl in levels if not lvl.used and not lvl.superseded_by]
    tol = float(cluster_pct) / 100.0
    result: List[EquityLevel] = []

    for is_high_side in (True, False):
        side_levels = [lvl for lvl in active if lvl.is_high is is_high_side]
        side_levels.sort(
            key=lambda x: (
                int(x.tier),
                SUB_PRIORITY_MAP.get(x.liq_type, 9),
                x.created_at,
                -x.price if is_high_side else x.price,
            )
        )
        assigned = set()
        for idx, anchor in enumerate(side_levels):
            if idx in assigned:
                continue
            assigned.add(idx)
            merged_ids = [anchor.level_id]
            for jdx in range(idx + 1, len(side_levels)):
                if jdx in assigned:
                    continue
                cand = side_levels[jdx]
                denom = min(anchor.price, cand.price)
                if denom > 0.0 and (abs(cand.price - anchor.price) / denom) <= tol:
                    assigned.add(jdx)
                    merged_ids.append(cand.level_id)
            anchor_copy = EquityLevel(
                level_id=anchor.level_id,
                liq_type=anchor.liq_type,
                price=anchor.price,
                is_high=anchor.is_high,
                tier=anchor.tier,
                created_at=anchor.created_at,
                confirmed_at=anchor.confirmed_at,
                swept=anchor.swept,
                used=anchor.used,
                superseded_by=anchor.superseded_by,
                clustered_ids=merged_ids,
                mss_invalidated=anchor.mss_invalidated,
                status=anchor.status,
            )
            result.append(anchor_copy)

    result.sort(key=lambda x: (int(x.tier), SUB_PRIORITY_MAP.get(x.liq_type, 9), x.created_at))
    return result


class MarketRegimePublisher:
    """Publishes per-symbol MSS invalidation and regime state to logs/market_regime_state.json."""

    def __init__(self, path: str = DEFAULT_MARKET_REGIME_PATH):
        self.path = path
        self.symbols: Dict[str, dict] = {}

    def update_symbol(self, symbol: str, payload: dict, write: bool = True) -> dict:
        sym_u = str(symbol).upper()
        self.symbols[sym_u] = dict(payload)
        if write:
            self.flush()
        return self.symbols[sym_u]

    def flush(self) -> None:
        mss_syms = [
            s for s, info in self.symbols.items()
            if info.get("mss_high_invalidated") or info.get("mss_low_invalidated")
        ]
        out = {
            "updated_at": datetime.datetime.now(IST).isoformat(),
            "mss_invalidated_symbols": sorted(mss_syms),
            "symbols": self.symbols,
        }
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
        os.replace(tmp_path, self.path)


class SymbolLevelEngine:
    """
    Per-symbol V2.1 liquidity structure tracker:
      - 09:15-10:15 IST ORH/ORL construction & lock
      - 5-bar fractal pivots (FSH/FSL) confirmed on bar i+2 close
      - 0.05% EQH/EQL Tier-1 upgrade
      - Isolated High vs Low 0.08% clustering anchored to highest tier
      - Non-self-invalidating MSS_INVALIDATED (>0.60% close or 2 consecutive closes beyond Tier-1/2 + VWAP)
    """

    def __init__(
        self,
        symbol: str,
        or_start: datetime.time = datetime.time(9, 15),
        or_end: datetime.time = datetime.time(10, 15),
        eq_cluster_pct: float = 0.05,
        level_cluster_pct: float = 0.08,
        mss_invalidate_pct: float = 0.60,
        regime_publisher: Optional[MarketRegimePublisher] = None,
    ):
        self.symbol = str(symbol).upper()
        self.or_start = or_start
        self.or_end = or_end
        self.eq_cluster_pct = float(eq_cluster_pct)
        self.level_cluster_pct = float(level_cluster_pct)
        self.mss_invalidate_pct = float(mss_invalidate_pct)
        self.regime_publisher = regime_publisher

        self.levels: Dict[str, EquityLevel] = {}
        self.candles: List[Candle3m] = []
        self._seen_ts = set()

        self.orh: Optional[float] = None
        self.orl: Optional[float] = None
        self.orh_ts: Optional[datetime.datetime] = None
        self.orl_ts: Optional[datetime.datetime] = None
        self.or_bar_count: int = 0
        self.or_locked: bool = False

        self.cum_pv: float = 0.0
        self.cum_vol: float = 0.0
        self.session_vwap: float = 0.0

        self.mss_high_invalidated: bool = False
        self.mss_low_invalidated: bool = False
        self.mss_events: List[dict] = []
        self._mss_invalidated_levels = set()
        self._consec_above: Dict[str, int] = {}
        self._consec_below: Dict[str, int] = {}

    def set_pdh_pdl(self, pdh: float, pdl: float, ts: Optional[datetime.datetime] = None) -> None:
        ref_ts = ts or datetime.datetime.now(IST)
        if ref_ts.tzinfo is None:
            ref_ts = ref_ts.replace(tzinfo=IST)
        if pdh > 0.0:
            pdh_inv = "PDH" in self._mss_invalidated_levels
            self.levels["PDH"] = EquityLevel(
                level_id="PDH",
                liq_type=LevelType.PDH,
                price=round(float(pdh), 2),
                is_high=True,
                tier=1,
                created_at=ref_ts,
                confirmed_at=ref_ts,
                mss_invalidated=pdh_inv,
                status="CONSUMED" if pdh_inv else "ACTIVE",
            )
        if pdl > 0.0:
            pdl_inv = "PDL" in self._mss_invalidated_levels
            self.levels["PDL"] = EquityLevel(
                level_id="PDL",
                liq_type=LevelType.PDL,
                price=round(float(pdl), 2),
                is_high=False,
                tier=1,
                created_at=ref_ts,
                confirmed_at=ref_ts,
                mss_invalidated=pdl_inv,
                status="CONSUMED" if pdl_inv else "ACTIVE",
            )

    def lock_opening_range(self, reason: str = "10:15:00_IST") -> bool:
        if self.or_locked:
            return self.orh is not None and self.orl is not None
        self.or_locked = True
        if self.orh is None or self.orl is None or self.orh < self.orl:
            return False
        orh_dt = self.orh_ts or datetime.datetime.now(IST)
        orl_dt = self.orl_ts or datetime.datetime.now(IST)
        orh_inv = "ORH" in self._mss_invalidated_levels
        orl_inv = "ORL" in self._mss_invalidated_levels
        self.levels["ORH"] = EquityLevel(
            level_id="ORH",
            liq_type=LevelType.ORH,
            price=round(float(self.orh), 2),
            is_high=True,
            tier=2,
            created_at=orh_dt,
            confirmed_at=orh_dt,
            mss_invalidated=orh_inv,
            status="CONSUMED" if orh_inv else "ACTIVE",
        )
        self.levels["ORL"] = EquityLevel(
            level_id="ORL",
            liq_type=LevelType.ORL,
            price=round(float(self.orl), 2),
            is_high=False,
            tier=2,
            created_at=orl_dt,
            confirmed_at=orl_dt,
            mss_invalidated=orl_inv,
            status="CONSUMED" if orl_inv else "ACTIVE",
        )
        # Mark any pre-10:15 Tier-3 FSH/FSL already broken before OR lock as used
        for lvl in self.levels.values():
            if lvl.tier == 3 and not lvl.used and lvl.confirmed_at is not None:
                for bar in self.candles:
                    if bar.timestamp <= lvl.confirmed_at:
                        continue
                    if bar.timestamp.time() >= self.or_end:
                        break
                    if lvl.is_high and bar.close > lvl.price:
                        lvl.used = True
                        break
                    if (not lvl.is_high) and bar.close < lvl.price:
                        lvl.used = True
                        break
        return True

    def on_3m_candle(
        self,
        candle: Candle3m,
        allow_auto_lock: bool = True,
        publish_regime: bool = True,
    ) -> dict:
        """Processes a finalized 3m candle: VWAP, ORH/ORL, 5-bar fractals, EQH/EQL, and MSS."""
        ts = candle.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=IST)
        else:
            ts = ts.astimezone(IST)
        candle = Candle3m(
            timestamp=ts,
            open=float(candle.open),
            high=float(candle.high),
            low=float(candle.low),
            close=float(candle.close),
            volume=float(candle.volume or 0.0),
        )
        if ts in self._seen_ts or candle.high <= 0.0 or candle.low <= 0.0 or candle.high < candle.low:
            return {"added": False, "new_levels": [], "mss_events": []}

        self._seen_ts.add(ts)
        self.candles.append(candle)

        # Update cumulative Session VWAP
        if candle.volume > 0.0:
            typ_px = (candle.high + candle.low + candle.close) / 3.0
            self.cum_pv += typ_px * candle.volume
            self.cum_vol += candle.volume
        if self.cum_vol > 0.0:
            self.session_vwap = round(self.cum_pv / self.cum_vol, 2)
        elif self.session_vwap <= 0.0:
            self.session_vwap = round(candle.close, 2)

        c_t = ts.time()
        if not self.or_locked:
            if self.or_start <= c_t < self.or_end:
                self.or_bar_count += 1
                if self.orh is None or candle.high > self.orh:
                    self.orh = round(candle.high, 2)
                    self.orh_ts = ts
                if self.orl is None or candle.low < self.orl:
                    self.orl = round(candle.low, 2)
                    self.orl_ts = ts
            elif c_t >= self.or_end and allow_auto_lock:
                self.lock_opening_range(reason="10:15:00_IST_BOUNDARY")

        new_levels = self._detect_5bar_fractals_and_eq()
        mss_triggered = self._evaluate_mss_invalidation(candle, publish=publish_regime)
        return {
            "added": True,
            "new_levels": new_levels,
            "mss_events": mss_triggered,
        }

    def _detect_5bar_fractals_and_eq(self) -> List[EquityLevel]:
        """Detects 5-bar fractal pivots (window [i-2..i+2] confirmed on i+2 close) and upgrades EQH/EQL."""
        created: List[EquityLevel] = []
        if len(self.candles) < 5:
            return created

        pivot_idx = len(self.candles) - 3
        pivot = self.candles[pivot_idx]
        confirm_bar = self.candles[-1]
        window = self.candles[pivot_idx - 2 : pivot_idx + 3]

        if pivot.high == max(c.high for c in window):
            lvl_id = f"FSH_{pivot.timestamp.strftime('%H%M')}"
            if lvl_id not in self.levels:
                fsh = EquityLevel(
                    level_id=lvl_id,
                    liq_type=LevelType.FSH,
                    price=round(pivot.high, 2),
                    is_high=True,
                    tier=3,
                    created_at=pivot.timestamp,
                    confirmed_at=confirm_bar.timestamp,
                )
                self.levels[lvl_id] = fsh
                created.append(fsh)
                eq_lvl = self._try_upgrade_equal_level(fsh)
                if eq_lvl is not None:
                    created.append(eq_lvl)

        if pivot.low == min(c.low for c in window):
            lvl_id = f"FSL_{pivot.timestamp.strftime('%H%M')}"
            if lvl_id not in self.levels:
                fsl = EquityLevel(
                    level_id=lvl_id,
                    liq_type=LevelType.FSL,
                    price=round(pivot.low, 2),
                    is_high=False,
                    tier=3,
                    created_at=pivot.timestamp,
                    confirmed_at=confirm_bar.timestamp,
                )
                self.levels[lvl_id] = fsl
                created.append(fsl)
                eq_lvl = self._try_upgrade_equal_level(fsl)
                if eq_lvl is not None:
                    created.append(eq_lvl)

        return created

    def _try_upgrade_equal_level(self, new_lvl: EquityLevel) -> Optional[EquityLevel]:
        """Upgrades two distinct same-side pivots within 0.05% into a Tier-1 EQH/EQL level."""
        tol = self.eq_cluster_pct / 100.0
        eq_type = LevelType.EQH if new_lvl.is_high else LevelType.EQL
        prefix = "EQH" if new_lvl.is_high else "EQL"

        # 1. If an existing active EQH/EQL matches within 0.05%, merge new_lvl into it
        for existing in list(self.levels.values()):
            if existing.used or existing.superseded_by:
                continue
            if existing.liq_type == eq_type and existing.created_at != new_lvl.created_at:
                denom = min(existing.price, new_lvl.price)
                if denom > 0.0 and abs(existing.price - new_lvl.price) / denom <= tol:
                    existing.price = round(
                        max(existing.price, new_lvl.price) if new_lvl.is_high else min(existing.price, new_lvl.price),
                        2,
                    )
                    new_lvl.superseded_by = existing.level_id
                    return existing

        # 2. Match against a distinct prior FSH/FSL (or ORH/ORL from a different pivot timestamp)
        match_types = {LevelType.FSH, LevelType.ORH} if new_lvl.is_high else {LevelType.FSL, LevelType.ORL}
        for existing in list(self.levels.values()):
            if existing.level_id == new_lvl.level_id:
                continue
            if existing.used or existing.superseded_by or existing.liq_type not in match_types:
                continue
            if existing.created_at == new_lvl.created_at:
                continue
            denom = min(existing.price, new_lvl.price)
            if denom > 0.0 and abs(existing.price - new_lvl.price) / denom <= tol:
                eq_id = f"{prefix}_{new_lvl.created_at.strftime('%H%M')}"
                eq_price = round(
                    max(existing.price, new_lvl.price) if new_lvl.is_high else min(existing.price, new_lvl.price),
                    2,
                )
                eq_lvl = EquityLevel(
                    level_id=eq_id,
                    liq_type=eq_type,
                    price=eq_price,
                    is_high=new_lvl.is_high,
                    tier=1,
                    created_at=new_lvl.created_at,
                    confirmed_at=new_lvl.confirmed_at,
                    clustered_ids=[existing.level_id, new_lvl.level_id],
                )
                self.levels[eq_id] = eq_lvl
                new_lvl.superseded_by = eq_id
                if existing.liq_type in (LevelType.FSH, LevelType.FSL):
                    existing.superseded_by = eq_id
                return eq_lvl
        return None

    def _evaluate_mss_invalidation(self, candle: Candle3m, publish: bool = True) -> List[dict]:
        """
        Non-self-invalidating MSS_INVALIDATED check:
        >0.60% close OR 2 consecutive 3m closes beyond a Tier-1/2 level on trend-aligned side of Session VWAP.
        """
        events: List[dict] = []
        if self.session_vwap <= 0.0:
            return events

        tier12_levels = [
            lvl for lvl in self.levels.values()
            if lvl.tier in (1, 2)
            and not lvl.superseded_by
            and not lvl.mss_invalidated
            and lvl.status != "CONSUMED"
            and lvl.level_id not in self._mss_invalidated_levels
        ]
        changed = False

        for lvl in tier12_levels:
            lid = lvl.level_id
            if lvl.is_high:
                if candle.close > lvl.price and candle.close > self.session_vwap:
                    self._consec_above[lid] = self._consec_above.get(lid, 0) + 1
                    ext_pct = ((candle.close - lvl.price) / lvl.price) * 100.0
                    if ext_pct > self.mss_invalidate_pct or self._consec_above[lid] >= 2:
                        reason = (
                            f"close_gt_{self.mss_invalidate_pct:.2f}pct({ext_pct:.2f}%)"
                            if ext_pct > self.mss_invalidate_pct
                            else f"2_consec_closes_above_{lid}"
                        )
                        if not self.mss_high_invalidated:
                            self.mss_high_invalidated = True
                            changed = True
                        self.mark_level_mss_invalidated(lid)
                        ev = {
                            "event": "MSS_INVALIDATED",
                            "side": "HIGH",
                            "blocked_direction": "SHORT",
                            "level_id": lid,
                            "level_price": lvl.price,
                            "close": candle.close,
                            "vwap": self.session_vwap,
                            "reason": reason,
                            "ts": candle.timestamp.isoformat(),
                        }
                        self.mss_events.append(ev)
                        events.append(ev)
                else:
                    self._consec_above[lid] = 0
            else:
                if candle.close < lvl.price and candle.close < self.session_vwap:
                    self._consec_below[lid] = self._consec_below.get(lid, 0) + 1
                    ext_pct = ((lvl.price - candle.close) / lvl.price) * 100.0
                    if ext_pct > self.mss_invalidate_pct or self._consec_below[lid] >= 2:
                        reason = (
                            f"close_gt_{self.mss_invalidate_pct:.2f}pct({ext_pct:.2f}%)"
                            if ext_pct > self.mss_invalidate_pct
                            else f"2_consec_closes_below_{lid}"
                        )
                        if not self.mss_low_invalidated:
                            self.mss_low_invalidated = True
                            changed = True
                        self.mark_level_mss_invalidated(lid)
                        ev = {
                            "event": "MSS_INVALIDATED",
                            "side": "LOW",
                            "blocked_direction": "LONG",
                            "level_id": lid,
                            "level_price": lvl.price,
                            "close": candle.close,
                            "vwap": self.session_vwap,
                            "reason": reason,
                            "ts": candle.timestamp.isoformat(),
                        }
                        self.mss_events.append(ev)
                        events.append(ev)
                else:
                    self._consec_below[lid] = 0

        if changed and publish and self.regime_publisher is not None:
            self.publish_regime_state(write=True)
        return events

    def publish_regime_state(self, write: bool = True) -> dict:
        if self.mss_high_invalidated and not self.mss_low_invalidated:
            bias = "BULLISH_BREAKOUT"
        elif self.mss_low_invalidated and not self.mss_high_invalidated:
            bias = "BEARISH_BREAKDOWN"
        elif self.mss_high_invalidated and self.mss_low_invalidated:
            bias = "TWO_SIDED_EXPANSION"
        else:
            bias = "RANGE_ROTATION"

        payload = {
            "symbol": self.symbol,
            "mss_high_invalidated": self.mss_high_invalidated,
            "mss_low_invalidated": self.mss_low_invalidated,
            "mss_invalidated": self.mss_high_invalidated or self.mss_low_invalidated,
            "trend_bias": bias,
            "session_vwap": self.session_vwap,
            "orh": self.orh,
            "orl": self.orl,
            "or_locked": self.or_locked,
            "last_event": self.mss_events[-1] if self.mss_events else None,
            "ts": datetime.datetime.now(IST).isoformat(),
        }
        if self.regime_publisher is not None:
            self.regime_publisher.update_symbol(self.symbol, payload, write=write)
        return payload

    def get_active_clustered_levels(self) -> List[EquityLevel]:
        """Returns isolated High/Low 0.08%-clustered active levels anchored to highest tier."""
        return cluster_levels(list(self.levels.values()), cluster_pct=self.level_cluster_pct)

    def mark_level_used(self, level_id: str) -> None:
        if level_id in self.levels:
            self.levels[level_id].used = True

    def mark_level_mss_invalidated(self, level_id: str) -> None:
        """Marks a level as CONSUMED for MSS invalidation so MSS_INVALIDATED emits at most once."""
        self._mss_invalidated_levels.add(level_id)
        if level_id in self.levels:
            self.levels[level_id].mss_invalidated = True
            self.levels[level_id].status = "CONSUMED"

    def is_side_invalidated(self, is_high: bool) -> bool:
        return self.mss_high_invalidated if is_high else self.mss_low_invalidated
