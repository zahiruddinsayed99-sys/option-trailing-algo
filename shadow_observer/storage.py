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


class ShadowLockReleaseError(RuntimeError):
    """Raised when an exclusive lockfile fails release verification and cannot be removed."""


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
        self.release_failed_path = f"{self.lock_path}.release_failed"
        self.lock_diagnostic_path = os.path.join(self.state_dir, "lock_release_diagnostic.json")
        self.history_jsonl_path = os.path.join(self.reports_dir, "p1_classifications.jsonl")
        self.conflicts_jsonl_path = os.path.join(self.state_dir, "reconciliation_conflicts.jsonl")
        self.last_reconciliation_report: Optional[Dict[str, Any]] = None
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
    def _record_content_hash(rec: Dict[str, Any]) -> str:
        normalized = dict(rec)
        if normalized.get("instrument") is not None:
            normalized["instrument"] = str(normalized["instrument"]).strip().upper()
        if normalized.get("trading_date") is not None:
            normalized["trading_date"] = str(normalized["trading_date"]).strip()
        return hashlib.sha256(
            json.dumps(normalized, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()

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

    def _is_token_release_failed(
        self,
        owner_token: str,
        lock_info: Optional[Dict[str, Any]],
    ) -> bool:
        if not owner_token:
            return False
        if isinstance(lock_info, dict) and lock_info.get("status") == "RELEASE_FAILED":
            return True
        rel_info = self._read_lock_metadata(self.release_failed_path)
        return (
            isinstance(rel_info, dict)
            and rel_info.get("lock_token") == owner_token
            and rel_info.get("status") == "RELEASE_FAILED"
        )

    def _record_and_raise_lock_release_failure(
        self,
        *,
        lock_token: str,
        local_host: str,
        reason: str,
        cause: Optional[BaseException] = None,
    ) -> None:
        """Persists critical diagnostics and raises ShadowLockReleaseError loudly."""
        now_ist = datetime.datetime.now(IST).isoformat()
        diag = {
            "status": "RELEASE_FAILED",
            "recovery_status": "PENDING_RECOVERY",
            "pid": os.getpid(),
            "tid": threading.get_ident(),
            "host": local_host,
            "lock_token": lock_token,
            "lock_path": self.lock_path,
            "release_failed_marker_path": self.release_failed_path,
            "diagnostic_path": self.lock_diagnostic_path,
            "failed_at_ist": now_ist,
            "reason": reason,
            "body_exception": repr(cause) if cause is not None else None,
        }
        # Best-effort in-place status update on the lockfile itself; if still locked,
        # the sibling atomic .release_failed marker reliably disambiguates it.
        cur = self._read_lock_metadata(self.lock_path)
        if isinstance(cur, dict) and cur.get("lock_token") == lock_token:
            cur_updated = dict(cur)
            cur_updated["status"] = "RELEASE_FAILED"
            cur_updated["failed_at_ist"] = now_ist
            cur_updated["release_failure_reason"] = reason
            try:
                with open(self.lock_path, "w", encoding="utf-8") as lf:
                    json.dump(cur_updated, lf)
                    lf.flush()
                    os.fsync(lf.fileno())
            except OSError:
                pass

        for target in (self.release_failed_path, self.lock_diagnostic_path):
            try:
                self._atomic_write_json(target, diag)
            except OSError:
                pass

        msg = (
            f"CRITICAL lock release failure for shadow storage lock (PID {os.getpid()} on {local_host}, "
            f"token={lock_token}): {reason}. Diagnostics preserved at {self.lock_diagnostic_path}."
        )
        logging.getLogger("shadow_observer.p1").critical(msg)
        if cause is not None:
            raise ShadowLockReleaseError(msg) from cause
        raise ShadowLockReleaseError(msg)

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

    def _try_reclaim_release_failed_lock(self, expected_token: str) -> bool:
        """Safely reclaims a lockfile from a completed transaction marked RELEASE_FAILED."""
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
            r_meta = self._read_lock_metadata(reclaim_path)
            if r_meta and _is_process_alive(int(r_meta.get("pid", 0) or 0)) is False:
                self._remove_with_sharing_retry(reclaim_path, timeout_sec=0.2)
            return False

        try:
            cur_meta = self._read_lock_metadata(self.lock_path)
            if cur_meta is None or cur_meta.get("lock_token") != expected_token:
                return False
            if not self._is_token_release_failed(expected_token, cur_meta):
                return False
            removed = self._remove_with_sharing_retry(self.lock_path, timeout_sec=0.5)
            if not removed or os.path.exists(self.lock_path):
                after = self._read_lock_metadata(self.lock_path)
                if after is not None and after.get("lock_token") == expected_token:
                    return False
                if os.path.exists(self.lock_path) and not removed:
                    return False

            rel_meta = self._read_lock_metadata(self.release_failed_path)
            if isinstance(rel_meta, dict) and rel_meta.get("lock_token") == expected_token:
                self._remove_with_sharing_retry(self.release_failed_path, timeout_sec=0.2)

            diag = self._read_lock_metadata(self.lock_diagnostic_path)
            if isinstance(diag, dict) and diag.get("lock_token") == expected_token:
                diag_updated = dict(diag)
                diag_updated["recovery_status"] = "RECOVERED"
                diag_updated["recovered_at_ist"] = datetime.datetime.now(IST).isoformat()
                diag_updated["recovered_by_pid"] = os.getpid()
                try:
                    self._atomic_write_json(self.lock_diagnostic_path, diag_updated)
                except OSError:
                    pass
            logging.getLogger("shadow_observer.p1").warning(
                "Recovered RELEASE_FAILED shadow storage lock (token=%s) via PID %d.",
                expected_token,
                os.getpid(),
            )
            return True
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
        last_release_failed = False

        while not acquired:
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                try:
                    payload = {
                        "pid": os.getpid(),
                        "tid": threading.get_ident(),
                        "host": local_host,
                        "lock_token": my_token,
                        "status": "ACTIVE",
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
                        owner_token = str(info.get("lock_token") or "")
                        owner_pid = int(info.get("pid", 0) or 0)
                        last_release_failed = self._is_token_release_failed(owner_token, info)
                        if last_release_failed:
                            if self._try_reclaim_release_failed_lock(owner_token):
                                last_info = None
                                last_release_failed = False
                                continue
                        elif info.get("host") == local_host:
                            if _is_process_alive(owner_pid) is False and owner_token:
                                if self._try_reclaim_dead_lock(owner_token, owner_pid):
                                    last_info = None
                                    last_release_failed = False
                                    continue
                if now_mono >= deadline:
                    owner_desc = (
                        f"PID {last_info.get('pid')} on {last_info.get('host')}"
                        if isinstance(last_info, dict)
                        else "unreadable/initializing owner"
                    )
                    if last_release_failed:
                        raise ShadowLockReleaseError(
                            f"Cannot acquire shadow storage lock after {timeout_s:.2f}s: previous completed "
                            f"transaction ({owner_desc}, status=RELEASE_FAILED) left an unreleased lockfile "
                            f"that could not be removed; diagnostics at {self.lock_diagnostic_path}"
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

        body_exc: Optional[BaseException] = None
        try:
            yield
        except BaseException as exc:
            body_exc = exc
            raise
        finally:
            cur = self._read_lock_metadata(self.lock_path)
            exists_now = os.path.exists(self.lock_path)
            owns_or_unreadable = (
                (isinstance(cur, dict) and cur.get("lock_token") == my_token)
                or (cur is None and exists_now)
            )
            if owns_or_unreadable:
                rel_timeout = float(getattr(self.cfg, "lock_release_timeout_sec", 1.5))
                removed = self._remove_with_sharing_retry(self.lock_path, timeout_sec=rel_timeout)
                still_present_for_me = False
                if os.path.exists(self.lock_path):
                    after_meta = self._read_lock_metadata(self.lock_path)
                    if after_meta is None or after_meta.get("lock_token") == my_token:
                        still_present_for_me = True
                if not removed or still_present_for_me:
                    reason = (
                        f"_remove_with_sharing_retry failed after {rel_timeout:.2f}s"
                        if not removed
                        else f"Lockfile verification failed: {self.lock_path} still present after release"
                    )
                    self._record_and_raise_lock_release_failure(
                        lock_token=my_token,
                        local_host=local_host,
                        reason=reason,
                        cause=body_exc,
                    )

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

    def _inspect_jsonl_unlocked(self) -> Dict[str, Any]:
        """Inspects p1_classifications.jsonl for valid keyed records, duplicates, internal conflicts, and corrupt lines."""
        records: Dict[str, Dict[str, Any]] = {}
        discarded_corrupt: List[Dict[str, Any]] = []
        internal_conflicts: List[Dict[str, Any]] = []
        deduplicated_keys: List[str] = []

        if not os.path.isfile(self.history_jsonl_path) or os.path.islink(self.history_jsonl_path):
            return {
                "records_by_key": records,
                "discarded_corrupt": discarded_corrupt,
                "internal_conflicts": internal_conflicts,
                "deduplicated_keys": deduplicated_keys,
            }

        try:
            with open(self.history_jsonl_path, "r", encoding="utf-8") as f:
                for line_no, raw_line in enumerate(f, start=1):
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception as exc:
                        discarded_corrupt.append(
                            {
                                "line_number": line_no,
                                "reason": f"json_decode_error: {exc}",
                                "raw_preview": line[:200],
                                "raw_line": line,
                            }
                        )
                        continue
                    if not isinstance(rec, dict):
                        discarded_corrupt.append(
                            {
                                "line_number": line_no,
                                "reason": "non_dict_json_record",
                                "raw_preview": line[:200],
                                "raw_line": line,
                            }
                        )
                        continue
                    inst = str(rec.get("instrument", "")).strip().upper()
                    t_date = str(rec.get("trading_date", "")).strip()
                    if not inst or not t_date:
                        discarded_corrupt.append(
                            {
                                "line_number": line_no,
                                "reason": "missing_instrument_or_trading_date",
                                "raw_preview": line[:200],
                                "raw_line": line,
                            }
                        )
                        continue
                    key = f"{inst}:{t_date}"
                    if key in records:
                        prev_rec = records[key]
                        prev_hash = self._record_content_hash(prev_rec)
                        cur_hash = self._record_content_hash(rec)
                        if prev_hash == cur_hash:
                            if key not in deduplicated_keys:
                                deduplicated_keys.append(key)
                        else:
                            internal_conflicts.append(
                                {
                                    "key": key,
                                    "instrument": inst,
                                    "trading_date": t_date,
                                    "conflict_type": "jsonl_internal_duplicate_conflict",
                                    "displaced_hash": prev_hash,
                                    "replacement_hash": cur_hash,
                                    "displaced_record": prev_rec,
                                }
                            )
                    records[key] = rec
        except Exception as exc:
            discarded_corrupt.append(
                {
                    "line_number": 0,
                    "reason": f"jsonl_read_error: {exc}",
                    "raw_preview": "",
                    "raw_line": "",
                }
            )

        return {
            "records_by_key": records,
            "discarded_corrupt": discarded_corrupt,
            "internal_conflicts": internal_conflicts,
            "deduplicated_keys": deduplicated_keys,
        }

    def _read_valid_jsonl_records_unlocked(self) -> Tuple[Dict[str, Dict[str, Any]], bool]:
        """Reads valid classification records from JSONL; reports if any corrupt/partial lines existed."""
        info = self._inspect_jsonl_unlocked()
        return info["records_by_key"], bool(info["discarded_corrupt"])

    def _archive_conflict_records_unlocked(self, entries: List[Dict[str, Any]]) -> None:
        """Persists displaced valid records to reconciliation_conflicts.jsonl idempotently."""
        if not entries:
            return
        self._assert_contained_target(self.conflicts_jsonl_path)
        existing_sig = set()
        if os.path.isfile(self.conflicts_jsonl_path) and not os.path.islink(self.conflicts_jsonl_path):
            try:
                with open(self.conflicts_jsonl_path, "r", encoding="utf-8") as cf:
                    for ln in cf:
                        s = ln.strip()
                        if not s:
                            continue
                        try:
                            item = json.loads(s)
                            if isinstance(item, dict):
                                existing_sig.add(
                                    (
                                        item.get("key"),
                                        item.get("conflict_type"),
                                        item.get("authoritative_hash"),
                                        item.get("displaced_hash"),
                                    )
                                )
                        except Exception:
                            continue
            except OSError:
                pass

        to_append: List[Dict[str, Any]] = []
        for entry in entries:
            sig = (
                entry.get("key"),
                entry.get("conflict_type"),
                entry.get("authoritative_hash"),
                entry.get("displaced_hash"),
            )
            if sig not in existing_sig:
                existing_sig.add(sig)
                to_append.append(entry)

        if to_append:
            with open(self.conflicts_jsonl_path, "a", encoding="utf-8") as cf:
                for entry in to_append:
                    cf.write(json.dumps(entry, ensure_ascii=False) + "\n")
                cf.flush()
                os.fsync(cf.fileno())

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
                    inst = str(data.get("instrument", "")).strip().upper()
                    t_date = str(data.get("trading_date", "")).strip()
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
            t_date = str(rec.get("trading_date", "")).strip()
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

    def get_last_reconciliation_report(self) -> Optional[Dict[str, Any]]:
        return self.last_reconciliation_report

    def reconcile_from_disk(self) -> Dict[str, Any]:
        """Deterministically reconciles state index, snapshots, and JSONL with conflict preservation."""
        with self._locked_transaction():
            self._cleanup_orphaned_temps()
            pre_state_valid = False
            if os.path.isfile(self.state_path) and not os.path.islink(self.state_path):
                try:
                    with open(self.state_path, "r", encoding="utf-8") as sf:
                        parsed = json.load(sf)
                    pre_state_valid = isinstance(parsed, dict)
                except Exception:
                    pre_state_valid = False

            cur = self._load_or_recover_state_unlocked()
            disk = self._rebuild_state_from_disk()

            recovered_snapshots: List[str] = []
            state_changed = False
            if not pre_state_valid:
                recovered_snapshots.extend(f"eod:{k}" for k in sorted(cur["eod_snapshots"]))
                recovered_snapshots.extend(f"morning:{k}" for k in sorted(cur["morning_snapshots"]))
                if any(cur.values()):
                    state_changed = True
            else:
                for section, prefix in (("eod_snapshots", "eod"), ("morning_snapshots", "morning")):
                    for k, v in disk[section].items():
                        if k not in cur[section]:
                            cur[section][k] = v
                            recovered_snapshots.append(f"{prefix}:{k}")
                            state_changed = True

            # Normalize state classification keys by canonical (INSTRUMENT:YYYY-MM-DD)
            normalized_state_cls: Dict[str, Dict[str, Any]] = {}
            for raw_k, rec in cur.get("session_classifications", {}).items():
                if not isinstance(rec, dict):
                    continue
                inst = str(rec.get("instrument", "")).strip().upper()
                t_date = str(rec.get("trading_date", "")).strip()
                norm_k = f"{inst}:{t_date}" if (inst and t_date) else str(raw_k)
                if norm_k != raw_k:
                    state_changed = True
                normalized_state_cls[norm_k] = rec
            cur["session_classifications"] = normalized_state_cls

            jsonl_info = self._inspect_jsonl_unlocked()
            jsonl_recs: Dict[str, Dict[str, Any]] = jsonl_info["records_by_key"]
            discarded_corrupt: List[Dict[str, Any]] = jsonl_info["discarded_corrupt"]
            internal_conflicts: List[Dict[str, Any]] = jsonl_info["internal_conflicts"]
            dedup_keys: List[str] = jsonl_info["deduplicated_keys"]

            recovered_to_jsonl: List[str] = []
            recovered_to_state: List[str] = []
            conflicting_records: List[Dict[str, Any]] = []
            archive_entries: List[Dict[str, Any]] = []
            now_ist = datetime.datetime.now(IST).isoformat()
            logger = logging.getLogger("shadow_observer.p1")

            if not pre_state_valid:
                # observer_state.json was missing or corrupt; classifications came from JSONL
                recovered_to_state = sorted(normalized_state_cls.keys())

            all_keys = sorted(set(normalized_state_cls.keys()) | set(jsonl_recs.keys()))
            final_cls: Dict[str, Dict[str, Any]] = {}

            for k in all_keys:
                in_state = k in normalized_state_cls
                in_jsonl = k in jsonl_recs
                if in_state and not in_jsonl:
                    final_cls[k] = normalized_state_cls[k]
                    recovered_to_jsonl.append(k)
                elif in_jsonl and not in_state:
                    j_rec = jsonl_recs[k]
                    final_cls[k] = j_rec
                    normalized_state_cls[k] = j_rec
                    recovered_to_state.append(k)
                    state_changed = True
                else:
                    s_rec = normalized_state_cls[k]
                    j_rec = jsonl_recs[k]
                    s_hash = self._record_content_hash(s_rec)
                    j_hash = self._record_content_hash(j_rec)
                    if s_hash == j_hash:
                        final_cls[k] = s_rec
                    else:
                        # Authoritative policy: observer_state.json wins; valid JSONL record preserved in archive.
                        final_cls[k] = s_rec
                        inst = str(s_rec.get("instrument", k.split(":", 1)[0])).strip().upper()
                        t_date = str(s_rec.get("trading_date", k.split(":", 1)[1] if ":" in k else "")).strip()
                        c_summary = {
                            "key": k,
                            "instrument": inst,
                            "trading_date": t_date,
                            "conflict_type": "state_jsonl_mismatch",
                            "authoritative_source": "state",
                            "authoritative_hash": s_hash,
                            "displaced_hash": j_hash,
                            "conflict_archive_path": self.conflicts_jsonl_path,
                        }
                        conflicting_records.append(c_summary)
                        archive_entries.append(
                            {
                                **c_summary,
                                "archived_at_ist": now_ist,
                                "displaced_record": j_rec,
                            }
                        )
                        logger.warning(
                            "Reconciliation conflict for %s (state=%s vs jsonl=%s): preserved state as authoritative and archived displaced JSONL record.",
                            k,
                            s_hash[:12],
                            j_hash[:12],
                        )

            for iconf in internal_conflicts:
                k = iconf["key"]
                auth_rec = final_cls.get(k)
                auth_hash = self._record_content_hash(auth_rec) if auth_rec is not None else iconf["replacement_hash"]
                if iconf["displaced_hash"] != auth_hash:
                    c_summary = {
                        "key": k,
                        "instrument": iconf["instrument"],
                        "trading_date": iconf["trading_date"],
                        "conflict_type": iconf["conflict_type"],
                        "authoritative_source": "state" if k in normalized_state_cls else "latest_valid_jsonl",
                        "authoritative_hash": auth_hash,
                        "displaced_hash": iconf["displaced_hash"],
                        "conflict_archive_path": self.conflicts_jsonl_path,
                    }
                    conflicting_records.append(c_summary)
                    archive_entries.append(
                        {
                            **c_summary,
                            "archived_at_ist": now_ist,
                            "displaced_record": iconf["displaced_record"],
                        }
                    )
                    logger.warning(
                        "Reconciliation internal JSONL conflict for %s: archived earlier displaced valid JSONL record (%s).",
                        k,
                        iconf["displaced_hash"][:12],
                    )

            # Ensure eligible_sessions stays consistent with all reconciled classifications
            expected_eligible = set(cur.get("eligible_sessions", []))
            for rec in final_cls.values():
                t_date = str(rec.get("trading_date", "")).strip()
                if rec.get("regime") and rec.get("regime") != "INSUFFICIENT DATA" and t_date:
                    if t_date not in expected_eligible:
                        expected_eligible.add(t_date)
                        state_changed = True
            sorted_eligible = sorted(expected_eligible)
            if sorted_eligible != cur.get("eligible_sessions", []):
                cur["eligible_sessions"] = sorted_eligible
                state_changed = True

            if archive_entries:
                self._archive_conflict_records_unlocked(archive_entries)

            corrupt_backup_path: Optional[str] = None
            raw_corrupt_lines = [c["raw_line"] for c in discarded_corrupt if c.get("raw_line")]
            if raw_corrupt_lines:
                ts_tag = datetime.datetime.now(IST).strftime("%Y%m%dT%H%M%S")
                corrupt_backup_path = os.path.join(self.state_dir, f"p1_classifications.corrupt.{ts_tag}.jsonl")
                self._atomic_write_text(corrupt_backup_path, "\n".join(raw_corrupt_lines) + "\n")
                logger.warning(
                    "Reconciliation quarantined %d corrupt JSONL line(s) to %s.",
                    len(raw_corrupt_lines),
                    corrupt_backup_path,
                )

            if state_changed:
                self._atomic_write_json(self.state_path, cur)

            jsonl_needs_rebuild = bool(
                discarded_corrupt
                or recovered_to_jsonl
                or conflicting_records
                or dedup_keys
            )
            if jsonl_needs_rebuild:
                lines = [
                    json.dumps(final_cls[k], ensure_ascii=False)
                    for k in sorted(final_cls)
                ]
                content = ("\n".join(lines) + "\n") if lines else ""
                self._atomic_write_text(self.history_jsonl_path, content)

            report = {
                "authoritative_policy": {
                    "state_only": "state_authoritative_rebuild_jsonl",
                    "jsonl_only": "jsonl_authoritative_recover_to_state",
                    "same_key_conflict": "state_authoritative_archive_conflicting_jsonl",
                    "jsonl_internal_duplicate_conflict": "latest_valid_jsonl_authoritative_archive_prior",
                    "corrupt_jsonl_line": "discard_invalid_syntax_and_backup_raw",
                },
                "quarantined_corrupt_state": not pre_state_valid and any(
                    fn.startswith("observer_state.corrupt.") for fn in os.listdir(self.state_dir)
                ),
                "corrupt_jsonl_backup_path": corrupt_backup_path,
                "recovered_snapshots": sorted(recovered_snapshots),
                "recovered_to_jsonl": sorted(recovered_to_jsonl),
                "recovered_to_state": sorted(recovered_to_state),
                "discarded_corrupt_jsonl": [
                    {k2: v2 for k2, v2 in item.items() if k2 != "raw_line"}
                    for item in discarded_corrupt
                ],
                "conflicting_records": conflicting_records,
                "deduplicated_jsonl_keys": sorted(dedup_keys),
                "rebuilt_state": bool(state_changed or not pre_state_valid),
                "rebuilt_jsonl": jsonl_needs_rebuild,
                "reconciled_at_ist": now_ist,
            }
            self.last_reconciliation_report = report
            result = dict(cur)
            result["last_reconciliation_report"] = report
            return result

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
