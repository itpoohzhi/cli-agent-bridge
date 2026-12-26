from __future__ import annotations

# Pure Zero-I/O граница безопасной JSON-сериализации и дайджестов для agy resume.
from collections.abc import Sequence
import json
from typing import cast

from core.agy_resume_json_depth import (
    RESUME_JSON_MAX_DEPTH,
    RESUME_JSON_MAX_SHARED_CHARS,
    exceeds_object_depth,
)
from core.session_continuity import canonical_digest

__all__ = (
    "RESUME_JSON_MAX_DEPTH",
    "RESUME_JSON_MAX_SHARED_CHARS",
    "exceeds_json_text_depth",
    "exceeds_object_depth",
    "safe_canonical_digest",
    "safe_dumps_json",
    "safe_loads_dict",
)


def _step_string_state(ch: str, escaped: bool) -> tuple[bool, bool]:
    """Обновляет состояние сканера внутри JSON-строки."""
    if escaped:
        return True, False
    if ch == "\\":
        return True, True
    return (ch != '"', False)


def exceeds_json_text_depth(raw: str, max_depth: int = RESUME_JSON_MAX_DEPTH) -> bool:
    """Проверяет глубину скобок JSON-текста до вызова json.loads."""
    depth = 0
    in_string = False
    escaped = False
    for ch in raw:
        if in_string:
            in_string, escaped = _step_string_state(ch, escaped)
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                return True
        elif ch in "}]":
            depth = max(0, depth - 1)
    return False


def safe_loads_dict(raw: str, *, max_depth: int = RESUME_JSON_MAX_DEPTH) -> dict[str, object] | None:
    """Безопасно парсит JSON-объект в dict с проверкой глубины."""
    if exceeds_json_text_depth(raw, max_depth):
        return None
    try:
        parsed: object = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else None


def safe_dumps_json(
    payload: object,
    *,
    max_depth: int = RESUME_JSON_MAX_DEPTH,
    max_expanded_chars: int | None = None,
    default_str: bool = False,
) -> str | None:
    """Безопасно сериализует объект в канонический JSON с проверкой глубины и размера."""
    if exceeds_object_depth(
        payload,
        max_depth,
        max_expanded_chars=max_expanded_chars,
        default_str=default_str,
    ):
        return None
    try:
        return json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str if default_str else None,
        )
    except (TypeError, ValueError, RecursionError):
        return None


def safe_canonical_digest(messages: Sequence[object], scope: str = "") -> str | None:
    """Вычисляет canonical_digest с защитой от глубины, циклов и раздувания DAG."""
    if exceeds_object_depth(messages):
        return None
    try:
        return canonical_digest(cast("list[dict[str, object]]", messages), scope=scope)
    except (TypeError, ValueError, RecursionError):
        return None
