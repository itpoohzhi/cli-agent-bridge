"""O(1) потокобезопасные счётчики телеметрии execution-профилей (GRAFT-01)."""

# pyright: strict

from __future__ import annotations

import threading
from typing import Final

COUNTER_NAMES: Final[tuple[str, ...]] = (
    "possible_effect",
    "unclosed_tool_call",
    "sse_overflow",
    "live_invalidated",
    "busy_503",
    "orphan_pids",
    "foreign_pgid",
    "non_coder_ttfb_samples",
)


class ExecProfileTelemetry:
    """Хранит фиксированный набор счётчиков без секретов и динамических ключей."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._counters: dict[str, int] = {name: 0 for name in COUNTER_NAMES}

    def inc(self, name: str, delta: int = 1) -> int:
        """Инкрементирует известный счётчик за O(1); неизвестные имена отклоняет."""
        if name not in self._counters:
            raise ValueError(f"unknown_telemetry_counter:{name}")
        if delta < 0:
            raise ValueError("negative_telemetry_delta")
        with self._lock:
            value = self._counters[name] + delta
            self._counters[name] = value
            return value

    def snapshot(self) -> dict[str, int]:
        """Возвращает копию текущих счётчиков за O(1)."""
        with self._lock:
            return dict(self._counters)

    def reset(self) -> None:
        """Сбрасывает счётчики (используется для изоляции тестов)."""
        with self._lock:
            for name in COUNTER_NAMES:
                self._counters[name] = 0


_GLOBAL_TELEMETRY: Final[ExecProfileTelemetry] = ExecProfileTelemetry()


def get_exec_telemetry() -> ExecProfileTelemetry:
    """Возвращает общий экземпляр телеметрии процесса."""
    return _GLOBAL_TELEMETRY
