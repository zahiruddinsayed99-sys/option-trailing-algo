"""Hardened isolated storage, symlink/traversal guards, PID-safe locking, and crash recovery."""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import logging
import os
import re
import socket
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


def _is_process_alive(pid: int) -> Optional[bool]:
    """Checks whether an OS process with `pid` is alive on the local host.

    Returns True if alive, False if definitively dead/absent, or None if indeterminate.
    """
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = kernel32.GetLastError()
            if err == 5:  # ERROR_ACCESS_DENIED -> process exists
                return True
            if err == 87:  # ERROR_INVALID_PARAMETER -> PID does not exist
                return False
            return None
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return None
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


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
    """Atomic, symlink-safe, PID-locked, recoverable persistence for P1 Shadow Observer."""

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

    @staticmethod
    def _read_lock_metadata(path: str) -> Optional[Dict[str, Any]]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def _remove_with_sharing_retry(path: str, timeout_sec: float = 1.0) -> bool:
        """Removes a lockfile, retrying briefly on transient Windows sharing violations."""
        deadline = time.monotonic() + max(0.05, timeout_sec)
        while True:
            try:
                os.remove(path)
                return True
            except FileNotFoundError:
                return True
            except PermissionError:
                # Another contender may briefly hold the lockfile open to inspect its owner PID.
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.005)
            except OSError:
                return False

    def _try_reclaim_dead_lock(self, expected_token: str, expected_pid: int) -> bool:
        """Safely removes a confirmed-stale lockfile using an exclusive reclaim guard."""
        reclaim_path = f"{self.lock_path}.reclaim"
        self._assert_contained_target(reclaim_path)
        reclaim_token = uuid.uuid4().hex
        try:
            rfd = os.open(reclaim_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            try:
                os.write(
                    rfd,
                    json.dumps({"pid": os.getpid(), "token": reclaim_token}).encode("utf-8"),
                )
            finally:
                os.close(rfd)
        except (FileExistsError, PermissionError):
            # Clean abandoned reclaim guard only if its owner PID is dead
            r_meta = self._read_lock_metadata(reclaim_path)
            if r_meta and _is_process_alive(int(r_meta.get("pid", 0) or 0)) is False:
                self._remove_with_sharing_retry(reclaim_path, timeout_sec=0.2)
            return False

        try:
            cur_meta = self._read_lock_metadata(self.lock_path)
            if cur_meta is None:
                return False
            if cur_meta.get("lock_token") != expected_token:
                return False
            if _is_process_alive(expected_pid) is not False:
                return False
            return self._remove_with_sharing_retry(self.lock_path, timeout_sec=0.5)
        except OSError:
            return False
        finally:
            r_cur = self._read_lock_metadata(reclaim_path)
            if r_cur and r_cur.get("token") == reclaim_token:
                self._remove_with_sharing_retry(reclaim_path, timeout_sec=0.5)

    @contextlib.contextmanager
    def _excl_lock_transaction(self, acquire_timeout_sec: Optional[float] = None) -> Iterator[None]:
        """Owner-aware O_EXCL lockfile protocol; never breaks active locks by elapsed age."""
        timeout_s = (
            float(acquire_timeout_sec)
            if acquire_timeout_sec is not None
            else float(self.cfg.lock_acquire_timeout_sec)
        )
        deadline = time.monotonic() + max(0.05, timeout_s)
        local_host = socket.gethostname()
        my_token = uuid.uuid4().hex
        acquired = False
        last_meta_check = 0.0
        last_info: Optional[Dict[str, Any]] = None

        while not acquired:
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                try:
                    payload = {
                        "pid": os.getpid(),
                        "tid": threading.get_ident(),
                        "host": local_host,
                        "lock_token": my_token,
                        "acquired_at_epoch": time.time(),
                    }
                    os.write(fd, json.dumps(payload).encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
                acquired = True
            except FileExistsError:
                now_mono = time.monotonic()
                if last_info is None or (now_mono - last_meta_check) >= 0.05:
                    last_meta_check = now_mono
                    info = self._read_lock_metadata(self.lock_path)
                    if info is not None:
                        last_info = info
                        if info.get("host") == local_host:
                            owner_pid = int(info.get("pid", 0) or 0)
                            owner_token = str(info.get("lock_token") or "")
                            if _is_process_alive(owner_pid) is False and owner_token:
                                if self._try_reclaim_dead_lock(owner_token, owner_pid):
                                    last_info = None
                                    continue
                if now_mono >= deadline:
                    owner_desc = (
                        f"PID {last_info.get('pid')} on {last_info.get('host')}"
                        if isinstance(last_info, dict)
                        else "unreadable/initializing owner"
                    )
                    raise TimeoutError(
                        f"Timed out after {timeout_s:.2f}s waiting for active shadow storage lock ({owner_desc})"
                    )
                time.sleep(0.01)
            except PermissionError:
                # Windows raises PermissionError transiently if lockfile is delete-pending.
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out after {timeout_s:.2f}s waiting for Windows lockfile deletion"
                    )
                time.sleep(0.01)

        try:
            yield
        finally:
            cur = self._read_lock_metadata(self.lock_path)
            if cur is not None and cur.get("lock_token") == my_token:
                self._remove_with_sharing_retry(self.lock_path, timeout_sec=1.5)

    @contextlib.contextmanager
    def _locked_transaction(self, acquire_timeout_sec: Optional[float] = None) -> Iterator[None]:
        """Provides in-process + cross-process serialization for state & JSONL updates."""
        with self._io_lock:
            self._assert_contained_target(self.lock_path)
            if fcntl is not None and not self.cfg.force_excl_lock:
                with open(self.lock_path, "a+", encoding="utf-8") as lf:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            else:
                with self._excl_lock_transaction(acquire_timeout_sec=acquire_timeout_sec):
                    yield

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

    def _read_valid_jsonl_records_unlocked(self) -> Tuple[Dict[str, Dict[str, Any]], bool]:
        """Reads valid classification records from JSONL; reports if any corrupt/partial lines existed."""
        records: Dict[str, Dict[str, Any]] = {}
        had_corrupt = False
        if not os.path.isfile(self.history_jsonl_path) or os.path.islink(self.history_jsonl_path):
            return records, False
        try:
            with open(self.history_jsonl_path, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        had_corrupt = True
                        continue
                    if not isinstance(rec, dict):
                        had_corrupt = True
                        continue
                    inst = str(rec.get("instrument", "")).upper()
                    t_date = str(rec.get("trading_date", ""))
                    if not inst or not t_date:
                        had_corrupt = True
                        continue
                    records[f"{inst}:{t_date}"] = rec
        except Exception:
            had_corrupt = True
        return records, had_corrupt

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

        jsonl_recs, _ = self._read_valid_jsonl_records_unlocked()
        for key, rec in jsonl_recs.items():
            rebuilt["session_classifications"][key] = rec
            t_date = str(rec.get("trading_date", ""))
            if rec.get("regime") and rec.get("regime") != "INSUFFICIENT DATA":
                if t_date and t_date not in rebuilt["eligible_sessions"]:
                    rebuilt["eligible_sessions"].append(t_date)
        rebuilt["eligible_sessions"].sort()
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
        """Bidirectionally reconciles state index, snapshots, and JSONL after interrupted runs."""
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

            # Repair JSONL if it had partial/corrupt trailing lines or missed a state classification
            jsonl_recs, had_corrupt = self._read_valid_jsonl_records_unlocked()
            state_cls = cur.get("session_classifications", {})
            missing_in_jsonl = [k for k in state_cls if k not in jsonl_recs]
            if had_corrupt or missing_in_jsonl:
                merged_jsonl = dict(jsonl_recs)
                for k in missing_in_jsonl:
                    merged_jsonl[k] = state_cls[k]
                lines = [
                    json.dumps(merged_jsonl[k], ensure_ascii=False)
                    for k in sorted(merged_jsonl)
                ]
                content = ("\n".join(lines) + "\n") if lines else ""
                self._atomic_write_text(self.history_jsonl_path, content)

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
