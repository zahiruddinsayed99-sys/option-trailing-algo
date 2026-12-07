"""Isolated storage, duplicate-snapshot guard, and independent logging for P1 Shadow Observer."""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, Optional, Tuple

from shadow_observer.config import ShadowObserverConfig
from shadow_observer.models import ClassificationResult, EODSnapshot, MorningSnapshot


def create_shadow_logger(log_dir: str, name: str = "shadow_observer.p1") -> logging.Logger:
    """Creates an isolated logger writing only inside shadow_data/p1/logs."""
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "shadow_observer_p1.log")
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    existing_paths = {
        os.path.abspath(getattr(h, "baseFilename", ""))
        for h in logger.handlers
        if hasattr(h, "baseFilename")
    }
    if os.path.abspath(log_path) not in existing_paths:
        for h in list(logger.handlers):
            logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
        logger.addHandler(fh)
    return logger


class ShadowStorage:
    """Atomic, path-guarded, idempotent persistence for P1 snapshots, state, and reports."""

    def __init__(self, cfg: ShadowObserverConfig) -> None:
        self.cfg = cfg
        self.root = os.path.abspath(cfg.data_root)
        self._assert_safe_root(self.root)
        self.snapshots_dir = os.path.join(self.root, "snapshots")
        self.reports_dir = os.path.join(self.root, "reports")
        self.logs_dir = os.path.join(self.root, "logs")
        self.state_dir = os.path.join(self.root, "state")
        self.state_path = os.path.join(self.state_dir, "observer_state.json")
        self.history_jsonl_path = os.path.join(self.reports_dir, "p1_classifications.jsonl")
        for d in (self.snapshots_dir, self.reports_dir, self.logs_dir, self.state_dir):
            os.makedirs(d, exist_ok=True)

    def _assert_safe_root(self, candidate: str) -> None:
        norm = os.path.normcase(os.path.abspath(candidate))
        for prefix in self.cfg.forbidden_write_prefixes:
            p_norm = os.path.normcase(os.path.abspath(prefix))
            if norm == p_norm or norm.startswith(p_norm + os.sep):
                raise ValueError(
                    f"Unsafe data_root {candidate!r}: overlaps protected SwingPilot path {prefix!r}"
                )

    def _atomic_write_text(self, target_path: str, content: str) -> None:
        abs_target = os.path.abspath(target_path)
        self._assert_safe_root(abs_target)
        parent = os.path.dirname(abs_target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{abs_target}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, abs_target)

    def _atomic_write_json(self, target_path: str, data: Any) -> None:
        self._atomic_write_text(target_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def load_state(self) -> Dict[str, Any]:
        if not os.path.isfile(self.state_path):
            return {
                "eod_snapshots": {},
                "morning_snapshots": {},
                "session_classifications": {},
                "eligible_sessions": [],
                "partial_failures": [],
            }
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("eod_snapshots", {})
                data.setdefault("morning_snapshots", {})
                data.setdefault("session_classifications", {})
                data.setdefault("eligible_sessions", [])
                data.setdefault("partial_failures", [])
                return data
        except Exception:
            pass
        return {
            "eod_snapshots": {},
            "morning_snapshots": {},
            "session_classifications": {},
            "eligible_sessions": [],
            "partial_failures": [],
        }

    def save_state(self, state: Dict[str, Any]) -> None:
        self._atomic_write_json(self.state_path, state)

    def save_eod_snapshot(
        self,
        snapshot: EODSnapshot,
        allow_overwrite: bool = False,
    ) -> Tuple[str, str]:
        """Persists EOD snapshot idempotently. Returns (status, file_path)."""
        key = f"{snapshot.instrument}:{snapshot.trading_date}"
        out_path = os.path.join(
            self.snapshots_dir, f"eod_{snapshot.instrument}_{snapshot.trading_date}.json"
        )
        state = self.load_state()
        existing = state["eod_snapshots"].get(key)
        c_hash = snapshot.content_hash()
        if existing and not allow_overwrite:
            if existing.get("content_hash") == c_hash:
                return "DUPLICATE_IDENTICAL", out_path
            return "DUPLICATE_CONFLICT_SKIPPED", out_path

        self._atomic_write_json(out_path, snapshot.to_dict())
        state["eod_snapshots"][key] = {
            "file": out_path,
            "content_hash": c_hash,
            "trading_date": snapshot.trading_date,
            "instrument": snapshot.instrument,
        }
        self.save_state(state)
        return "SAVED", out_path

    def load_eod_snapshot(self, instrument: str, trading_date: str) -> Optional[Dict[str, Any]]:
        path = os.path.join(self.snapshots_dir, f"eod_{instrument.upper()}_{trading_date}.json")
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def save_morning_snapshot(
        self,
        snapshot: MorningSnapshot,
        allow_overwrite: bool = False,
    ) -> Tuple[str, str]:
        """Persists Morning snapshot idempotently. Returns (status, file_path)."""
        key = f"{snapshot.instrument}:{snapshot.trading_date}"
        out_path = os.path.join(
            self.snapshots_dir, f"morning_{snapshot.instrument}_{snapshot.trading_date}.json"
        )
        state = self.load_state()
        existing = state["morning_snapshots"].get(key)
        c_hash = snapshot.content_hash()
        if existing and not allow_overwrite:
            if existing.get("content_hash") == c_hash:
                return "DUPLICATE_IDENTICAL", out_path
            return "DUPLICATE_CONFLICT_SKIPPED", out_path

        self._atomic_write_json(out_path, snapshot.to_dict())
        state["morning_snapshots"][key] = {
            "file": out_path,
            "content_hash": c_hash,
            "trading_date": snapshot.trading_date,
            "instrument": snapshot.instrument,
        }
        self.save_state(state)
        return "SAVED", out_path

    def record_classification(
        self,
        result: ClassificationResult,
        eligible_session: bool,
        allow_overwrite: bool = False,
    ) -> str:
        """Records classification result idempotently in state and JSONL history."""
        key = f"{result.instrument}:{result.trading_date}"
        state = self.load_state()
        if key in state["session_classifications"] and not allow_overwrite:
            return "DUPLICATE_SKIPPED"

        payload = result.to_dict()
        state["session_classifications"][key] = payload
        if eligible_session and result.regime != "INSUFFICIENT DATA":
            if result.trading_date not in state["eligible_sessions"]:
                state["eligible_sessions"].append(result.trading_date)
                state["eligible_sessions"].sort()
        self.save_state(state)

        self._assert_safe_root(self.history_jsonl_path)
        with open(self.history_jsonl_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return "RECORDED"

    def write_report_files(self, filename_stem: str, json_payload: Dict[str, Any], markdown_text: str) -> Tuple[str, str]:
        json_path = os.path.join(self.reports_dir, f"{filename_stem}.json")
        md_path = os.path.join(self.reports_dir, f"{filename_stem}.md")
        self._atomic_write_json(json_path, json_payload)
        self._atomic_write_text(md_path, markdown_text)
        return json_path, md_path
