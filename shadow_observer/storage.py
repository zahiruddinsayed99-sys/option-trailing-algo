"""Hardened isolated storage, symlink/traversal guards, locking, and crash recovery."""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, Iterator, Optional, Tuple

from shadow_observer.config import IST, ShadowObserverConfig
from shadow_observer.models import ClassificationResult, EODSnapshot, MorningSnapshot

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validate_safe_token(value: str, label: str) -> str:
    s = str(value or "").strip()
    if not s or not _SAFE_TOKEN_RE.fullmatch(s):
        raise ValueError(f"Unsafe {label} {value!r}: only [A-Za-z0-9_-] characters allowed")
    return s


def _assert_no_symlinks_on_path(path: str, stop_at: Optional[str] = None) -> None:
    """Rejects symlinks at path or any descendant component below stop_at."""
    cur = os.path.abspath(path)
    stop_norm = os.path.normcase(os.path.abspath(stop_at)) if stop_at else None
    while True:
        if os.path.islink(cur):
            raise ValueError(f"Symlink rejected in shadow storage path: {cur!r}")
        if stop_norm and os.path.normcase(cur) == stop_norm:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        if stop_norm is None:
            break
        cur = parent


def create_shadow_logger(log_dir: str, name: str = "shadow_observer.p1") -> logging.Logger:
    """Creates an isolated logger writing only inside shadow_data/p1/logs."""
    _assert_no_symlinks_on_path(log_dir)
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "shadow_observer_p1.log")
    if os.path.islink(log_path):
        raise ValueError(f"Symlink rejected for shadow log path: {log_path!r}")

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
    """Atomic, symlink-safe, locked, recoverable persistence for P1 Shadow Observer."""

    def __init__(self, cfg: ShadowObserverConfig) -> None:
        self.cfg = cfg
        self._io_lock = threading.RLock()
        self._assert_safe_root(cfg.data_root)
        self.root = os.path.realpath(os.path.abspath(cfg.data_root))
        self.snapshots_dir = os.path.join(self.root, "snapshots")
        self.reports_dir = os.path.join(self.root, "reports")
        self.logs_dir = os.path.join(self.root, "logs")
        self.state_dir = os.path.join(self.root, "state")
        self.state_path = os.path.join(self.state_dir, "observer_state.json")
        self.lock_path = os.path.join(self.state_dir, ".observer_state.lock")
        self.history_jsonl_path = os.path.join(self.reports_dir, "p1_classifications.jsonl")
        for d in (self.root, self.snapshots_dir, self.reports_dir, self.logs_dir, self.state_dir):
            if os.path.islink(d):
                raise ValueError(f"Symlink rejected for shadow storage directory: {d!r}")
            os.makedirs(d, exist_ok=True)
        self._cleanup_orphaned_temps()

    def _assert_safe_root(self, candidate: str) -> None:
        _assert_no_symlinks_on_path(candidate)
        for resolved in (
            os.path.normcase(os.path.abspath(candidate)),
            os.path.normcase(os.path.realpath(candidate)),
        ):
            for prefix in self.cfg.forbidden_write_prefixes:
                for p_resolved in (
                    os.path.normcase(os.path.abspath(prefix)),
                    os.path.normcase(os.path.realpath(prefix)),
                ):
                    if resolved == p_resolved or resolved.startswith(p_resolved + os.sep):
                        raise ValueError(
                            f"Unsafe data_root {candidate!r}: overlaps protected SwingPilot path {prefix!r}"
                        )

    def _assert_contained_target(self, target_path: str) -> str:
        """Verifies target_path has no symlinks and resolves strictly inside self.root."""
        abs_target = os.path.abspath(target_path)
        _assert_no_symlinks_on_path(abs_target, stop_at=self.root)
        self._assert_safe_root(abs_target)
        real_root = os.path.normcase(os.path.realpath(self.root))
        real_target = os.path.normcase(os.path.realpath(abs_target))
        if os.path.commonpath([real_root, real_target]) != real_root:
            raise ValueError(f"Path traversal rejected: {target_path!r} escapes root {self.root!r}")
        if real_target == real_root:
            raise ValueError(f"Invalid target path equal to root directory: {target_path!r}")
        return abs_target

    @contextlib.contextmanager
    def _locked_transaction(self) -> Iterator[None]:
        """Provides in-process + cross-process serialization for state & JSONL updates."""
        with self._io_lock:
            self._assert_contained_target(self.lock_path)
            if fcntl is not None:
                with open(self.lock_path, "a+", encoding="utf-8") as lf:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            else:
                acquired = False
                deadline = time.monotonic() + 10.0
                while not acquired:
                    try:
                        fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                        os.close(fd)
                        acquired = True
                    except FileExistsError:
                        if time.monotonic() >= deadline:
                            try:
                                os.remove(self.lock_path)
                            except OSError:
                                pass
                        time.sleep(0.01)
                try:
                    yield
                finally:
                    try:
                        os.remove(self.lock_path)
                    except OSError:
                        pass

    def _cleanup_orphaned_temps(self) -> None:
        for dir_path in (self.snapshots_dir, self.reports_dir, self.state_dir):
            if not os.path.isdir(dir_path) or os.path.islink(dir_path):
                continue
            for name in os.listdir(dir_path):
                if name.endswith(".tmp"):
                    full = os.path.join(dir_path, name)
                    if os.path.isfile(full) and not os.path.islink(full):
                        try:
                            os.remove(full)
                        except OSError:
                            pass

    def _atomic_write_text(self, target_path: str, content: str) -> None:
        abs_target = self._assert_contained_target(target_path)
        parent = os.path.dirname(abs_target)
        if parent:
            _assert_no_symlinks_on_path(parent, stop_at=self.root)
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{abs_target}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, abs_target)
        except Exception:
            if os.path.exists(tmp_path) and not os.path.islink(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def _atomic_write_json(self, target_path: str, data: Any) -> None:
        self._atomic_write_text(target_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    @staticmethod
    def _empty_state() -> Dict[str, Any]:
        return {
            "eod_snapshots": {},
            "morning_snapshots": {},
            "session_classifications": {},
            "eligible_sessions": [],
            "partial_failures": [],
        }

    def _rebuild_state_from_disk(self) -> Dict[str, Any]:
        """Rebuilds index state from persisted snapshot files and valid JSONL records."""
        rebuilt = self._empty_state()
        if os.path.isdir(self.snapshots_dir) and not os.path.islink(self.snapshots_dir):
            for fname in sorted(os.listdir(self.snapshots_dir)):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(self.snapshots_dir, fname)
                if not os.path.isfile(fpath) or os.path.islink(fpath):
                    continue
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict):
                        continue
                    inst = str(data.get("instrument", "")).upper()
                    t_date = str(data.get("trading_date", ""))
                    if not inst or not t_date:
                        continue
                    payload_for_hash = dict(data)
                    payload_for_hash.pop("collected_at_ist", None)
                    import hashlib

                    c_hash = hashlib.sha256(
                        json.dumps(payload_for_hash, sort_keys=True, default=str).encode("utf-8")
                    ).hexdigest()
                    key = f"{inst}:{t_date}"
                    entry = {
                        "file": fpath,
                        "content_hash": c_hash,
                        "trading_date": t_date,
                        "instrument": inst,
                    }
                    if fname.startswith("eod_"):
                        rebuilt["eod_snapshots"][key] = entry
                    elif fname.startswith("morning_"):
                        rebuilt["morning_snapshots"][key] = entry
                except Exception:
                    continue

        if os.path.isfile(self.history_jsonl_path) and not os.path.islink(self.history_jsonl_path):
            try:
                with open(self.history_jsonl_path, "r", encoding="utf-8") as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        inst = str(rec.get("instrument", "")).upper()
                        t_date = str(rec.get("trading_date", ""))
                        if not inst or not t_date:
                            continue
                        key = f"{inst}:{t_date}"
                        rebuilt["session_classifications"][key] = rec
                        if rec.get("regime") and rec.get("regime") != "INSUFFICIENT DATA":
                            if t_date not in rebuilt["eligible_sessions"]:
                                rebuilt["eligible_sessions"].append(t_date)
                rebuilt["eligible_sessions"].sort()
            except Exception:
                pass
        return rebuilt

    def _load_or_recover_state_unlocked(self) -> Dict[str, Any]:
        if not os.path.isfile(self.state_path):
            state = self._rebuild_state_from_disk()
            if any(state.values()):
                self._atomic_write_json(self.state_path, state)
            return state
        self._assert_contained_target(self.state_path)
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, default_val in self._empty_state().items():
                    data.setdefault(k, default_val)
                return data
        except Exception:
            ts_tag = datetime.datetime.now(IST).strftime("%Y%m%dT%H%M%S")
            corrupt_backup = os.path.join(self.state_dir, f"observer_state.corrupt.{ts_tag}.json")
            try:
                os.replace(self.state_path, corrupt_backup)
            except OSError:
                pass
        rebuilt = self._rebuild_state_from_disk()
        self._atomic_write_json(self.state_path, rebuilt)
        return rebuilt

    def load_state(self) -> Dict[str, Any]:
        with self._locked_transaction():
            return self._load_or_recover_state_unlocked()

    def save_state(self, state: Dict[str, Any]) -> None:
        with self._locked_transaction():
            self._atomic_write_json(self.state_path, state)

    def reconcile_from_disk(self) -> Dict[str, Any]:
        """Reconciles state index with persisted snapshots/JSONL after interrupted runs."""
        with self._locked_transaction():
            self._cleanup_orphaned_temps()
            cur = self._load_or_recover_state_unlocked()
            disk = self._rebuild_state_from_disk()
            for section in ("eod_snapshots", "morning_snapshots", "session_classifications"):
                for k, v in disk[section].items():
                    cur[section].setdefault(k, v)
            for dt in disk["eligible_sessions"]:
                if dt not in cur["eligible_sessions"]:
                    cur["eligible_sessions"].append(dt)
            cur["eligible_sessions"].sort()
            self._atomic_write_json(self.state_path, cur)
            return cur

    def record_partial_failure(
        self,
        stage: str,
        instrument: str,
        trading_date: str,
        error: str,
    ) -> None:
        with self._locked_transaction():
            state = self._load_or_recover_state_unlocked()
            state["partial_failures"].append(
                {
                    "stage": stage,
                    "instrument": instrument,
                    "trading_date": trading_date,
                    "error": error,
                    "recorded_at_ist": datetime.datetime.now(IST).isoformat(),
                }
            )
            self._atomic_write_json(self.state_path, state)

    def save_eod_snapshot(
        self,
        snapshot: EODSnapshot,
        allow_overwrite: bool = False,
    ) -> Tuple[str, str]:
        """Persists EOD snapshot atomically and idempotently under lock."""
        inst = _validate_safe_token(snapshot.instrument, "instrument").upper()
        t_date = _validate_safe_token(snapshot.trading_date, "trading_date")
        key = f"{inst}:{t_date}"
        out_path = os.path.join(self.snapshots_dir, f"eod_{inst}_{t_date}.json")
        self._assert_contained_target(out_path)

        with self._locked_transaction():
            state = self._load_or_recover_state_unlocked()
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
                "trading_date": t_date,
                "instrument": inst,
            }
            self._atomic_write_json(self.state_path, state)
            return "SAVED", out_path

    def load_eod_snapshot(self, instrument: str, trading_date: str) -> Optional[Dict[str, Any]]:
        inst = _validate_safe_token(instrument, "instrument").upper()
        t_date = _validate_safe_token(trading_date, "trading_date")
        path = os.path.join(self.snapshots_dir, f"eod_{inst}_{t_date}.json")
        self._assert_contained_target(path)
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def save_morning_snapshot(
        self,
        snapshot: MorningSnapshot,
        allow_overwrite: bool = False,
    ) -> Tuple[str, str]:
        """Persists Morning snapshot atomically and idempotently under lock."""
        inst = _validate_safe_token(snapshot.instrument, "instrument").upper()
        t_date = _validate_safe_token(snapshot.trading_date, "trading_date")
        key = f"{inst}:{t_date}"
        out_path = os.path.join(self.snapshots_dir, f"morning_{inst}_{t_date}.json")
        self._assert_contained_target(out_path)

        with self._locked_transaction():
            state = self._load_or_recover_state_unlocked()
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
                "trading_date": t_date,
                "instrument": inst,
            }
            self._atomic_write_json(self.state_path, state)
            return "SAVED", out_path

    def record_classification(
        self,
        result: ClassificationResult,
        eligible_session: bool,
        allow_overwrite: bool = False,
    ) -> str:
        """Records classification result idempotently in state and JSONL history under lock."""
        inst = _validate_safe_token(result.instrument, "instrument").upper()
        t_date = _validate_safe_token(result.trading_date, "trading_date")
        key = f"{inst}:{t_date}"

        with self._locked_transaction():
            state = self._load_or_recover_state_unlocked()
            if key in state["session_classifications"] and not allow_overwrite:
                return "DUPLICATE_SKIPPED"

            payload = result.to_dict()
            state["session_classifications"][key] = payload
            if eligible_session and result.regime != "INSUFFICIENT DATA":
                if t_date not in state["eligible_sessions"]:
                    state["eligible_sessions"].append(t_date)
                    state["eligible_sessions"].sort()
            self._atomic_write_json(self.state_path, state)

            self._assert_contained_target(self.history_jsonl_path)
            with open(self.history_jsonl_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return "RECORDED"

    def write_report_files(self, filename_stem: str, json_payload: Dict[str, Any], markdown_text: str) -> Tuple[str, str]:
        safe_stem = _validate_safe_token(filename_stem, "filename_stem")
        json_path = os.path.join(self.reports_dir, f"{safe_stem}.json")
        md_path = os.path.join(self.reports_dir, f"{safe_stem}.md")
        with self._locked_transaction():
            self._atomic_write_json(json_path, json_payload)
            self._atomic_write_text(md_path, markdown_text)
        return json_path, md_path
