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

    def __init__(self, index_name: str, fractal_n: int, min_sweep: float, max_sweep: float):
        self.index_name = index_name
        self.fractal_n = fractal_n
        self.min_sweep = min_sweep
        self.max_sweep = max_sweep

        self.levels: Dict[str, LiquidityLevel] = {}
        self.candles_1m: List[Candle] = []
        self._cum_pv: float = 0.0
        self._cum_vol: float = 0.0
        self._prev_cum_pv: float = 0.0
        self._prev_cum_vol: float = 0.0
        self.vwap: Optional[float] = None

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
        return True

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

    def scan_for_sweep(self, candle: Candle, allowed_types: List[LiquidityType]) -> Optional[ActiveSweep]:
        for lvl in self.levels.values():
            if lvl.used or lvl.liq_type not in allowed_types:
                continue

            if lvl.is_high:
                overshoot = candle.high - lvl.price
                if self.min_sweep <= overshoot <= self.max_sweep:
                    lvl.swept = True
                    return ActiveSweep(
                        level=lvl,
                        sweep_candle_time=candle.timestamp,
                        sweep_extreme=candle.high,
                    )
                elif overshoot > self.max_sweep:
                    # Genuine trend breakout; invalidate level so we don't fade a runaway move
                    lvl.used = True
            else:
                overshoot = lvl.price - candle.low
                if self.min_sweep <= overshoot <= self.max_sweep:
                    lvl.swept = True
                    return ActiveSweep(
                        level=lvl,
                        sweep_candle_time=candle.timestamp,
                        sweep_extreme=candle.low,
                    )
                elif overshoot > self.max_sweep:
                    lvl.used = True

        return None
