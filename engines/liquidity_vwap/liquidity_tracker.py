from datetime import datetime
import os
import sys
from typing import Dict, List, Optional

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from engines.liquidity_vwap.models import ActiveSweep, Candle, LiquidityLevel, LiquidityType


class LiquidityTracker:
    """Tracks PDH/PDL, intraday Fresh Swing Highs/Lows, session VWAP, and sweep events."""

    def __init__(
        self,
        index_name: str,
        fractal_n: int,
        min_sweep: float,
        max_sweep: float,
        mss_displacement_pct: float = 0.0005,
        max_candles_history: int = 500,
    ):
        self.index_name = index_name
        self.fractal_n = fractal_n
        self.min_sweep = min_sweep
        self.max_sweep = max_sweep
        self.mss_displacement_pct = float(mss_displacement_pct)
        self.max_candles_history = max(50, int(max_candles_history))

        self.levels: Dict[str, LiquidityLevel] = {}
        self.candles_1m: List[Candle] = []
        self._cum_pv: float = 0.0
        self._cum_vol: float = 0.0
        self._prev_cum_pv: float = 0.0
        self._prev_cum_vol: float = 0.0
        self.vwap: Optional[float] = None
        self.last_sweep_conflict: Optional[Dict] = None

        self.mss_direction: Optional[str] = None
        self.mss_confirmed_at: Optional[datetime] = None
        self.mss_break_level_id: Optional[str] = None
        self.mss_break_price: Optional[float] = None
        self._mss_broken_levels: set[str] = set()
        self._fsh_consec_above: Dict[str, int] = {}
        self._fsl_consec_below: Dict[str, int] = {}

    def set_previous_day_levels(self, pdh: float, pdl: float, ts: datetime) -> None:
        self.levels["PDH"] = LiquidityLevel(
            level_id="PDH",
            liq_type=LiquidityType.PDH,
            price=pdh,
            created_at=ts,
            is_high=True,
        )
        self.levels["PDL"] = LiquidityLevel(
            level_id="PDL",
            liq_type=LiquidityType.PDL,
            price=pdl,
            created_at=ts,
            is_high=False,
        )

    def on_1m_candle(self, candle: Candle, allow_fresh_marking: bool) -> bool:
        """Processes a 1m candle with live timestamp deduplication. Returns True if bar is new."""
        if self.candles_1m:
            last_ts = self.candles_1m[-1].timestamp
            if candle.timestamp < last_ts:
                return False
            if candle.timestamp == last_ts:
                self.candles_1m[-1] = candle
                self._recompute_last_vwap(candle)
                return False

        self._prev_cum_pv = self._cum_pv
        self._prev_cum_vol = self._cum_vol
        self.candles_1m.append(candle)
        self._update_vwap(candle)

        if allow_fresh_marking:
            self._detect_fresh_fractals()
        self._evaluate_mss(candle)
        if len(self.candles_1m) > self.max_candles_history:
            self.candles_1m = self.candles_1m[-self.max_candles_history :]
            self._prune_auxiliary_state()
        return True

    def _prune_auxiliary_state(self) -> None:
        """Bounds auxiliary MSS/level tracking sets and dicts to prevent unbounded memory growth."""
        active_ids = {lid for lid, lvl in self.levels.items() if not lvl.used}
        self._fsh_consec_above = {k: v for k, v in self._fsh_consec_above.items() if k in active_ids}
        self._fsl_consec_below = {k: v for k, v in self._fsl_consec_below.items() if k in active_ids}
        self._mss_broken_levels &= set(self.levels.keys())
        if len(self.levels) > self.max_candles_history:
            keep = {}
            for lid in ("PDH", "PDL"):
                if lid in self.levels:
                    keep[lid] = self.levels[lid]
            used_other = [
                (lvl.created_at, lid, lvl)
                for lid, lvl in self.levels.items()
                if lid not in ("PDH", "PDL") and lvl.used
            ]
            for lid, lvl in self.levels.items():
                if lid not in ("PDH", "PDL") and not lvl.used:
                    keep[lid] = lvl
            rem_cap = max(0, self.max_candles_history - len(keep))
            if rem_cap > 0 and used_other:
                used_other.sort(key=lambda x: x[0])
                for _, lid, lvl in used_other[-rem_cap:]:
                    keep[lid] = lvl
            self.levels = keep
            self._mss_broken_levels &= set(self.levels.keys())

    def _recompute_last_vwap(self, candle: Candle) -> None:
        # Pure spot index candles have volume=0; never fabricate synthetic equal-weight VWAP.
        if candle.volume <= 0:
            self._cum_pv = self._prev_cum_pv
            self._cum_vol = self._prev_cum_vol
            self.vwap = (self._cum_pv / self._cum_vol) if self._cum_vol > 0 else None
            return
        typical_price = (candle.high + candle.low + candle.close) / 3.0
        self._cum_pv = self._prev_cum_pv + (typical_price * candle.volume)
        self._cum_vol = self._prev_cum_vol + candle.volume
        self.vwap = (self._cum_pv / self._cum_vol) if self._cum_vol > 0 else None

    def _update_vwap(self, candle: Candle) -> None:
        if candle.volume <= 0:
            return
        typical_price = (candle.high + candle.low + candle.close) / 3.0
        self._cum_pv += typical_price * candle.volume
        self._cum_vol += candle.volume
        self.vwap = (self._cum_pv / self._cum_vol) if self._cum_vol > 0 else None

    def _detect_fresh_fractals(self) -> None:
        n = self.fractal_n
        if len(self.candles_1m) < (2 * n + 1):
            return

        pivot_idx = len(self.candles_1m) - 1 - n
        pivot = self.candles_1m[pivot_idx]
        window = self.candles_1m[pivot_idx - n : pivot_idx + n + 1]

        if pivot.high == max(c.high for c in window):
            lvl_id = f"FSH_{pivot.timestamp.strftime('%H%M')}"
            if lvl_id not in self.levels:
                self.levels[lvl_id] = LiquidityLevel(
                    level_id=lvl_id,
                    liq_type=LiquidityType.FRESH_SWING_HIGH,
                    price=pivot.high,
                    created_at=pivot.timestamp,
                    is_high=True,
                )

        if pivot.low == min(c.low for c in window):
            lvl_id = f"FSL_{pivot.timestamp.strftime('%H%M')}"
            if lvl_id not in self.levels:
                self.levels[lvl_id] = LiquidityLevel(
                    level_id=lvl_id,
                    liq_type=LiquidityType.FRESH_SWING_LOW,
                    price=pivot.low,
                    created_at=pivot.timestamp,
                    is_high=False,
                )

    def _evaluate_mss(self, candle: Candle) -> None:
        """Tracks 1m MSS confirmation via >=0.05% displacement close or 2 consecutive closes beyond FSH/FSL."""
        if candle.close <= 0.0:
            return
        bull_hit: Optional[LiquidityLevel] = None
        bear_hit: Optional[LiquidityLevel] = None

        for lvl in self.levels.values():
            if (
                lvl.used
                or lvl.mss_invalidated
                or lvl.level_id in self._mss_broken_levels
                or lvl.created_at.replace(tzinfo=None) >= candle.timestamp.replace(tzinfo=None)
            ):
                continue
            if lvl.liq_type == LiquidityType.FRESH_SWING_HIGH:
                if candle.close > lvl.price:
                    consec = self._fsh_consec_above.get(lvl.level_id, 0) + 1
                    self._fsh_consec_above[lvl.level_id] = consec
                    disp_px = lvl.price * (1.0 + self.mss_displacement_pct)
                    if candle.close >= disp_px or consec >= 2:
                        bull_hit = lvl
                else:
                    self._fsh_consec_above[lvl.level_id] = 0
            elif lvl.liq_type == LiquidityType.FRESH_SWING_LOW:
                if candle.close < lvl.price:
                    consec = self._fsl_consec_below.get(lvl.level_id, 0) + 1
                    self._fsl_consec_below[lvl.level_id] = consec
                    disp_px = lvl.price * (1.0 - self.mss_displacement_pct)
                    if candle.close <= disp_px or consec >= 2:
                        bear_hit = lvl
                else:
                    self._fsl_consec_below[lvl.level_id] = 0

        if bull_hit is not None and bear_hit is None:
            self._mss_broken_levels.add(bull_hit.level_id)
            self.mss_direction = "BULLISH"
            self.mss_confirmed_at = candle.timestamp
            self.mss_break_level_id = bull_hit.level_id
            self.mss_break_price = bull_hit.price
        elif bear_hit is not None and bull_hit is None:
            self._mss_broken_levels.add(bear_hit.level_id)
            self.mss_direction = "BEARISH"
            self.mss_confirmed_at = candle.timestamp
            self.mss_break_level_id = bear_hit.level_id
            self.mss_break_price = bear_hit.price

    def prune_opposite_levels_on_mss(self, now_dt: datetime) -> List[str]:
        """Prunes stale opposite-side FSH/FSL levels formed prior to confirmed MSS."""
        if not self.mss_direction or self.mss_confirmed_at is None:
            return []

        pruned: List[str] = []
        if self.mss_direction == "BULLISH":
            post_fsl = [
                lvl.price
                for lvl in self.levels.values()
                if lvl.liq_type == LiquidityType.FRESH_SWING_LOW and lvl.created_at > self.mss_confirmed_at
            ]
            protected_low = (
                min(post_fsl)
                if post_fsl
                else min(
                    (c.low for c in self.candles_1m if c.timestamp >= self.mss_confirmed_at),
                    default=self.mss_break_price,
                )
            )
            for lvl in self.levels.values():
                if lvl.used:
                    continue
                if lvl.liq_type == LiquidityType.FRESH_SWING_HIGH and lvl.created_at <= self.mss_confirmed_at:
                    lvl.used = True
                    lvl.mss_invalidated = True
                    pruned.append(lvl.level_id)
                elif (
                    lvl.liq_type == LiquidityType.FRESH_SWING_LOW
                    and lvl.created_at < self.mss_confirmed_at
                    and protected_low is not None
                    and lvl.price < protected_low
                ):
                    lvl.used = True
                    lvl.mss_invalidated = True
                    pruned.append(lvl.level_id)
        elif self.mss_direction == "BEARISH":
            post_fsh = [
                lvl.price
                for lvl in self.levels.values()
                if lvl.liq_type == LiquidityType.FRESH_SWING_HIGH and lvl.created_at > self.mss_confirmed_at
            ]
            protected_high = (
                max(post_fsh)
                if post_fsh
                else max(
                    (c.high for c in self.candles_1m if c.timestamp >= self.mss_confirmed_at),
                    default=self.mss_break_price,
                )
            )
            for lvl in self.levels.values():
                if lvl.used:
                    continue
                if lvl.liq_type == LiquidityType.FRESH_SWING_LOW and lvl.created_at <= self.mss_confirmed_at:
                    lvl.used = True
                    lvl.mss_invalidated = True
                    pruned.append(lvl.level_id)
                elif (
                    lvl.liq_type == LiquidityType.FRESH_SWING_HIGH
                    and lvl.created_at < self.mss_confirmed_at
                    and protected_high is not None
                    and lvl.price > protected_high
                ):
                    lvl.used = True
                    lvl.mss_invalidated = True
                    pruned.append(lvl.level_id)
        return sorted(pruned)

    def scan_for_sweep(self, candle: Candle, allowed_types: List[LiquidityType]) -> Optional[ActiveSweep]:
        self.last_sweep_conflict = None
        high_matches: List[LiquidityLevel] = []
        low_matches: List[LiquidityLevel] = []

        for lvl in self.levels.values():
            if lvl.used or lvl.liq_type not in allowed_types:
                continue

            if lvl.is_high:
                overshoot = candle.high - lvl.price
                if overshoot > self.max_sweep:
                    # Genuine trend breakout; invalidate level so we don't fade a runaway move
                    lvl.used = True
                elif overshoot >= self.min_sweep:
                    high_matches.append(lvl)
            else:
                overshoot = lvl.price - candle.low
                if overshoot > self.max_sweep:
                    lvl.used = True
                elif overshoot >= self.min_sweep:
                    low_matches.append(lvl)

        # T18 conflict rule: simultaneous opposing sweeps must not produce ambiguous orders
        if high_matches and low_matches:
            for lvl in high_matches + low_matches:
                lvl.used = True
            self.last_sweep_conflict = {
                "high_levels": [l.level_id for l in high_matches],
                "low_levels": [l.level_id for l in low_matches],
                "candle_ts": candle.timestamp.isoformat(),
            }
            return None

        if high_matches:
            high_matches.sort(
                key=lambda l: (0 if l.liq_type == LiquidityType.PDH else 1, -l.price, l.created_at)
            )
            winner = high_matches[0]
            winner.swept = True
            return ActiveSweep(
                level=winner,
                sweep_candle_time=candle.timestamp,
                sweep_extreme=candle.high,
            )

        if low_matches:
            low_matches.sort(
                key=lambda l: (0 if l.liq_type == LiquidityType.PDL else 1, l.price, l.created_at)
            )
            winner = low_matches[0]
            winner.swept = True
            return ActiveSweep(
                level=winner,
                sweep_candle_time=candle.timestamp,
                sweep_extreme=candle.low,
            )

        return None
