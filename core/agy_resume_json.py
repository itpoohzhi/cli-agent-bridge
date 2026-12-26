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
from core.agy_resume_json_snapshot import snapshot_exact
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


def exceeds_json_text_depth(raw: str, max_depth: int = RESUME_JSON_MAX_DEPTH) -> bool:
    """Проверяет глубину скобок JSON-текста до вызова json.loads."""
    depth, in_string, escaped = 0, False, False
    for ch in raw:
        if in_string:
            in_string, escaped = (True, False) if escaped else ((True, True) if ch == "\\" else (ch != '"', False))
        elif ch == '"':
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
    return cast("dict[str, object]", parsed) if type(parsed) is dict else None


def safe_dumps_json(
    payload: object,
    *,
    max_depth: int = RESUME_JSON_MAX_DEPTH,
    max_expanded_chars: int | None = None,
    max_shared_chars: int | None = None,
    default_str: bool = False,
) -> str | None:
    """Двухфазный снимок точных типов + проверка глубины/DAG + канонический JSON (enum/подклассы — None)."""
    if (max_expanded_chars is not None and max_expanded_chars < 1) or (max_shared_chars is not None and max_shared_chars < 0):
        return None
    try:
        snap = snapshot_exact(payload, max_depth, default_str)
        if exceeds_object_depth(snap, max_depth, max_expanded_chars=max_expanded_chars, max_shared_chars=max_shared_chars):
            return None
        return json.dumps(snap, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=None)
    except (TypeError, ValueError, RecursionError):
        return None


def safe_canonical_digest(messages: Sequence[object], scope: str = "") -> str | None:
    """Вычисляет canonical_digest по точному снимку (enum/подклассы — None)."""
    try:
        snap = snapshot_exact(messages, RESUME_JSON_MAX_DEPTH, False)
        if exceeds_object_depth(snap):
            return None
        return canonical_digest(cast("list[dict[str, object]]", snap), scope=scope)
    except (TypeError, ValueError, RecursionError, RuntimeError):
        return None
