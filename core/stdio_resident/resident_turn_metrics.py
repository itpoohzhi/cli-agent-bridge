"""Безопасные метрики фаз одного хода резидентного процесса."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from core.request_id import sanitize_upstream_request_id
from core.stdio_resident.load_metrics_ring import (
    LoadMetricsRing,
    TurnMetricSample,
    TurnOutcomeKind,
)

__all__ = [
    "ResidentTurnTimer",
    "SubPhaseTiming",
    "format_timing_log_line",
    "get_default_load_metrics_ring",
    "record_turn_timing_sample",
]

_PHASES = frozenset({
    "slot_home_ready",
    "spawn_done",
    "pre_stdin_init",
    "frame_encoded",
    "stdin_written",
    "first_stdout",
    "turn_done",
})
_MODEL_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


@dataclass(frozen=True, slots=True)
class SubPhaseTiming:
    """Длительности фаз в миллисекундах без исходных данных запроса."""

    prep_home_ms: float | None = None
    spawn_ms: float | None = None
    pre_stdin_init_ms: float | None = None
    frame_encode_ms: float | None = None
    stdin_write_ms: float | None = None
    first_stdout_ms: float | None = None
    total_ms: float | None = None
    standby_hit: bool = False
    resumed: bool = False

    def to_log_fields(self) -> dict[str, object]:
        """Возвращает только разрешённые числовые поля и флаги."""
        durations = {
            "prep_home_ms": self.prep_home_ms,
            "spawn_ms": self.spawn_ms,
            "pre_stdin_init_ms": self.pre_stdin_init_ms,
            "frame_encode_ms": self.frame_encode_ms,
            "stdin_write_ms": self.stdin_write_ms,
            "first_stdout_ms": self.first_stdout_ms,
            "total_ms": self.total_ms,
        }
        fields: dict[str, object] = {
            "standby_hit": self.standby_hit is True,
            "resumed": self.resumed is True,
        }
        for key, value in durations.items():
            if value is not None and type(value) in (int, float) and math.isfinite(value):
                fields[key] = round(max(0.0, value), 3)
        return fields


def _elapsed_ms(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    return max(0.0, (end - start) * 1000.0)


class ResidentTurnTimer:
    """Собирает монотонные отметки только для известных фаз хода."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._start = clock()
        self._marks: dict[str, float] = {}
        self._latest: float | None = None
        self._standby_hit = False
        self._resumed = False

    def mark(self, phase: str) -> None:
        if type(phase) is not str or phase not in _PHASES:
            return
        timestamp = self._clock()
        self._marks[phase] = timestamp
        self._latest = timestamp

    def set_flags(self, *, standby_hit: bool = False, resumed: bool = False) -> None:
        self._standby_hit = standby_hit
        self._resumed = resumed

    def finalize(self) -> SubPhaseTiming:
        """Вычисляет интервалы без дополнительного чтения часов."""
        marks = self._marks
        home_base = marks.get("slot_home_ready", self._start)
        spawn = marks.get("spawn_done")
        # Прогретый процесс может пропустить запуск и начальную настройку.
        stdin_base = marks.get("pre_stdin_init", marks.get("spawn_done", home_base))
        encoded = marks.get("frame_encoded")
        written = marks.get("stdin_written")
        return SubPhaseTiming(
            prep_home_ms=_elapsed_ms(self._start, marks.get("slot_home_ready")),
            spawn_ms=_elapsed_ms(home_base, spawn),
            pre_stdin_init_ms=_elapsed_ms(spawn, marks.get("pre_stdin_init")),
            frame_encode_ms=_elapsed_ms(stdin_base, encoded),
            stdin_write_ms=_elapsed_ms(encoded, written),
            first_stdout_ms=_elapsed_ms(
                marks.get("stdin_written", self._start), marks.get("first_stdout")
            ),
            total_ms=_elapsed_ms(self._start, marks.get("turn_done", self._latest)),
            standby_hit=self._standby_hit,
            resumed=self._resumed,
        )


def format_timing_log_line(
    timing: SubPhaseTiming,
    *,
    req_id: str = "",
    model: str = "",
    cache_read_tokens: int | None = None,
    enabled: bool = True,
) -> str | None:
    """Формирует строку журнала без произвольных данных запроса."""
    if not enabled:
        return None
    safe_req_id = sanitize_upstream_request_id(req_id) or "-"
    candidate = model[:64] if type(model) is str else ""
    safe_model = candidate if _MODEL_RE.fullmatch(candidate) else "-"
    fields = timing.to_log_fields()
    cache = cache_read_tokens if type(cache_read_tokens) is int else None
    return (
        f"resident_turn_timing req_id={safe_req_id} model={safe_model} "
        f"prep_home_ms={json.dumps(fields.get('prep_home_ms'))} "
        f"spawn_ms={json.dumps(fields.get('spawn_ms'))} "
        f"standby_hit={json.dumps(fields['standby_hit'])} "
        f"resumed={json.dumps(fields['resumed'])} "
        f"first_stdout_ms={json.dumps(fields.get('first_stdout_ms'))} "
        f"total_ms={json.dumps(fields.get('total_ms'))} "
        f"cache_read_tokens={json.dumps(cache)}"
    )


_DEFAULT_LOAD_METRICS_RING = LoadMetricsRing()


def get_default_load_metrics_ring() -> LoadMetricsRing:
    """Return the bounded process-wide ring used when no ring is provided."""
    return _DEFAULT_LOAD_METRICS_RING


def record_turn_timing_sample(
    timing: SubPhaseTiming,
    *,
    ring: LoadMetricsRing | None = None,
    outcome_kind: TurnOutcomeKind = "ok",
) -> None:
    """Feed one finished turn into ``ring`` or the default ring."""
    # Compare with None: an empty ring may be falsy.
    target_ring = _DEFAULT_LOAD_METRICS_RING if ring is None else ring
    target_ring.record(
        TurnMetricSample(
            wall_ms=timing.total_ms or 0.0,
            visible_ttft_ms=timing.first_stdout_ms,
            standby_hit=timing.standby_hit,
            outcome_kind=outcome_kind,
        )
    )
