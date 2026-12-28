from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

TURN_PHASE_SPAN_ENV = "BRIDGE_TURN_PHASE_SPAN_ENABLED"

_LOG = logging.getLogger(__name__)
_EMIT_ERROR_LOCK = threading.Lock()
_emit_error_count = 0
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_CREDENTIAL = re.compile(
    r"(?:^|[^a-z0-9])(?:sk[-_]|gh[pousr]_|github_pat_|xox[baprs]-|"
    r"eyj[a-z0-9_-]+\.|akia[a-z0-9]{16}|"
    r"(?:api[-_]?key|access[-_]?token|authorization|bearer|password|secret)[:/])",
    re.IGNORECASE | re.ASCII,
)

_LogValue = str | int | float | bool | None


def _enabled_value(value: object) -> bool:
    return value is True or (isinstance(value, str) and value.casefold() in _TRUE_VALUES)


def is_turn_phase_span_enabled(
    env: Mapping[str, str] | None = None,
    dynamic: Mapping[str, object] | None = None,
) -> bool:
    """Явное значение окружения, в том числе пустое, перекрывает конфиг."""
    environment = os.environ if env is None else env
    value = environment.get(TURN_PHASE_SPAN_ENV)
    if value is not None:
        return _enabled_value(value)
    if dynamic is None:
        return False
    return _enabled_value(dynamic.get(TURN_PHASE_SPAN_ENV, dynamic.get("turn_phase_span_enabled")))


def _safe_label(value: str, pattern: re.Pattern[str]) -> str:
    if not value:
        return ""
    if not pattern.fullmatch(value) or "://" in value or _CREDENTIAL.search(value):
        return "[redacted]"
    return value


def _valid_ms(ms: float | None) -> float | None:
    if ms is None or not math.isfinite(ms) or ms < 0:
        return None
    return round(ms, 2)


def _valid_tokens(tokens: int | None) -> int | None:
    if tokens is None or isinstance(tokens, bool) or tokens < 0:
        return None
    return tokens


@dataclass(slots=True)
class TurnPhaseSpan:
    """Строковые поля — служебные идентификаторы и коды, не секреты и не тексты ошибок."""

    request_id: str
    model: str
    action: str
    emulate_tools: bool
    enabled: bool
    started_mono: float
    admit_lock_wait_ms: float | None = None
    slot_prep_ms: float | None = None
    spawn_ms: float | None = None
    prewrite_sqlite_ms: float | None = None
    ttft_ms: float | None = None
    total_ms: float | None = None
    cache_read_tokens: int | None = None
    outcome: str = "in_progress"
    reason: str = ""

    def record_phase(self, name: str, ms: float) -> None:
        value = _valid_ms(ms)
        if value is None:
            return
        match name.removesuffix("_ms"):
            case "admit_lock_wait":
                self.admit_lock_wait_ms = value
            case "slot_prep":
                self.slot_prep_ms = value
            case "spawn":
                self.spawn_ms = value
            case "prewrite_sqlite":
                self.prewrite_sqlite_ms = value
            case "ttft":
                self.ttft_ms = value
            case "total":
                self.total_ms = value

    def record_cache_read(self, tokens: int | None) -> None:
        self.cache_read_tokens = _valid_tokens(tokens)

    def finish(self, outcome: str, reason: str, end_mono: float) -> None:
        self.outcome = outcome
        self.reason = reason
        self.record_phase("total", (end_mono - self.started_mono) * 1000)

    def to_log_fields(self) -> dict[str, _LogValue]:
        return {
            **_start_fields(self),
            "admit_lock_wait_ms": _valid_ms(self.admit_lock_wait_ms),
            "slot_prep_ms": _valid_ms(self.slot_prep_ms),
            "spawn_ms": _valid_ms(self.spawn_ms),
            "prewrite_sqlite_ms": _valid_ms(self.prewrite_sqlite_ms),
            "ttft_ms": _valid_ms(self.ttft_ms),
            "total_ms": _valid_ms(self.total_ms),
            "cache_read_tokens": _valid_tokens(self.cache_read_tokens),
            "outcome": _safe_label(self.outcome, _CODE),
            "reason": _safe_label(self.reason, _CODE),
        }


def _start_fields(span: TurnPhaseSpan) -> dict[str, _LogValue]:
    return {
        "request_id": _safe_label(span.request_id, _IDENTIFIER),
        "model": _safe_label(span.model, _IDENTIFIER),
        "action": _safe_label(span.action, _CODE),
        "emulate_tools": span.emulate_tools,
    }


def _emit(span: TurnPhaseSpan, logger: logging.Logger | None, *, finish: bool) -> bool:
    global _emit_error_count
    if not span.enabled:
        return False
    try:
        target = _LOG if logger is None else logger
        if finish:
            target.info("turn_phase_span_finish %s", json.dumps(span.to_log_fields(), allow_nan=False))
        else:
            target.info("turn_phase_span_start %s", json.dumps(_start_fields(span), allow_nan=False))
    except Exception:
        with _EMIT_ERROR_LOCK:
            _emit_error_count += 1
        return False
    return True


def emit_span_start(span: TurnPhaseSpan, *, logger: logging.Logger | None = None) -> bool:
    return _emit(span, logger, finish=False)


def emit_span_finish(span: TurnPhaseSpan, *, logger: logging.Logger | None = None) -> bool:
    return _emit(span, logger, finish=True)


def span_emit_error_count() -> int:
    with _EMIT_ERROR_LOCK:
        return _emit_error_count


def reset_span_emit_error_count() -> None:
    global _emit_error_count
    with _EMIT_ERROR_LOCK:
        _emit_error_count = 0


@contextmanager
def phase_timer(clock: Callable[[], float] = time.monotonic) -> Iterator[Callable[[], float]]:
    """Возвращает функцию замера в мс; после выхода замер не меняется."""
    started = clock()
    ended: float | None = None

    def elapsed_ms() -> float:
        return ((clock() if ended is None else ended) - started) * 1000

    try:
        yield elapsed_ms
    finally:
        ended = clock()


def start_turn_span(
    request_id: str,
    model: str,
    action: str,
    emulate_tools: bool,
    *,
    env: Mapping[str, str] | None = None,
    dynamic: Mapping[str, object] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> TurnPhaseSpan:
    """Создаёт спан со снимком флага, не отправляя событие в журнал."""
    return TurnPhaseSpan(
        request_id, model, action, emulate_tools, is_turn_phase_span_enabled(env, dynamic), clock()
    )
