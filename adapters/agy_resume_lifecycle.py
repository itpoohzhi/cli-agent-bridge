"""Serialize resume lifecycle transitions with process creation and registration."""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable
from typing import final

from core.backend_adapter import BackendUnavailable


@final
class ResumeLifecycleGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._draining = False
        self._closed = False

    def is_draining(self) -> bool:
        with self._lock:
            return self._draining

    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def begin_drain(self, on_transition: Callable[[], None] | None = None) -> None:
        with self._lock:
            self._draining = True
            if on_transition is not None:
                on_transition()

    def close(self, on_transition: Callable[[], None] | None = None) -> None:
        with self._lock:
            self._draining = True
            self._closed = True
            if on_transition is not None:
                on_transition()

    def run_spawn(self, spawn: Callable[[], subprocess.Popen[bytes]],
                  register: Callable[[int], None], *, is_replay: bool = False) -> subprocess.Popen[bytes]:
        with self._lock:
            if self._closed or (is_replay and self._draining):
                raise BackendUnavailable("agy_draining_or_overloaded")
            process = spawn()
            register(process.pid)
            return process
