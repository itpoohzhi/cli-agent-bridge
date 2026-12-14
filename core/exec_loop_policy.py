"""Чистые политики доступа, бюджета и результатов исполнения."""

# pyright: strict

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
import json
import math
from typing import Final

from core.exec_loop_tools_schema import (
    TOOL_APPLY_PATCH, TOOL_BASH, TOOL_WRITE_FILE, allowed_tool_names,
)
from core.exec_loop_types import ExecLoopContext, ExecLoopLimits

MUTATING_TOOLS: Final[frozenset[str]] = frozenset({TOOL_WRITE_FILE, TOOL_APPLY_PATCH, TOOL_BASH})
USAGE_KEYS: Final[tuple[str, ...]] = ("prompt_tokens", "completion_tokens", "total_tokens")


class PathAccessMode(StrEnum):
    """Режим доступа инструмента к файловому пути."""

    READ = "read"
    WRITE = "write"


def is_tool_allowed(name: str, ctx: ExecLoopContext) -> bool:
    """Проверить разрешение инструмента профилем запроса."""
    return name in allowed_tool_names(ctx.profile, unrestricted_coder=ctx.unrestricted_coder)


def allow_read_outside_cwd(ctx: ExecLoopContext) -> bool:
    """Разрешить чтение вне рабочего каталога только для unrestricted coder."""
    return ctx.profile == "coder" and ctx.unrestricted_coder


def is_mutating_tool(name: str) -> bool:
    """Определить возможность изменения состояния."""
    return name in MUTATING_TOOLS


def estimate_wire_tokens(request: Mapping[str, object]) -> int:
    """Оценить консервативный бюджет сериализованного запроса."""
    raw = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return max(1, math.ceil(len(raw) / 3))


def check_wire_budget(
    request: Mapping[str, object], limits: ExecLoopLimits,
) -> tuple[bool, int, int]:
    """Проверить вместимость запроса с резервами контекста и ответа."""
    estimated = estimate_wire_tokens(request)
    ceiling = max(1, int(limits.model_context_tokens * (1.0 - limits.safety_margin_ratio))
                  - limits.reserved_output_tokens)
    return estimated <= ceiling, estimated, ceiling


def truncate_tool_output(raw: bytes, max_bytes: int) -> tuple[str, bool]:
    """Ограничить UTF-8, сохраняя начало, конец и размер пропуска."""
    if max_bytes <= 0:
        return "", bool(raw)
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", errors="replace"), False
    budget = max_bytes
    marker = f"\n...[truncated {len(raw)} bytes]...\n"
    while budget >= 0:
        head_size = (budget + 1) // 2
        head = raw[:head_size].decode("utf-8", errors="ignore")
        tail = raw[len(raw) - budget // 2:].decode("utf-8", errors="ignore")
        omitted = len(raw) - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
        marker = f"\n...[truncated {omitted} bytes]...\n"
        text = head + marker + tail
        if len(text.encode("utf-8")) <= max_bytes:
            return text, True
        budget -= max(1, len(text.encode("utf-8")) - max_bytes)
    return marker.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore"), True


def resolve_effective_tool_timeout(
    requested_s: float | None, limits: ExecLoopLimits, remaining_budget_s: float,
) -> float:
    """Проверить конечные положительные интервалы и ограничить время хода."""
    requested = limits.tool_timeout_s if requested_s is None else requested_s
    if any(not math.isfinite(value) or value <= 0
           for value in (requested, limits.tool_timeout_s, remaining_budget_s)):
        raise ValueError("invalid_tool_timeout")
    return min(requested, limits.tool_timeout_s, max(1.0, remaining_budget_s))


def merge_usage(acc: Mapping[str, int], step: Mapping[str, int]) -> dict[str, int]:
    """Сложить корректные счётчики, восстанавливая отсутствующий итог."""
    result: dict[str, int] = dict.fromkeys(USAGE_KEYS, 0)
    for usage in (acc, step):
        clean = {key: value if type(value := usage.get(key, 0)) is int and value >= 0 else 0
                 for key in USAGE_KEYS}
        if "total_tokens" not in usage:
            clean["total_tokens"] = clean["prompt_tokens"] + clean["completion_tokens"]
        for key in USAGE_KEYS:
            result[key] += clean[key]
    return result


def validate_path_text(raw_path: str, *, allow_parent_traversal: bool) -> str | None:
    """Проверить текст пути на нулевые байты и допустимость выхода через '..'."""
    if "\x00" in raw_path:
        return "invalid_path"
    if not allow_parent_traversal and ".." in raw_path.replace("\\", "/").split("/"):
        return "path_outside_cwd"
    return None


def validate_lexical_subpath(raw_path: str) -> str | None:
    """Отклонить нулевые байты и лексический выход в родительский каталог."""
    return validate_path_text(raw_path, allow_parent_traversal=False)
