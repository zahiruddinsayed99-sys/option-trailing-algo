from datetime import date, datetime, timedelta
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from engines.liquidity_vwap.engine import LiquidityVWAPEngine, SharedBrokerBridge
from engines.liquidity_vwap.models import Candle, EngineConfig, EngineState


def run_synthetic_forward_test() -> None:
    """
    End-to-end forward-testing harness simulating a full IST session (09:15 - 15:15):
    - Morning PDL Sweep + VWAP reclaim -> CE Entry -> +1.5R Breakeven -> +3.0R Target Hit
    - Midday Fresh Swing High formation -> Afternoon Sweep + VWAP rejection -> PE Entry -> +1.5R BE -> +3.0R Target
    """
    forward_test_log = os.path.join(REPO_ROOT, "logs", "forward_test_telemetry.jsonl")
    os.makedirs(os.path.dirname(forward_test_log), exist_ok=True)
    with open(forward_test_log, "w", encoding="utf-8"):
        pass

    cfg = EngineConfig(
        paper_mode=True,
        telemetry_mode_tag="FORWARD_TEST",
        telemetry_log_path=forward_test_log,
    )
    broker = SharedBrokerBridge(cfg, offline_sim=True)

    today = date(2026, 11, 30)
    # Verify MIN_DTE=2 rotation: SENSEX has 1 DTE (blocked) -> rotates cleanly to NIFTY (3 DTE)
    expiry_map = {"SENSEX": date(2026, 12, 1), "NIFTY": date(2026, 12, 3)}
    idx, exp, dte = broker.select_active_index_and_expiry(expiry_map=expiry_map, today=today)
    expiry_str = exp.strftime("%d%b%y").upper()
    assert idx == "NIFTY" and dte == 3, f"Expected NIFTY rotation on 1-DTE SENSEX, got {idx} ({dte} DTE)"

    print(
        f"[INIT] Selected Index: {idx} | Expiry: {expiry_str} | DTE: {dte} (>= {cfg.min_dte})"
        f" | Lot Size: {cfg.lot_sizes[idx]} | Telemetry: {cfg.telemetry_log_path}"
    )

    engine = LiquidityVWAPEngine(cfg=cfg, broker=broker, index_name=idx, expiry_str=expiry_str)
    assert engine.state == EngineState.IDLE

    pdh, pdl = 25620.0, 25480.0
    engine.initialize_pre_market(pdh=pdh, pdl=pdl, ts=datetime(2026, 11, 30, 9, 5))
    assert engine.state == EngineState.PRE_MARKET_LEVELS_SET

    bars = []
    t = datetime(2026, 11, 30, 9, 15)

    # 09:15 - 09:29 Opening Cooldown (drifting near 25510)
    for i in range(15):
        bars.append((Candle(t + timedelta(minutes=i), 25515, 25525, 25495, 25505, 12000), 140.0))

    # 09:30 - 09:34 Morning PDL Sweep at 25480 -> wick to 25468 -> Green candle breaks prior Red high & reclaims VWAP
    bars.extend([
        (Candle(datetime(2026, 11, 30, 9, 30), 25505, 25508, 25485, 25488, 15000), 132.0),
        (Candle(datetime(2026, 11, 30, 9, 31), 25488, 25490, 25468, 25474, 22000), 124.0),  # PDL Swept (25468 < 25480)
        (Candle(datetime(2026, 11, 30, 9, 32), 25474, 25492, 25472, 25486, 19000), 130.0),  # Green hold
        (Candle(datetime(2026, 11, 30, 9, 33), 25486, 25488, 25478, 25480, 14000), 127.0),  # Prior Red candle (high=25488)
        (Candle(datetime(2026, 11, 30, 9, 34), 25480, 25515, 25479, 25512, 28000), 145.0),  # Green close > 25488 & > VWAP -> CE BUY
    ])

    # 09:35 - 09:37 Rally to +1.5R breakeven and +3.0R target
    bars.extend([
        (Candle(datetime(2026, 11, 30, 9, 35), 25512, 25535, 25510, 25532, 24000), 156.0),
        (Candle(datetime(2026, 11, 30, 9, 36), 25532, 25560, 25530, 25558, 26000), 182.0),  # >= +1.5R (BE Armed)
        (Candle(datetime(2026, 11, 30, 9, 37), 25558, 25595, 25555, 25592, 30000), 220.0),  # >= +3.0R (Target Hit)
    ])

    # 12:00 - 12:11 Midday Fresh Swing High formation at 25600
    mid_t = datetime(2026, 11, 30, 12, 0)
    mid_prices = [25575, 25582, 25588, 25594, 25598, 25600, 25595, 25589, 25584, 25580, 25576, 25572]
    for i, p in enumerate(mid_prices):
        bars.append((Candle(mid_t + timedelta(minutes=i), p - 2, p, p - 5, p - 1, 9000), 150.0))

    # 13:40 - 13:44 Afternoon Sweep of Fresh Swing High (25600) + VWAP breakdown -> PE Entry
    bars.extend([
        (Candle(datetime(2026, 11, 30, 13, 40), 25585, 25608, 25584, 25598, 21000), 135.0),  # FSH Swept (25608 > 25600)
        (Candle(datetime(2026, 11, 30, 13, 41), 25598, 25602, 25590, 25596, 16000), 138.0),  # Red candle
        (Candle(datetime(2026, 11, 30, 13, 42), 25596, 25599, 25592, 25598, 15000), 136.0),  # Green hold (low=25592)
        (Candle(datetime(2026, 11, 30, 13, 43), 25598, 25599, 25522, 25525, 29000), 178.0),  # Red close < 25592 & < VWAP -> PE BUY
        (Candle(datetime(2026, 11, 30, 13, 44), 25525, 25530, 25490, 25495, 25000), 248.0),  # +1.5R BE Armed
        (Candle(datetime(2026, 11, 30, 13, 45), 25495, 25500, 25455, 25460, 27000), 315.0),  # +3.0R Target Hit
    ])

    # 15:15 Hard Square-off transition
    bars.append((Candle(datetime(2026, 11, 30, 15, 15), 25470, 25475, 25465, 25472, 10000), 305.0))

    observed_states = set()
    for idx_bar, (candle, opt_ltp) in enumerate(bars):
        # Also verify live-candle deduplication on a duplicate timestamp at bar 2
        if idx_bar == 2:
            engine.on_1m_bar(candle, sim_option_ltp=opt_ltp)
        engine.on_1m_bar(candle, sim_option_ltp=opt_ltp)
        observed_states.add(engine.state)

    assert EngineState.OPENING_COOLDOWN in observed_states
    assert EngineState.AWAITING_1M_CONFIRMATION in observed_states
    assert EngineState.IN_POSITION in observed_states
    assert EngineState.BREAKEVEN_ARMED in observed_states
    assert engine.state == EngineState.DAILY_HALT
    assert len(engine.closed_positions) == 2, f"Expected 2 closed trades, got {len(engine.closed_positions)}"

    print("\n=== FORWARD TEST SUMMARY ===")
    total_pnl = 0.0
    for pos in engine.closed_positions:
        total_pnl += pos.realized_pnl
        print(
            f"{pos.trade_id} | {pos.option_symbol} | Qty: {pos.qty} | Liq: {pos.liq_type.value} | "
            f"Entry: {pos.option_entry} -> Exit: {pos.option_exit} ({pos.exit_reason}) | "
            f"BE Armed: {pos.breakeven_armed} | PnL: Rs {pos.realized_pnl:,.2f}"
        )
    print(f"Total Session Realized PnL: Rs {total_pnl:,.2f} | Full SLs: {engine.daily_full_sls}/{cfg.max_daily_full_sls}")


if __name__ == "__main__":
    run_synthetic_forward_test()
