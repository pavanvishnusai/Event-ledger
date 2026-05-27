from __future__ import annotations

from contextlib import contextmanager
from threading import Lock
from typing import Iterator


class EventLockManager:
    """
    In-process lock manager keyed by event id.

    This prevents duplicate downstream apply calls for concurrent submissions
    of the same event id within a single service process.
    """

    def __init__(self) -> None:
        self._global_lock = Lock()
        self._locks: dict[str, Lock] = {}

    @contextmanager
    def lock_for(self, event_id: str) -> Iterator[None]:
        with self._global_lock:
            lock = self._locks.get(event_id)
            if lock is None:
                lock = Lock()
                self._locks[event_id] = lock

        lock.acquire()
        try:
            yield
        finally:
            lock.release()

