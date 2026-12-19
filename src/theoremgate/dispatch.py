"""Bounded, best-effort background delivery shared by outbound connectors.

A committed task transaction is authoritative; delivery never raises into the caller.
Every accepted submission owns exactly one permit, released exactly once whether the
work runs, fails, is cancelled, or never reaches a worker. ``close`` is terminal.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable

logger = logging.getLogger(__name__)


class _Permit:
    __slots__ = ("_lock", "_on_release", "_released", "_semaphore")

    def __init__(
        self,
        semaphore: threading.BoundedSemaphore,
        on_release: Callable[[], None] | None = None,
    ):
        self._semaphore = semaphore
        self._on_release = on_release
        self._lock = threading.Lock()
        self._released = False

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        if self._on_release is not None:
            self._on_release()
        self._semaphore.release()


class BoundedDispatcher:
    def __init__(
        self,
        label: str,
        thread_prefix: str,
        max_workers: int,
        max_pending: int,
        log: logging.Logger | None = None,
    ):
        self._log = log or logger
        self._label = label
        self._thread_prefix = thread_prefix
        self._max_workers = max(1, int(max_workers))
        self._max_pending = max(1, int(max_pending))
        self._slots = threading.BoundedSemaphore(self._max_pending)
        self._lock = threading.Lock()
        self._available = self._max_pending
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def available_permits(self) -> int:
        """Return currently free permits without draining the semaphore."""
        with self._lock:
            return self._available

    def _on_permit_released(self) -> None:
        with self._lock:
            self._available += 1

    def _pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._closed:
                raise RuntimeError("dispatcher closed")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix=self._thread_prefix,
                )
            return self._executor

    def submit(self, work: Callable[[], None]) -> bool:
        """Queue ``work``; return False (and log) when dropped. Never raises."""
        if self._closed:
            self._log.warning("%s dropped (delivery closed)", self._label)
            return False
        if not self._slots.acquire(blocking=False):
            self._log.warning("%s dropped (queue full)", self._label)
            return False
        with self._lock:
            self._available -= 1
        permit = _Permit(self._slots, self._on_permit_released)

        def run() -> None:
            try:
                work()
            except Exception as exc:
                # Log only the type: URLs, webhook paths and PATs are credentials.
                self._log.warning("%s delivery failed (%s)", self._label, type(exc).__name__)
            finally:
                permit.release()

        try:
            future: Future[None] = self._pool().submit(run)
        except Exception as exc:
            permit.release()
            self._log.warning("%s dropped (%s)", self._label, type(exc).__name__)
            return False
        # A cancelled future (terminal close) never runs ``run``; release its permit.
        future.add_done_callback(lambda done: permit.release() if done.cancelled() else None)
        return True

    def close(self, *, wait: bool = True) -> None:
        """Stop accepting work, cancel queued work and wait for in-flight deliveries."""
        with self._lock:
            self._closed = True
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=True)
