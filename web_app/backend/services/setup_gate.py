"""Stage 2 Direction Lock, Stage 3 4/4 Setup Gate, and Deterministic 3m Shadow Replay."""

from __future__ import annotations

import datetime
from typing import Any

from web_app.backend.config import (
    IST,
    MAX_EXTENSION_PCT,
    MIN_VOLUME_RATIO,
    TRADING_WINDOW_END_HHMM,
    TRADING_WINDOW_START_HHMM,
)
from web_app.backend.schemas import (
    DualEntryPlan,
    GateCondition,
    IndicatorSnapshot,
    SetupEvaluateResponse,
    SetupInspectResponse,
    ShadowReplayEvent,
    ShadowReplayResponse,
    StrategyScorecard,
    VirtualLifecycle,
)
from web_app.backend.services.risk_math import build_dual_entry_plans, build_order_ticket


def _parse_bar_ts(ts_val: Any) -> datetime.datetime | None:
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


def _ema_series(vals: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def compute_closed_bar_indicators(
    bars: list[dict[str, Any]],
    exchange: str = "NSE",
    interval: str = "3m",
    now_ist: datetime.datetime | None = None,
) -> IndicatorSnapshot | None:
    """Computes strictly closed-bar VWAP, 9EMA, 21EMA, ext_pct, and volume ratio."""
    if not bars or len(bars) < 4:
        return None

    ref_now = now_ist or datetime.datetime.now(IST)
    bar_mins = _interval_minutes(interval)
    last_ts = _parse_bar_ts(bars[-1].get("timestamp"))
    has_forming = (
        last_ts is not None
        and (last_ts + datetime.timedelta(minutes=bar_mins)) > ref_now
        and len(bars) >= 5
    )
    closed_bars = bars[:-1] if has_forming else bars

    closes = [float(b["close"]) for b in closed_bars]
    opens = [float(b["open"]) for b in closed_bars]
    highs = [float(b["high"]) for b in closed_bars]
    lows = [float(b["low"]) for b in closed_bars]
    vols = [float(b.get("volume", 0) or 0) for b in closed_bars]

    ema9 = _ema_series(closes, 9)[-1]
    ema21 = _ema_series(closes, 21)[-1]

    is_index = exchange.upper().endswith("INDEX")
    cum_pv = 0.0
    cum_v = 0.0
    tp_list = []
    for b in closed_bars:
        tp = (float(b["high"]) + float(b["low"]) + float(b["close"])) / 3.0
        v = 0.0 if is_index else float(b.get("volume", 0) or 0)
        tp_list.append(tp)
        cum_pv += tp * v
        cum_v += v
    vwap = (cum_pv / cum_v) if cum_v > 0 else (sum(tp_list) / len(tp_list))

    if not is_index and len(vols) >= 2 and sum(vols) > 0:
        lookback = vols[-21:-1] if len(vols) > 20 else vols[:-1]
        avg_vol = (sum(lookback) / len(lookback)) if lookback else 0.0
        vol_ratio = (vols[-1] / avg_vol) if avg_vol > 0 else 1.0
    else:
        vol_ratio = None

    last_close = closes[-1]
    prev_low = lows[-2] if len(lows) >= 2 else lows[-1]
    prev_high = highs[-2] if len(highs) >= 2 else highs[-1]
    day_low = min(lows)
    bounce_pct = ((last_close - day_low) / day_low * 100.0) if day_low > 0 else 0.0
    ext_pct = ((last_close - ema9) / ema9 * 100.0) if ema9 > 0 else 0.0

    return IndicatorSnapshot(
        ts=str(closed_bars[-1].get("timestamp", "")),
        open=opens[-1],
        high=highs[-1],
        low=lows[-1],
        close=last_close,
        prev_low=prev_low,
        prev_high=prev_high,
        vwap=round(vwap, 2),
        ema9=round(ema9, 2),
        ema21=round(ema21, 2),
        ext_pct=round(ext_pct, 2),
        vol_ratio=round(vol_ratio, 2) if vol_ratio is not None else None,
        day_low=round(day_low, 2),
        bounce_pct=round(bounce_pct, 2),
        bullish_candle=closes[-1] > opens[-1],
        bearish_candle=closes[-1] < opens[-1],
    )


def _is_within_trading_window(ts_val: datetime.datetime | str | None) -> tuple[bool, str]:
    if isinstance(ts_val, str):
        dt = _parse_bar_ts(ts_val)
    elif isinstance(ts_val, datetime.datetime):
        dt = ts_val if ts_val.tzinfo else ts_val.replace(tzinfo=IST)
    else:
        dt = datetime.datetime.now(IST)

    if dt is None:
        return False, "Invalid timestamp"

    t = (dt.hour, dt.minute)
    in_win = TRADING_WINDOW_START_HHMM <= t <= TRADING_WINDOW_END_HHMM
    label = f"{dt.strftime('%H:%M')} IST (window 09:20–14:45)"
    return in_win, label


def evaluate_direction_lock(
    spot_ind: IndicatorSnapshot | None,
    ce_ind: IndicatorSnapshot | None,
    pe_ind: IndicatorSnapshot | None,
) -> tuple[str, str, str]:
    """Locks 1 clear direction (CE or PE) and blocks the opposite side."""
    if spot_ind is None:
        return "NONE", "BOTH", "Spot 3m bars unavailable"

    spot_bull = spot_ind.close > spot_ind.vwap and spot_ind.ema9 > spot_ind.ema21
    spot_bear = spot_ind.close < spot_ind.vwap and spot_ind.ema9 < spot_ind.ema21

    ce_strong = ce_ind is not None and ce_ind.close > ce_ind.vwap and ce_ind.ema9 >= ce_ind.ema21
    pe_strong = pe_ind is not None and pe_ind.close > pe_ind.vwap and pe_ind.ema9 >= pe_ind.ema21

    if spot_bull and ce_strong:
        return "CE", "PE", "Spot > VWAP & 9>21 EMA + CE > VWAP & 9>=21 EMA"
    if spot_bear and pe_strong:
        return "PE", "CE", "Spot < VWAP & 9<21 EMA + PE > VWAP & 9>=21 EMA"
    return "NONE", "BOTH", "No clean Spot + Option alignment (choppy or divergent)"


def evaluate_setup_gate(
    ce_symbol: str,
    pe_symbol: str,
    lot_size: int,
    spot_bars: list[dict[str, Any]],
    ce_bars: list[dict[str, Any]],
    pe_bars: list[dict[str, Any]],
    underlying_exchange: str = "NSE_INDEX",
    option_exchange: str = "NFO",
    now_ist: datetime.datetime | None = None,
) -> SetupEvaluateResponse:
    """Evaluates Stage 2 Direction Lock and Stage 3 4/4 Closed-Bar Setup Gate."""
    spot_ind = compute_closed_bar_indicators(spot_bars, exchange=underlying_exchange, now_ist=now_ist)
    ce_ind = compute_closed_bar_indicators(ce_bars, exchange=option_exchange, now_ist=now_ist)
    pe_ind = compute_closed_bar_indicators(pe_bars, exchange=option_exchange, now_ist=now_ist)

    direction_lock, blocked_side, lock_reason = evaluate_direction_lock(spot_ind, ce_ind, pe_ind)
    active_ind = ce_ind if direction_lock == "CE" else (pe_ind if direction_lock == "PE" else None)
    active_sym = ce_symbol if direction_lock == "CE" else pe_symbol

    ref_ts = active_ind.ts if active_ind else (spot_ind.ts if spot_ind else now_ist)
    win_ok, win_detail = _is_within_trading_window(ref_ts)

    trend_ok = direction_lock in ("CE", "PE") and active_ind is not None and active_ind.bullish_candle
    trend_detail = lock_reason if trend_ok else f"Waiting alignment/bullish close ({lock_reason})"

    # Pullback rejection: low dipped near/into 9EMA or 21EMA (within 0.6%) and closed above 9EMA
    pullback_ok = False
    pullback_detail = "No active option bars"
    if active_ind is not None and active_ind.ema9 > 0:
        near_ema9 = active_ind.low <= active_ind.ema9 * 1.006
        near_ema21 = active_ind.low <= active_ind.ema21 * 1.008
        reclaimed = active_ind.close > active_ind.ema9 and active_ind.bullish_candle
        pullback_ok = (near_ema9 or near_ema21) and reclaimed
        pullback_detail = (
            f"Low {active_ind.low:.2f} rejected 9/21 EMA ({active_ind.ema9:.2f}/{active_ind.ema21:.2f})"
            if pullback_ok
            else f"Low {active_ind.low:.2f} did not test 9/21 EMA or failed bullish reclaim"
        )

    ext_ok = active_ind is not None and abs(active_ind.ext_pct) <= MAX_EXTENSION_PCT
    ext_detail = (
        f"Ext {active_ind.ext_pct:+.2f}% <= {MAX_EXTENSION_PCT:.1f}%"
        if active_ind is not None
        else "N/A"
    )

    vol_ok = (
        active_ind is not None
        and active_ind.vol_ratio is not None
        and active_ind.vol_ratio >= MIN_VOLUME_RATIO
    )
    vol_detail = (
        f"VolRatio {active_ind.vol_ratio:.2f}x >= {MIN_VOLUME_RATIO:.2f}x"
        if active_ind is not None and active_ind.vol_ratio is not None
        else "Volume ratio unavailable or below 1.25x"
    )

    conditions = [
        GateCondition(name="Trading Window", passed=win_ok, detail=win_detail),
        GateCondition(name="Trend Aligned", passed=trend_ok, detail=trend_detail),
        GateCondition(name="Pullback Rejection (9/21 EMA)", passed=pullback_ok, detail=pullback_detail),
        GateCondition(name="Extension Guard", passed=ext_ok, detail=ext_detail),
        GateCondition(name="Closed-Bar Volume Expansion", passed=vol_ok, detail=vol_detail),
    ]

    gate_passed = all(c.passed for c in conditions)
    ticket = None
    if gate_passed and active_ind is not None and direction_lock in ("CE", "PE"):
        ticket = build_order_ticket(
            symbol=active_sym,
            side=direction_lock,
            lot_size=lot_size,
            entry_ref=active_ind.close,
            vwap=active_ind.vwap,
            prev_low=active_ind.prev_low,
        )

    return SetupEvaluateResponse(
        direction_lock=direction_lock,  # type: ignore[arg-type]
        blocked_side=blocked_side,  # type: ignore[arg-type]
        lock_reason=lock_reason,
        spot_indicators=spot_ind,
        ce_indicators=ce_ind,
        pe_indicators=pe_ind,
        gate_passed=gate_passed,
        conditions=conditions,
        ticket=ticket,
    )


def run_shadow_replay(
    ce_symbol: str,
    pe_symbol: str,
    lot_size: int,
    spot_bars: list[dict[str, Any]],
    ce_bars: list[dict[str, Any]],
    pe_bars: list[dict[str, Any]],
    underlying_exchange: str = "NSE_INDEX",
    option_exchange: str = "NFO",
) -> ShadowReplayResponse:
    """Deterministically replays aligned 3m closed bars chronologically."""
    n = min(len(spot_bars), len(ce_bars), len(pe_bars))
    events: list[ShadowReplayEvent] = []
    triggered = 0

    for i in range(4, n):
        bar_dt = _parse_bar_ts(spot_bars[i].get("timestamp"))
        # Advance ref_now past the current bar close so bar i is treated as closed
        ref_now = (bar_dt + datetime.timedelta(minutes=4)) if bar_dt else None
        res = evaluate_setup_gate(
            ce_symbol=ce_symbol,
            pe_symbol=pe_symbol,
            lot_size=lot_size,
            spot_bars=spot_bars[: i + 1],
            ce_bars=ce_bars[: i + 1],
            pe_bars=pe_bars[: i + 1],
            underlying_exchange=underlying_exchange,
            option_exchange=option_exchange,
            now_ist=ref_now,
        )
        if res.gate_passed:
            triggered += 1
        events.append(
            ShadowReplayEvent(
                bar_ts=str(spot_bars[i].get("timestamp", "")),
                direction_lock=res.direction_lock,
                gate_passed=res.gate_passed,
                entry_ref=res.ticket.entry_ref if res.ticket else None,
                stop_loss=res.ticket.stop_loss if res.ticket else None,
                reason=res.lock_reason,
            )
        )

    return ShadowReplayResponse(
        events=events,
        total_bars=n,
        triggered_count=triggered,
    )


def compute_virtual_lifecycle(
    side: str,
    lot_size: int,
    eval_res: SetupEvaluateResponse,
    ce_symbol: str,
    pe_symbol: str,
    spot_bars: list[dict[str, Any]],
    ce_bars: list[dict[str, Any]],
    pe_bars: list[dict[str, Any]],
    underlying_exchange: str = "NSE_INDEX",
    option_exchange: str = "NFO",
) -> VirtualLifecycle:
    """Computes unbiased 1-lot virtual lifecycle state across today's 3m bars."""
    active_bars = ce_bars if side == "CE" else pe_bars
    active_ind = eval_res.ce_indicators if side == "CE" else eval_res.pe_indicators
    current_ltp = active_ind.close if active_ind else None

    replay = run_shadow_replay(
        ce_symbol=ce_symbol,
        pe_symbol=pe_symbol,
        lot_size=lot_size,
        spot_bars=spot_bars,
        ce_bars=ce_bars,
        pe_bars=pe_bars,
        underlying_exchange=underlying_exchange,
        option_exchange=option_exchange,
    )

    # Find first trigger for the inspected side
    first_idx: int | None = None
    first_ev: ShadowReplayEvent | None = None
    for idx, ev in enumerate(replay.events):
        if ev.gate_passed and ev.direction_lock == side and ev.entry_ref and ev.stop_loss:
            first_idx = idx + 4  # replay starts at bar index 4
            first_ev = ev
            break

    if first_ev is None or first_idx is None:
        if eval_res.gate_passed and eval_res.direction_lock == side and eval_res.ticket:
            t = eval_res.ticket
            return VirtualLifecycle(
                state="ENTRY_TRIGGERED",
                trigger_ts=active_ind.ts if active_ind else None,
                trigger_price=t.entry_ref,
                current_ltp=current_ltp,
                stop_loss=t.stop_loss,
                target_1r=t.target_1r,
                target_2r=t.target_2r,
                r_multiple=0.0,
                virtual_pnl_inr=0.0,
                summary=f"ENTRY TRIGGERED @ {t.entry_ref:.2f} | SL {t.stop_loss:.2f}",
            )
        if eval_res.direction_lock == side:
            cond_map = {c.name: c.passed for c in eval_res.conditions}
            if not cond_map.get("Pullback Rejection (9/21 EMA)", False):
                return VirtualLifecycle(
                    state="WAITING_FOR_ENTRY",
                    current_ltp=current_ltp,
                    summary="Direction aligned; waiting for 9/21 EMA pullback & volume confirmation.",
                )
            return VirtualLifecycle(
                state="TREND_ALIGNED",
                current_ltp=current_ltp,
                summary="Trend aligned; monitoring extension/volume gate.",
            )
        return VirtualLifecycle(
            state="NO_SETUP",
            current_ltp=current_ltp,
            summary=eval_res.lock_reason,
        )

    entry_px = float(first_ev.entry_ref or 0.0)
    sl_px = float(first_ev.stop_loss or 0.0)
    risk = max(entry_px - sl_px, entry_px * 0.05)
    t1r = round(entry_px + risk, 2)
    t2r = round(entry_px + 2.0 * risk, 2)

    # If triggered on the very last bar
    if first_idx >= len(active_bars) - 1:
        return VirtualLifecycle(
            state="ENTRY_TRIGGERED",
            trigger_ts=first_ev.bar_ts,
            trigger_price=entry_px,
            current_ltp=current_ltp,
            stop_loss=sl_px,
            target_1r=t1r,
            target_2r=t2r,
            r_multiple=0.0,
            virtual_pnl_inr=0.0,
            summary=f"FRESH ENTRY_TRIGGERED @ {entry_px:.2f} | SL {sl_px:.2f}",
        )

    # Walk subsequent bars for SL hit
    for bar in active_bars[first_idx + 1 :]:
        if float(bar.get("low", 0.0) or 0.0) <= sl_px:
            pnl = round((sl_px - entry_px) * lot_size, 2)
            return VirtualLifecycle(
                state="SL_HIT",
                trigger_ts=first_ev.bar_ts,
                trigger_price=entry_px,
                current_ltp=current_ltp,
                stop_loss=sl_px,
                target_1r=t1r,
                target_2r=t2r,
                r_multiple=-1.0,
                virtual_pnl_inr=pnl,
                summary=f"Virtual SL hit @ {sl_px:.2f} (-1.00R / ₹{pnl:,.0f}).",
            )

    ltp = current_ltp if current_ltp is not None else entry_px
    r_mult = round((ltp - entry_px) / risk, 2)
    pnl = round((ltp - entry_px) * lot_size, 2)
    if ltp >= t1r:
        return VirtualLifecycle(
            state="RUNNING_PROFIT",
            trigger_ts=first_ev.bar_ts,
            trigger_price=entry_px,
            current_ltp=ltp,
            stop_loss=sl_px,
            target_1r=t1r,
            target_2r=t2r,
            r_multiple=r_mult,
            virtual_pnl_inr=pnl,
            summary=f"Virtual +{r_mult:.2f}R (₹{pnl:+,.0f}) — above +1R ({t1r:.2f}).",
        )
    return VirtualLifecycle(
        state="RUNNING_VIRTUAL",
        trigger_ts=first_ev.bar_ts,
        trigger_price=entry_px,
        current_ltp=ltp,
        stop_loss=sl_px,
        target_1r=t1r,
        target_2r=t2r,
        r_multiple=r_mult,
        virtual_pnl_inr=pnl,
        summary=f"Virtual trade active ({r_mult:+.2f}R / ₹{pnl:+,.0f}) from {entry_px:.2f}.",
    )


def inspect_contract_setup(
    query: str,
    resolved: dict[str, Any],
    spot_bars: list[dict[str, Any]],
    ce_bars: list[dict[str, Any]],
    pe_bars: list[dict[str, Any]],
    now_ist: datetime.datetime | None = None,
) -> SetupInspectResponse:
    """Builds full SetupInspectResponse (Scorecard, Lifecycle, Dual Plan, Gate)."""
    underlying = str(resolved["underlying"])
    u_exch = str(resolved["underlying_exchange"])
    opt_exch = str(resolved["option_exchange"])
    ce_sym = str(resolved["ce_symbol"])
    pe_sym = str(resolved["pe_symbol"])
    selected_sym = str(resolved["selected_symbol"])
    side = str(resolved["side"])
    lot_size = int(resolved["lot_size"])

    eval_res = evaluate_setup_gate(
        ce_symbol=ce_sym,
        pe_symbol=pe_sym,
        lot_size=lot_size,
        spot_bars=spot_bars,
        ce_bars=ce_bars,
        pe_bars=pe_bars,
        underlying_exchange=u_exch,
        option_exchange=opt_exch,
        now_ist=now_ist,
    )

    opt_ind = eval_res.ce_indicators if side == "CE" else eval_res.pe_indicators
    spot_ind = eval_res.spot_indicators

    scorecard = StrategyScorecard(
        symbol=selected_sym,
        side=side,  # type: ignore[arg-type]
        ltp=opt_ind.close if opt_ind else None,
        vwap=opt_ind.vwap if opt_ind else None,
        ema9=opt_ind.ema9 if opt_ind else None,
        ema21=opt_ind.ema21 if opt_ind else None,
        vol_ratio=opt_ind.vol_ratio if opt_ind else None,
        ext_pct=opt_ind.ext_pct if opt_ind else None,
        spot_ltp=spot_ind.close if spot_ind else None,
        spot_vwap=spot_ind.vwap if spot_ind else None,
        spot_ema9=spot_ind.ema9 if spot_ind else None,
        spot_ema21=spot_ind.ema21 if spot_ind else None,
    )

    lifecycle = compute_virtual_lifecycle(
        side=side,
        lot_size=lot_size,
        eval_res=eval_res,
        ce_symbol=ce_sym,
        pe_symbol=pe_sym,
        spot_bars=spot_bars,
        ce_bars=ce_bars,
        pe_bars=pe_bars,
        underlying_exchange=u_exch,
        option_exchange=opt_exch,
    )

    dual_plan = (
        build_dual_entry_plans(
            lot_size=lot_size,
            close=opt_ind.close,
            high=opt_ind.high,
            prev_low=opt_ind.prev_low,
            vwap=opt_ind.vwap,
            ema9=opt_ind.ema9,
            ext_pct=opt_ind.ext_pct,
        )
        if opt_ind
        else DualEntryPlan()
    )

    return SetupInspectResponse(
        query=query,
        underlying=underlying,
        underlying_exchange=u_exch,
        option_exchange=opt_exch,
        expiry=str(resolved["expiry"]),
        dte=int(resolved["dte"]),
        lot_size=lot_size,
        strike=float(resolved["strike"]),
        side=side,  # type: ignore[arg-type]
        ce_symbol=ce_sym,
        pe_symbol=pe_sym,
        selected_symbol=selected_sym,
        scorecard=scorecard,
        lifecycle=lifecycle,
        dual_plan=dual_plan,
        evaluation=eval_res,
    )
