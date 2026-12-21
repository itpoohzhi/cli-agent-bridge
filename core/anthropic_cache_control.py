"""Anthropic `cache_control` breakpoints для OpenAI-формата (opencode-go-claude).

OpenCode Go сам ставит единственный breakpoint в конец последнего сообщения: 0% cache hits
и 1.25x штраф записи кэша на каждом ходу. Модуль ставит до двух `{"type": "ephemeral"}`:
на system/developer-префикс и на префикс multi-turn истории. Чистая функция: входной payload
не мутируется; клиентский `cache_control` уважается (идемпотентность).
Opt-in (AD-007): `token_aware` — порог в токенах по модели; `per_block_idempotent` — остаток бюджета.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any, Final

from core.anthropic_cache_tokens import content_tokens, min_cache_tokens
from core.prompt_cache_policy import (
    get_breakpoint_limits,
    is_claude_family,
    resolve_rollout_mode,
)
from core.runtime_env import DynamicFlagSource

FLAG_ANTHROPIC_CACHE_CONTROL: Final[str] = "BRIDGE_ANTHROPIC_CACHE_CONTROL_ENABLED"
FLAG_ANTHROPIC_CACHE_TOKEN_AWARE: Final[str] = "BRIDGE_ANTHROPIC_CACHE_TOKEN_AWARE_ENABLED"
_FLAG: Final[DynamicFlagSource] = DynamicFlagSource(FLAG_ANTHROPIC_CACHE_CONTROL, default=False)
_TOKEN_FLAG: Final[DynamicFlagSource] = DynamicFlagSource(FLAG_ANTHROPIC_CACHE_TOKEN_AWARE, default=False)
STRATEGY_ANTHROPIC_EPHEMERAL = "anthropic_ephemeral"
STRATEGY_STRIP_CLIENT = "strip_client"
_SYSTEM_ROLES = ("system", "developer")
_SCAN_KEYS = ("messages", "tools", "system")
_Gate = Callable[[list[Any]], bool]


def is_anthropic_cache_control_enabled() -> bool:
    """Состояние флага (дефолт `false`: payload побайтно совпадает с прежним поведением)."""
    return _FLAG.enabled(fallback=False)


def is_token_aware_enabled() -> bool:
    """Флаг token-aware порога (дефолт `false`: порог в символах, как раньше)."""
    return _TOKEN_FLAG.enabled(fallback=False)


def _ephemeral() -> dict[str, str]:
    return {"type": "ephemeral"}


def _count_cache_control(node: Any) -> int:
    """Рекурсивный подсчёт клиентского `cache_control` в messages/tools/system."""
    if isinstance(node, Mapping):
        return int("cache_control" in node) + sum(_count_cache_control(v) for v in node.values())
    if isinstance(node, list):
        return sum(_count_cache_control(item) for item in node)
    return 0


def _is_text_block(block: Any) -> bool:
    return (
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and bool(block.get("text"))
    )


def _text_len(content: Any) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(b["text"]) for b in content if _is_text_block(b))
    return 0


def _content(message: Any) -> Any:
    return message.get("content") if isinstance(message, dict) else None


def _mark(message: dict[str, Any]) -> bool:
    """Breakpoint на последний непустой текст сообщения; `False` — текста нет (tool-call/image-only)."""
    content = message.get("content")
    if isinstance(content, str) and content:
        message["content"] = [{"type": "text", "text": content, "cache_control": _ephemeral()}]
        return True
    if isinstance(content, list):
        for block in reversed(content):
            if _is_text_block(block):
                block["cache_control"] = _ephemeral()
                return True
    return False


def _role_indices(messages: list[Any], *, system: bool) -> list[int]:
    return [
        i
        for i, m in enumerate(messages)
        if isinstance(m, dict) and (m.get("role") in _SYSTEM_ROLES) == system
    ]


def _make_gate(model: Any, min_chars: int, token_aware: bool | None) -> _Gate:
    """Порог: токены (opt-in, известная модель) или символы (дефолт / неизвестная модель)."""
    on = is_token_aware_enabled() if token_aware is None else token_aware
    floor = min_cache_tokens(model) if on else None
    if floor is None:
        return lambda contents: sum(_text_len(c) for c in contents) >= min_chars
    limit: int = floor
    return lambda contents: sum(content_tokens(c) for c in contents) >= limit


def _mark_system(messages: list[Any], gate: _Gate, per_block: bool) -> bool:
    """Breakpoint 1: последнее непустое system/developer сообщение, если суммарный текст >= порога."""
    idxs = _role_indices(messages, system=True)
    if per_block and any(_count_cache_control(messages[i]) for i in idxs):
        return False
    if not gate([_content(messages[i]) for i in idxs]):
        return False
    return any(_mark(messages[i]) for i in reversed(idxs))


def _mark_history(messages: list[Any], gate: _Gate, per_block: bool) -> bool:
    """Breakpoint 2: префикс multi-turn истории (>= 3 не-system сообщений) до `non_sys[-2]` включительно."""
    idxs = _role_indices(messages, system=False)
    if len(idxs) < 3:
        return False
    if per_block and any(_count_cache_control(messages[i]) for i in idxs[:-1]):
        return False
    stop = idxs[-2]
    if not gate([_content(messages[i]) for i in range(stop + 1)]):
        return False
    return any(_mark(messages[i]) for i in reversed(idxs[:-1]))


def _remaining_budget(payload: Mapping[str, Any], per_block: bool, cap: int) -> int:
    """Сколько breakpoints можно поставить: per-block — `max(0, cap - existing)`, иначе всё или ничего."""
    existing = sum(_count_cache_control(payload.get(key)) for key in _SCAN_KEYS)
    if per_block:
        return max(0, cap - existing)
    return 0 if existing else cap


def _mark_all(messages: list[Any], gate: _Gate, budget: int, per_block: bool) -> None:
    """System-breakpoint, затем history-breakpoint — пока не исчерпан бюджет."""
    for mark in (_mark_system, _mark_history):
        if budget <= 0:
            break
        budget -= int(mark(messages, gate, per_block))


def _is_rollout_allowed(model: Any) -> bool:
    """Проверить rollout-режим SSOT и принадлежность модели к семейству Claude."""
    mode = resolve_rollout_mode()
    if mode in {"off", "shadow"}:
        return False
    return is_claude_family(model)


def inject_anthropic_cache_control(
    payload: Mapping[str, Any],
    *,
    min_chars: int | None = None,
    token_aware: bool | None = None,
    per_block_idempotent: bool = False,
) -> dict[str, Any]:
    """Breakpoints из SSOT-лимита; при off/shadow/не-Claude или клиентском `cache_control` — без изменений."""
    if not _is_rollout_allowed(payload.get("model")):
        return dict(payload)
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return dict(payload)
    limits = get_breakpoint_limits()
    cap = limits["max_breakpoints_legacy_cap"]
    budget = _remaining_budget(payload, per_block_idempotent, cap)
    if budget <= 0:
        return dict(payload)
    threshold = limits["min_chars_direct_default"] if min_chars is None else min_chars
    out = copy.deepcopy(dict(payload))
    gate = _make_gate(payload.get("model"), threshold, token_aware)
    _mark_all(out["messages"], gate, budget, per_block_idempotent)
    return out


def strip_cache_control(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Копия payload без клиентских меток `cache_control` в позициях маркеров кэша.

    Метки снимаются с записей `tools[]`, блоков `system[]` и `messages[].content[]`
    (включая вложенные блоки `tool_result.content[]`). Одноимённые ключи внутри схем
    инструментов и пользовательских данных не тронуты.
    """
    out = copy.deepcopy(dict(payload))
    _strip_block_marks(out.get("system"))
    tools = out.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict):
                tool.pop("cache_control", None)
    messages = out.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict):
                _strip_block_marks(message.get("content"))
    return out


def _strip_block_marks(blocks: Any) -> None:
    if not isinstance(blocks, list):
        return
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block.pop("cache_control", None)
        if block.get("type") != "tool_result":
            continue
        inner = block.get("content")
        if isinstance(inner, list):
            for item in inner:
                if isinstance(item, dict) and isinstance(item.get("type"), str):
                    item.pop("cache_control", None)
