"""Честная 4-классовая таксономия HTTP 502 ошибок шага инструментов (OPEN-04 / CLM-10)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import re
from typing import Protocol

from core.log_redaction import redact_log_text
from core.tool_json_repair_policy import read_tool_parse_error_http502_message_enabled


class ToolTurnErrorKind(Enum):
    """Классы терминальных ошибок шага вызова инструментов."""

    NONE = "none"
    REPETITION_LOOP = "upstream_repetition_loop"
    LIMIT_EXCEEDED = "tool_call_limit_exceeded"
    PARSE_ERROR = "tool_call_parse_error"
    MALFORMED_JSON = "malformed_json"
    TRUNCATED_TOOL_CALL = "truncated_tool_call"
    STALLED_TOOL_CALL = "stalled_tool_call"
    UNAUTHORIZED_TOOL = "unauthorized_tool"


@dataclass(frozen=True, slots=True)
class ToolTurnErrorSpec:
    """Иммутабельная спецификация HTTP/SSE-ошибки шага инструментов."""

    kind: ToolTurnErrorKind
    message: str
    detail: str
    http_code: int = 502
    error_class: str = ""


class LimitErrorLike(Protocol):
    """Протокол лимитной ошибки для избежания циклического импорта."""

    limit_kind: str
    observed: int
    limit: int


_UNAUTHORIZED_RE = re.compile(
    r"\b(?:unauthorized_tool|unauthorized tool|disallowed tool|unknown tool)\b"
)
_STALLED_RE = re.compile(r"\b(?:stalled|stall_timeout|stalled_tool_call)\b")
_TRUNCATED_RE = re.compile(
    r"\b(?:unclosed tool_call|truncated|truncated_tool_call|eof)\b"
)
_REPETITION_LOOP_RE = re.compile(r"\bupstream_repetition_loop\b")
_EXPLICIT_COMPAT_RE = re.compile(r"\b(?:truncated_tool_call|malformed_json)\b")

# Правила классификации HTTP 502 по приоритету: regex-паттерн, класс ошибки и суффикс.
_TAXONOMY_RULES: tuple[tuple[re.Pattern[str], ToolTurnErrorKind, str], ...] = (
    (
        _UNAUTHORIZED_RE,
        ToolTurnErrorKind.UNAUTHORIZED_TOOL,
        "emitted an unauthorized tool call",
    ),
    (
        _STALLED_RE,
        ToolTurnErrorKind.STALLED_TOOL_CALL,
        "tool call stalled before completion",
    ),
    (
        _TRUNCATED_RE,
        ToolTurnErrorKind.TRUNCATED_TOOL_CALL,
        "emitted a truncated tool call",
    ),
)


def _sanitize_detail(
    error_text: str,
    redact_fn: Callable[[str], str] | None,
) -> str:
    """Санитайз детали без утечек секретов."""
    return (redact_log_text if redact_fn is None else redact_fn)(error_text)


def _error_prefix(error_text: str) -> str:
    """Возвращает префикс ошибки до raw= для защиты классификации от спуфинга."""
    return error_text.split(" raw=", 1)[0]


def _match_taxonomy_rule(error_text: str) -> tuple[ToolTurnErrorKind, str]:
    """Подбирает класс ошибки 502 и суффикс сообщения по regex-маркерам текста."""
    text = _error_prefix(error_text).lower()
    for pattern, kind, suffix in _TAXONOMY_RULES:
        if pattern.search(text):
            return kind, suffix
    return ToolTurnErrorKind.MALFORMED_JSON, "emitted a malformed tool call"


def classify_tool_turn_taxonomy(
    error_text: str,
    *,
    provider_label: str = "upstream",
    redact_fn: Callable[[str], str] | None = None,
) -> ToolTurnErrorSpec:
    """Строго отображает текст ошибки в один из 4 классов HTTP 502."""
    label = provider_label.strip() or "upstream"
    detail = _sanitize_detail(error_text, redact_fn)
    kind, suffix = _match_taxonomy_rule(error_text)
    return ToolTurnErrorSpec(
        kind,
        f"{label} {suffix}",
        detail,
        502,
        kind.value,
    )


def _resolve_compat_spec(
    tax: ToolTurnErrorSpec,
    error_text: str,
    label: str,
) -> ToolTurnErrorSpec:
    """Сохраняет 100% совместимость с legacy тестами для unclosed tool_call."""
    text = _error_prefix(error_text).lower()
    explicit = _EXPLICIT_COMPAT_RE.search(text) is not None
    if tax.kind in (
        ToolTurnErrorKind.STALLED_TOOL_CALL,
        ToolTurnErrorKind.UNAUTHORIZED_TOOL,
    ) or explicit:
        return tax
    return ToolTurnErrorSpec(
        ToolTurnErrorKind.PARSE_ERROR,
        f"{label} emitted a malformed tool call",
        tax.detail,
        502,
        error_class=tax.kind.value,
    )


def _classify_limit(
    limit_error: LimitErrorLike | None,
    detail: str,
) -> ToolTurnErrorSpec | None:
    """Обрабатывает превышение лимита, если оно присутствует."""
    if limit_error is None:
        return None
    msg = (
        f"tool call limit exceeded ({limit_error.limit_kind}): "
        f"observed {limit_error.observed}, limit {limit_error.limit}"
    )
    return ToolTurnErrorSpec(
        ToolTurnErrorKind.LIMIT_EXCEEDED,
        msg,
        detail,
        502,
        ToolTurnErrorKind.LIMIT_EXCEEDED.value,
    )


def _classify_loop(
    is_loop: bool,
    error_text: str,
    detail: str,
) -> ToolTurnErrorSpec | None:
    """Обрабатывает цикл повторений, если он обнаружен."""
    prefix = _error_prefix(error_text).lower()
    if not is_loop and (
        _UNAUTHORIZED_RE.search(prefix) is not None
        or _REPETITION_LOOP_RE.search(prefix) is None
    ):
        return None
    return ToolTurnErrorSpec(
        ToolTurnErrorKind.REPETITION_LOOP,
        "upstream repetition loop detected",
        detail,
        502,
        ToolTurnErrorKind.REPETITION_LOOP.value,
    )


def classify_tool_turn_error(
    error_text: str,
    *,
    is_repetition_loop: bool = False,
    limit_error: LimitErrorLike | None = None,
    provider_label: str = "upstream",
    redact_fn: Callable[[str], str] | None = None,
) -> ToolTurnErrorSpec:
    """Классифицирует ошибку шага инструментов с честной таксономией."""
    detail = _sanitize_detail(error_text, redact_fn)
    limit_spec = _classify_limit(limit_error, detail)
    if limit_spec is not None:
        return limit_spec
    loop_spec = _classify_loop(is_repetition_loop, error_text, detail)
    if loop_spec is not None:
        return loop_spec
    label = provider_label.strip() or "upstream"
    tax = classify_tool_turn_taxonomy(
        error_text,
        provider_label=provider_label,
        redact_fn=redact_fn,
    )
    return _resolve_compat_spec(tax, error_text, label)


def _is_malformed_parse_error(spec: ToolTurnErrorSpec) -> bool:
    """True только для синтаксически битого JSON/malformed parse error."""
    error_class = spec.error_class or spec.kind.value
    return (
        spec.kind in (ToolTurnErrorKind.PARSE_ERROR, ToolTurnErrorKind.MALFORMED_JSON)
        and error_class == ToolTurnErrorKind.MALFORMED_JSON.value
    )


def _format_error_message(
    spec: ToolTurnErrorSpec,
    *,
    include_http502_marker: bool,
) -> str:
    """Добавляет `(HTTP 502)` только для parse/malformed JSON при включённом флаге."""
    if not include_http502_marker or not _is_malformed_parse_error(spec):
        return spec.message
    if "(HTTP 502)" in spec.message:
        return spec.message
    return f"{spec.message} (HTTP 502)"


def build_tool_turn_error_body(
    error_text: str,
    *,
    is_repetition_loop: bool = False,
    limit_error: LimitErrorLike | None = None,
    provider_label: str = "upstream",
    redact_fn: Callable[[str], str] | None = None,
    include_http502_marker: bool | None = None,
) -> dict[str, object]:
    """Формирует тело ошибки OpenAI/SSE с честным разделением классов сбоя."""
    spec = classify_tool_turn_error(
        error_text,
        is_repetition_loop=is_repetition_loop,
        limit_error=limit_error,
        provider_label=provider_label,
        redact_fn=redact_fn,
    )
    use_marker = (
        read_tool_parse_error_http502_message_enabled()
        if include_http502_marker is None
        else include_http502_marker
    )
    return {
        "message": _format_error_message(spec, include_http502_marker=use_marker),
        "type": spec.kind.value,
        "code": spec.http_code,
        "detail": spec.detail,
        "error_class": spec.error_class or spec.kind.value,
    }
