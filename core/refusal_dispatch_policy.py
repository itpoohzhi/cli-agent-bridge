"""Чистые правила диспетчеризации отказов маршрута (без I/O)."""

from __future__ import annotations

import json
from enum import Enum

from core.refusal_error_view import MAX_REFUSAL_ERROR_WIRE_BYTES
from core.refusal_policy import SQGateRefusal
from core.route_attempts import RouteRefusal
from core.sq_http_boundary import should_skip_route_cb

__all__ = [
    "AttemptErrorAction",
    "classify_attempt_error",
    "effective_recorded_refusal",
    "encode_sq_gate_refusal_wire",
    "is_sq_outcome_eligible",
    "unpack_sq_gate_refusal_message",
]


class AttemptErrorAction(Enum):
    """Действие диспетчера после ошибки попытки."""

    LOCAL_NEUTRAL = "local_neutral"
    UPSTREAM_REFUSAL = "upstream_refusal"
    OTHER_EXCEPTION = "other_exception"


def is_sq_outcome_eligible(error: object) -> bool:
    """Можно ли учитывать ошибку как SQ-исход маршрута."""
    if isinstance(error, SQGateRefusal):
        return False
    if getattr(error, "sq_outcome_eligible", True) is False:
        return False
    return not (isinstance(error, BaseException) and should_skip_route_cb(error))


def classify_attempt_error(error: BaseException) -> AttemptErrorAction:
    """Определить ветку обработки ошибки попытки."""
    if not is_sq_outcome_eligible(error):
        return AttemptErrorAction.LOCAL_NEUTRAL
    if isinstance(error, RouteRefusal):
        return AttemptErrorAction.UPSTREAM_REFUSAL
    return AttemptErrorAction.OTHER_EXCEPTION


def _utf8_safe(text: str) -> str:
    # Одиночные суррогаты заменяются, иначе кодирование в UTF-8 упадёт
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _dump_wire(message: str, error_code: str) -> bytes:
    # "code" строго первым: ограниченные сканеры читают только начало тела
    payload = {"error": {"code": error_code, "type": error_code, "message": message}}
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return text.encode("utf-8")


def encode_sq_gate_refusal_wire(
    message: str, error_code: str = "model_penalized"
) -> bytes:
    """Собрать компактный JSON отказа в пределах лимита wire-байт."""
    too_big = "error_code does not fit into the refusal wire limit"
    if len(error_code) > MAX_REFUSAL_ERROR_WIRE_BYTES:
        raise ValueError(too_big)
    code = _utf8_safe(error_code)
    best = _dump_wire("", code)
    if len(best) > MAX_REFUSAL_ERROR_WIRE_BYTES:
        raise ValueError(too_big)
    # Символ занимает минимум байт: префикс длиннее лимита не нужен
    text = _utf8_safe(message[:MAX_REFUSAL_ERROR_WIRE_BYTES])
    low, high = 1, len(text)
    # Бинарный поиск по символам не разрывает ни UTF-8, ни JSON-экранирование
    while low <= high:
        middle = (low + high) // 2
        candidate = _dump_wire(text[:middle], code)
        if len(candidate) <= MAX_REFUSAL_ERROR_WIRE_BYTES:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    return best


def unpack_sq_gate_refusal_message(body: bytes | bytearray | str) -> str:
    """Извлечь error.message; вход свыше лимита — префикс без разбора JSON."""
    if len(body) > MAX_REFUSAL_ERROR_WIRE_BYTES:
        head = body[:MAX_REFUSAL_ERROR_WIRE_BYTES]
        return head if isinstance(head, str) else head.decode("utf-8", errors="ignore")
    raw = body if isinstance(body, str) else body.decode("utf-8", errors="ignore")
    try:
        parsed: object = json.loads(raw)
    except (ValueError, RecursionError):
        return raw
    match parsed:
        case {"error": {"message": str(message)}}:
            return message
        case _:
            return raw


def effective_recorded_refusal(
    raw: BaseException, recorded: RouteRefusal | None
) -> BaseException:
    """Вернуть записанный отказ, если он есть, иначе исходную ошибку."""
    return recorded if recorded is not None else raw
