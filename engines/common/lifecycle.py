"""Canonical 7-state engine lifecycle and unified Asia/Kolkata JSONL telemetry writer."""

from __future__ import annotations

import datetime
from enum import Enum
import json
import os
import threading
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class EnginePhase(str, Enum):
    PRE_MARKET_INIT = "PRE_MARKET_INIT"
    STRUCTURE_OBSERVE = "STRUCTURE_OBSERVE"
    HUNTING_SETUP = "HUNTING_SETUP"
    SETUP_ARMED = "SETUP_ARMED"
    PRE_TRADE_GATE = "PRE_TRADE_GATE"
    IN_POSITION = "IN_POSITION"
    SESSION_HANDOVER = "SESSION_HANDOVER"


class EngineSubstate(str, Enum):
    AWAITING_RECLAIM = "AWAITING_RECLAIM"
    PENDING_LIMIT = "PENDING_LIMIT"
    INITIAL_SL = "INITIAL_SL"
    BREAKEVEN = "BREAKEVEN"
    PROFIT_TRAIL = "PROFIT_TRAIL"
    DAILY_HALT = "DAILY_HALT"


def now_ist() -> datetime.datetime:
    """Returns timezone-aware current datetime in Asia/Kolkata."""
    return datetime.datetime.now(IST)


def _normalize_phase(state: Any) -> str:
    if isinstance(state, EnginePhase):
        return state.value
    s = str(state or EnginePhase.PRE_MARKET_INIT.value).strip().upper()
    if s in EnginePhase.__members__:
        return EnginePhase[s].value
    raise ValueError(f"Invalid EnginePhase: {state!r}")


def _normalize_substate(substate: Any) -> Optional[str]:
    if substate is None or substate == "":
        return None
    if isinstance(substate, EngineSubstate):
        return substate.value
    s = str(substate).strip().upper()
    if s in EngineSubstate.__members__:
        return EngineSubstate[s].value
    raise ValueError(f"Invalid EngineSubstate: {substate!r}")


class TelemetryWriter:
    """Thread-safe Asia/Kolkata JSONL telemetry writer with canonical schema."""

    def __init__(
        self,
        log_path: str,
        engine: str,
        mode: str = "PAPER",
    ):
        self.log_path = log_path
        self.engine = str(engine)
        self.mode = str(mode or "PAPER").upper()
        self._lock = threading.Lock()

    def emit(
        self,
        *,
        state: EnginePhase | str,
        event: str,
        substate: EngineSubstate | str | None = None,
        symbol: Optional[str] = None,
        direction: Optional[str] = None,
        daily_pnl: float = 0.0,
        reject_reason: Optional[str] = None,
        mfe_r: float = 0.0,
        mae_r: float = 0.0,
        pnl_net: float = 0.0,
        ts: Optional[datetime.datetime] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ref_dt = ts if ts is not None else now_ist()
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=IST)
        else:
            ref_dt = ref_dt.astimezone(IST)

        record: Dict[str, Any] = {
            "ts": ref_dt.isoformat(),
            "mode": self.mode,
            "engine": self.engine,
            "state": _normalize_phase(state),
            "substate": _normalize_substate(substate),
            "event": str(event),
            "symbol": symbol,
            "direction": direction,
            "daily_pnl": round(float(daily_pnl), 2),
            "reject_reason": reject_reason,
            "mfe_r": round(float(mfe_r), 3),
            "mae_r": round(float(mae_r), 3),
            "pnl_net": round(float(pnl_net), 2),
        }
        if extra:
            for k, v in extra.items():
                if k not in record:
                    record[k] = v

        parent = os.path.dirname(self.log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with self._lock:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=str) + "\n")
                f.flush()
        return record


def recover_daily_stats_from_telemetry(
    log_path: str,
    today_date: datetime.date,
    engine: Optional[str] = None,
    allowed_modes: Optional[Tuple[str, ...]] = None,
) -> Tuple[float, int]:
    """Recovers today's realized net P&L and completed trade count from unified JSONL telemetry."""
    if not log_path or not os.path.isfile(log_path):
        return 0.0, 0
    today_prefix = today_date.strftime("%Y-%m-%d")
    daily_pnl = 0.0
    trades = 0
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not str(rec.get("ts", "")).startswith(today_prefix):
                    continue
                if engine and rec.get("engine") != engine:
                    continue
                mode_val = str(rec.get("mode", "")).upper()
                if allowed_modes is not None:
                    if mode_val not in allowed_modes:
                        continue
                elif mode_val in ("SIMULATION", "FORWARD_TEST"):
                    continue
                if rec.get("event") in ("POSITION_CLOSED", "EXIT_CONFIRMED"):
                    trades += 1
                    daily_pnl += float(rec.get("pnl_net", 0.0) or 0.0)
    except Exception:
        pass
    return round(daily_pnl, 2), trades
