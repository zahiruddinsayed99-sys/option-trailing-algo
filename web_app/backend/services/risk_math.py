"""Pre-entry structural SL, R-ladder ticket, dual entry plans, and late-entry SL/reward-room math."""

from __future__ import annotations

from web_app.backend.config import (
    BUDGET_TIERS_INR,
    EST_ROUNDTRIP_CHARGES_RS,
    MAX_EXTENSION_PCT,
    MAX_SL_PCT,
    MIN_LATE_ENTRY_RR,
    MIN_SL_PCT,
)
from web_app.backend.schemas import (
    DualEntryPlan,
    DualHorizonTargets,
    EntryPlanOption,
    HorizonTarget,
    LateEntryResponse,
    OrderTicket,
)


def _round_tick(price: float, tick: float = 0.05) -> float:
    return round(round(price / tick) * tick, 2)


def build_order_ticket(
    symbol: str,
    side: str,
    lot_size: int,
    entry_ref: float,
    vwap: float,
    prev_low: float,
) -> OrderTicket:
    """Computes structural SL (capped at 25% max, floored at 5% min) and +1R/+2R ladder."""
    structural_candidate = min(vwap, prev_low) if vwap > 0 and prev_low > 0 else entry_ref * (1.0 - MAX_SL_PCT)
    max_sl_floor = entry_ref * (1.0 - MAX_SL_PCT)
    min_sl_cap = entry_ref * (1.0 - MIN_SL_PCT)

    sl_raw = max(structural_candidate, max_sl_floor)
    sl_raw = min(sl_raw, min_sl_cap)
    stop_loss = _round_tick(sl_raw)

    risk_per_unit = round(max(entry_ref - stop_loss, entry_ref * MIN_SL_PCT), 2)
    max_risk_inr = round(risk_per_unit * lot_size, 2)
    target_1r = _round_tick(entry_ref + risk_per_unit)
    target_2r = _round_tick(entry_ref + 2.0 * risk_per_unit)

    return OrderTicket(
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        qty=lot_size,
        entry_ref=round(entry_ref, 2),
        stop_loss=stop_loss,
        risk_per_unit=risk_per_unit,
        max_risk_inr=max_risk_inr,
        target_1r=target_1r,
        target_2r=target_2r,
        sl_rule="Max(Min(VWAP, PrevLow), Entry*-25%), min 5% risk",
    )


def build_dual_entry_plans(
    lot_size: int,
    close: float,
    high: float,
    prev_low: float,
    vwap: float,
    ema9: float,
    ext_pct: float,
) -> DualEntryPlan:
    """Builds Pullback-Rejection Plan and (when extended) Breakout Continuation Plan."""
    # Pullback-Rejection Plan: enter near 9 EMA (or VWAP if closer) with structural SL
    pb_entry = _round_tick(ema9 if ema9 > 0 else close)
    pb_sl_raw = min(vwap, prev_low) if vwap > 0 and prev_low > 0 else pb_entry * (1.0 - MAX_SL_PCT)
    pb_sl = _round_tick(min(max(pb_sl_raw, pb_entry * (1.0 - MAX_SL_PCT)), pb_entry * (1.0 - MIN_SL_PCT)))
    pb_risk = round(max(pb_entry - pb_sl, pb_entry * MIN_SL_PCT), 2)

    pullback_plan = EntryPlanOption(
        plan_type="PULLBACK_REJECTION",
        label="Pullback-Rejection Plan (9 EMA / VWAP)",
        entry_ref=pb_entry,
        stop_loss=pb_sl,
        risk_per_unit=pb_risk,
        max_risk_inr=round(pb_risk * lot_size, 2),
        target_1r=_round_tick(pb_entry + pb_risk),
        target_2r=_round_tick(pb_entry + 2.0 * pb_risk),
        note="Preferred low-risk entry on pullback reclaim of 9 EMA / VWAP.",
    )

    continuation_plan: EntryPlanOption | None = None
    if ext_pct > MAX_EXTENSION_PCT:
        brk_entry = _round_tick(max(close, high) + 0.05)
        brk_sl_raw = max(ema9, prev_low) if ema9 > 0 else prev_low
        brk_sl = _round_tick(min(max(brk_sl_raw, brk_entry * (1.0 - MAX_SL_PCT)), brk_entry * (1.0 - MIN_SL_PCT)))
        brk_risk = round(max(brk_entry - brk_sl, brk_entry * MIN_SL_PCT), 2)
        continuation_plan = EntryPlanOption(
            plan_type="BREAKOUT_CONTINUATION",
            label="Breakout Continuation Plan (Extended)",
            entry_ref=brk_entry,
            stop_loss=brk_sl,
            risk_per_unit=brk_risk,
            max_risk_inr=round(brk_risk * lot_size, 2),
            target_1r=_round_tick(brk_entry + brk_risk),
            target_2r=_round_tick(brk_entry + 2.0 * brk_risk),
            note=f"Extended ({ext_pct:+.2f}% > {MAX_EXTENSION_PCT:.1f}%): enter only above {brk_entry:.2f} with tight 9EMA/HL SL.",
        )

    return DualEntryPlan(pullback_plan=pullback_plan, continuation_plan=continuation_plan)


def evaluate_late_entry(
    trigger_price: float,
    current_ltp: float,
    structural_sl: float,
    lot_size: int,
    target_2r: float,
    ema9: float | None = None,
    latest_higher_low: float | None = None,
) -> LateEntryResponse:
    """Recalculates fresh structural SL max(9 EMA, Latest 3m Higher-Low), <=10K affordability, and R:R to +2R."""
    lot_cost = round(current_ltp * lot_size, 2) if current_ltp > 0 else 0.0
    affordable_10k = lot_cost <= BUDGET_TIERS_INR[-1]

    candidates = [structural_sl]
    if ema9 is not None and ema9 > 0:
        candidates.append(ema9)
    if latest_higher_low is not None and latest_higher_low > 0:
        candidates.append(latest_higher_low)
    fresh_sl = _round_tick(max(candidates))

    if current_ltp <= fresh_sl or current_ltp <= 0 or fresh_sl <= 0:
        return LateEntryResponse(
            late_entry_sl=fresh_sl,
            risk_per_unit=0.0,
            max_risk_inr=0.0,
            lot_cost=lot_cost,
            affordable_10k=affordable_10k,
            sl_distance_pct=0.0,
            reward_to_2r=0.0,
            reward_risk_ratio=0.0,
            verdict="INVALID_SL",
            reason="Current LTP is at or below fresh structural SL.",
        )

    max_sl_floor = _round_tick(current_ltp * (1.0 - MAX_SL_PCT))
    late_sl = _round_tick(max(fresh_sl, max_sl_floor))

    risk_per_unit = round(current_ltp - late_sl, 2)
    max_risk_inr = round(risk_per_unit * lot_size, 2)
    sl_distance_pct = round((risk_per_unit / current_ltp) * 100.0, 2)
    reward_to_2r = round(target_2r - current_ltp, 2)
    rr_ratio = round(reward_to_2r / risk_per_unit, 2) if risk_per_unit > 0 else 0.0

    if not affordable_10k:
        return LateEntryResponse(
            late_entry_sl=late_sl,
            risk_per_unit=risk_per_unit,
            max_risk_inr=max_risk_inr,
            lot_cost=lot_cost,
            affordable_10k=False,
            sl_distance_pct=sl_distance_pct,
            reward_to_2r=reward_to_2r,
            reward_risk_ratio=rr_ratio,
            verdict="OVER_BUDGET_10K",
            reason=f"Live 1-lot cost ₹{lot_cost:,.0f} exceeds ₹10,000 cap.",
        )

    if reward_to_2r <= 0 or rr_ratio < MIN_LATE_ENTRY_RR:
        return LateEntryResponse(
            late_entry_sl=late_sl,
            risk_per_unit=risk_per_unit,
            max_risk_inr=max_risk_inr,
            lot_cost=lot_cost,
            affordable_10k=True,
            sl_distance_pct=sl_distance_pct,
            reward_to_2r=reward_to_2r,
            reward_risk_ratio=rr_ratio,
            verdict="SKIP_POOR_RR",
            reason=(
                f"Insufficient reward room to +2R ({target_2r:.2f}): "
                f"R:R={rr_ratio:.2f} < {MIN_LATE_ENTRY_RR:.2f} (Trigger was {trigger_price:.2f})."
            ),
        )

    return LateEntryResponse(
        late_entry_sl=late_sl,
        risk_per_unit=risk_per_unit,
        max_risk_inr=max_risk_inr,
        lot_cost=lot_cost,
        affordable_10k=True,
        sl_distance_pct=sl_distance_pct,
        reward_to_2r=reward_to_2r,
        reward_risk_ratio=rr_ratio,
        verdict="ACCEPTABLE",
        reason=f"Reward room intact (R:R={rr_ratio:.2f} to +2R @ {target_2r:.2f}, SL={late_sl:.2f}).",
    )


def compute_post_friction_max_loss_rs(
    entry: float,
    sl: float,
    qty: int,
    roundtrip_charges_rs: float = EST_ROUNDTRIP_CHARGES_RS,
) -> float:
    """Computes post-friction max loss in INR: (entry - sl) * qty + EST_ROUNDTRIP_CHARGES_RS."""
    raw_loss = max(0.0, (entry - sl) * qty)
    return round(raw_loss + roundtrip_charges_rs, 2)


def build_dual_horizon_targets(
    entry: float,
    sl: float,
    delta: float | None = None,
    theta_per_day: float | None = None,
    dte: int | float | None = None,
    ivp: float | None = None,
    atr14: float | None = None,
    nearest_sr: float | None = None,
) -> DualHorizonTargets:
    """Computes Intraday (+1R BE lock, +2R, +3R) and Short-Term (1-3d) option targets."""
    if entry <= 0:
        return DualHorizonTargets()

    risk = max(entry - sl, entry * MIN_SL_PCT)
    t1r = _round_tick(entry + risk)
    t2r = _round_tick(entry + 2.0 * risk)
    t3r = _round_tick(entry + 3.0 * risk)

    sr_note = ""
    if nearest_sr is not None and nearest_sr > entry:
        if nearest_sr < t3r:
            t3r = _round_tick(nearest_sr)
            sr_note = f" | S/R cap @ {nearest_sr:.2f}"
        if nearest_sr < t2r:
            t2r = _round_tick(nearest_sr)
            sr_note = f" | S/R cap @ {nearest_sr:.2f} (closer than +2R)"

    intraday_rr = round((t2r - entry) / risk, 2) if risk > 0 else None
    intraday_move_pct = round(((t2r - entry) / entry) * 100.0, 2)
    intraday = HorizonTarget(
        horizon="INTRADAY",
        target_1r=t1r,
        target_2r=t2r,
        target_3r=t3r,
        stop_loss=_round_tick(sl),
        expected_move_pct=intraday_move_pct,
        net_rr=intraday_rr,
        enabled=True,
        note=f"+1R ({t1r:.2f}) BE lock | +2R ({t2r:.2f}) | +3R ({t3r:.2f}){sr_note}",
    )

    dte_ok = dte is not None and float(dte) >= 5.0
    ivp_ok = ivp is None or float(ivp) < 45.0
    if not (dte_ok and ivp_ok):
        reasons: list[str] = []
        if not dte_ok:
            reasons.append(f"DTE={dte} < 5")
        if not ivp_ok:
            reasons.append(f"IVP={ivp:.1f}% >= 45%" if ivp is not None else "IVP >= 45%")
        short_term = HorizonTarget(
            horizon="SHORT_TERM",
            stop_loss=_round_tick(sl),
            enabled=False,
            note=f"Short-term (1-3d) disabled: {', '.join(reasons)}",
        )
        return DualHorizonTargets(intraday=intraday, short_term=short_term)

    abs_delta = abs(delta) if delta is not None and abs(delta) > 0 else 0.5
    theta_drag = abs(theta_per_day) if theta_per_day is not None else 0.0
    atr_val = atr14 if atr14 is not None and atr14 > 0 else 0.0

    proj_1d = max(0.0, atr_val * abs_delta - theta_drag)
    proj_3d = max(0.0, (2.0 * atr_val) * abs_delta - (2.0 * theta_drag))
    st_t1 = _round_tick(entry + (proj_1d if proj_1d > 0 else 1.5 * risk))
    st_t2 = _round_tick(entry + (proj_3d if proj_3d > 0 else 3.0 * risk))
    st_rr = round((st_t2 - entry) / risk, 2) if risk > 0 else None
    st_move_pct = round(((st_t2 - entry) / entry) * 100.0, 2)

    short_term = HorizonTarget(
        horizon="SHORT_TERM",
        target_1r=st_t1,
        target_2r=st_t2,
        stop_loss=_round_tick(sl),
        expected_move_pct=st_move_pct,
        net_rr=st_rr,
        enabled=True,
        note=(
            f"1-3d swing enabled (DTE={dte}, IVP={ivp if ivp is not None else 'N/A'}): "
            f"ATR*{abs_delta:.2f} - 1d theta ({theta_drag:.2f})"
        ),
    )

    return DualHorizonTargets(intraday=intraday, short_term=short_term)
