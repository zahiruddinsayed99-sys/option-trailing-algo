"""Thread-safe TTL cache with per-key single-flight locking."""

from __future__ import annotations

import threading
import time
from typing import Callable, Generic, TypeVar

T = TypeVar("T")


class SingleFlightTTLCache(Generic[T]):
    """In-memory monotonic TTL cache that coalesces concurrent misses per key."""

    def __init__(self, time_fn: Callable[[], float] = time.monotonic) -> None:
        self._time_fn = time_fn
        self._meta_lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._store: dict[str, tuple[float, T]] = {}

    def _get_key_lock(self, key: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def get(self, key: str) -> T | None:
        now = self._time_fn()
        with self._meta_lock:
            entry = self._store.get(key)
            if entry is not None and now < entry[0]:
                return entry[1]
        return None

    def get_stale(self, key: str) -> T | None:
        with self._meta_lock:
            entry = self._store.get(key)
            return entry[1] if entry is not None else None

    def set(self, key: str, value: T, ttl_sec: float) -> None:
        if ttl_sec <= 0:
            return
        expires_at = self._time_fn() + ttl_sec
        with self._meta_lock:
            self._store[key] = (expires_at, value)

    def invalidate(self, key: str | None = None) -> None:
        with self._meta_lock:
            if key is None:
                self._store.clear()
            else:
                self._store.pop(key, None)

    def get_or_load(
        self,
        key: str,
        ttl_sec: float,
        loader: Callable[[], T | None],
    ) -> tuple[T | None, bool]:
        """Returns (value, cache_hit). Never caches None results."""
        cached = self.get(key)
        if cached is not None:
            return cached, True

        key_lock = self._get_key_lock(key)
        with key_lock:
            cached_again = self.get(key)
            if cached_again is not None:
                return cached_again, True

            value = loader()
            if value is not None:
                self.set(key, value, ttl_sec)
            return value, False
