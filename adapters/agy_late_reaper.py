"""Bounded background cleanup for turns with late readers."""

import logging
from collections import deque
from collections.abc import Callable, Sequence
from threading import Lock, Thread
from typing import Any

_log = logging.getLogger(__name__)


class BoundedLateReaper:
    """Reap late readers with one lazily started worker per instance."""

    def __init__(self, max_pending: int = 16) -> None:
        self._max_pending = max_pending
        self._lock = Lock()
        self._jobs: deque[tuple[tuple[Any, ...], Callable[[], None]]] = deque()
        self._active_count = 0
        self._worker: Thread | None = None

    @property
    def active_count(self) -> int:
        """Count queued jobs and the job whose cleanup is still in progress."""
        with self._lock:
            return self._active_count

    def submit(self, readers: Sequence[Any], cleanup: Callable[[], None]) -> bool:
        """Accept ownership if capacity and a running worker are available.

        Cleanup may run immediately. If the caller moves an ExitStack after
        acceptance, cleanup must wait until the caller publishes the moved stack.
        """
        with self._lock:
            if self._active_count >= self._max_pending:
                return False
            job = (tuple(readers), cleanup)
            if not self._ensure_worker():
                return False
            self._jobs.append(job)
            self._active_count += 1
            return True

    def _ensure_worker(self) -> bool:
        # Called with the queue lock held, so the new worker cannot dequeue yet.
        if self._worker is not None and self._worker.is_alive():
            return True
        worker = Thread(target=self._run, name="agy-late-reaper", daemon=True)
        try:
            worker.start()
        except (RuntimeError, OSError):
            return False
        if not worker.is_alive():
            return False
        self._worker = worker
        return True

    def _run(self) -> None:
        while True:
            with self._lock:
                if not self._jobs:
                    # Retire under the same lock as submit so the next job gets a worker.
                    self._worker = None
                    return
                job = self._jobs.popleft()
            self._run_job(*job)
            del job  # Release readers and cleanup outside the queue lock.

    def _run_job(self, readers: Sequence[Any], cleanup: Callable[[], None]) -> None:
        # Isolate callbacks so even an exception such as SystemExit cannot kill the worker.
        try:
            for reader in readers:
                try:
                    reader.reap()
                except BaseException as exc:
                    _log.warning("late reader reap failed (%s)", type(exc).__name__)
        finally:
            try:
                cleanup()
            except BaseException as exc:
                _log.warning("late reader cleanup failed (%s)", type(exc).__name__)
            finally:
                with self._lock:
                    self._active_count -= 1


DEFAULT_LATE_REAPER = BoundedLateReaper()
