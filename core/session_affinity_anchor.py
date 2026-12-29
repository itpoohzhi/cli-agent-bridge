"""System-prefix якорь диалога для одноходовых запросов с общим system-промптом.

Флаг BRIDGE_SESSION_AFFINITY_SYSTEM_ANCHOR_ENABLED (default OFF) позволяет
одноходовым запросам с длинным общим system/developer-промптом получать один
и тот же детерминированный x-opencode-session (KV-cache routing), не включая
первое user-сообщение в якорь. Scope-изоляция (namespace/model/user/ключи)
остаётся в core.session_affinity._scope().
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from core.runtime_env import flag_enabled

FLAG_SYSTEM_ANCHOR = "BRIDGE_SESSION_AFFINITY_SYSTEM_ANCHOR_ENABLED"
MIN_SYSTEM_ANCHOR_CHARS = 1024
_SYS_ROLES = ("system", "developer")


def is_system_anchor_enabled() -> bool:
    """Состояние kill-switch системного якоря (по умолчанию False)."""
    return flag_enabled(FLAG_SYSTEM_ANCHOR)


def _anchor_chars(
    top_level: Sequence[dict[str, Any]],
    sys_messages: Sequence[Any],
    field_fn: Callable[[Any, str], Any],
    content_text_fn: Callable[[Any], str | None],
) -> int:
    total = sum(len(str(item.get("content") or "")) for item in top_level)
    for message in sys_messages:
        text = content_text_fn(field_fn(message, "content"))
        total += len(text) if text is not None else 0
    return total


def _use_system_anchor(
    top_level: Sequence[dict[str, Any]],
    sys_messages: Sequence[Any],
    non_sys_count: int,
    anchor: Sequence[dict[str, Any]],
    field_fn: Callable[[Any, str], Any],
    content_text_fn: Callable[[Any], str | None],
    min_chars: int,
) -> bool:
    if not (is_system_anchor_enabled() and non_sys_count == 1 and anchor):
        return False
    return _anchor_chars(top_level, sys_messages, field_fn, content_text_fn) >= min_chars


def _append_user_fallback(
    anchor: list[dict[str, Any]],
    messages: Sequence[Any],
    field_fn: Callable[[Any, str], Any],
    msg_identity_fn: Callable[[Any], dict[str, Any]],
) -> None:
    user_msg = next((m for m in messages if field_fn(m, "role") == "user"), None)
    if user_msg is not None:
        anchor.append(msg_identity_fn(user_msg))
    if not anchor:
        anchor.append(msg_identity_fn(messages[0]))


def messages_dialog_anchor(
    messages: Sequence[Any],
    top_level: Sequence[dict[str, Any]],
    input_identity: list[dict[str, Any]] | None,
    field_fn: Callable[[Any, str], Any],
    msg_identity_fn: Callable[[Any], dict[str, Any]],
    content_text_fn: Callable[[Any], str | None],
    *,
    min_chars: int = MIN_SYSTEM_ANCHOR_CHARS,
) -> list[dict[str, Any]]:
    """Диалоговый якорь по messages; legacy-поведение при выключенном флаге."""
    dialog_anchor = list(top_level)
    if input_identity is not None:
        dialog_anchor.extend(input_identity)
    sys_messages = [m for m in messages if field_fn(m, "role") in _SYS_ROLES]
    dialog_anchor.extend(msg_identity_fn(m) for m in sys_messages)
    non_sys = [m for m in messages if field_fn(m, "role") not in _SYS_ROLES]
    if _use_system_anchor(
        top_level, sys_messages, len(non_sys), dialog_anchor, field_fn, content_text_fn, min_chars
    ):
        return dialog_anchor
    _append_user_fallback(dialog_anchor, messages, field_fn, msg_identity_fn)
    return dialog_anchor


def _plain_text(value: Any) -> str:
    """Извлекает текст из строки, блока или списка блоков content."""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for key in ("text", "content", "value"):
            text = _plain_text(value.get(key))
            if text:
                return text
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(text for text in map(_plain_text, value) if text)
    return ""


def _is_system_item(item: Any) -> bool:
    """Проверяет, что элемент input несёт системную роль."""
    if not isinstance(item, Mapping):
        return False
    role = item.get("role")
    return isinstance(role, str) and role in _SYS_ROLES


def _is_first_user_input(item: Any) -> bool:
    """Проверяет, что единственный несистемный элемент input — первый user-ввод."""
    if isinstance(item, str):
        return True
    if not isinstance(item, Mapping):
        return False
    role = item.get("role")
    item_type = item.get("type")
    return role == "user" or (
        role is None and isinstance(item_type, str) and item_type.startswith("input_")
    )


def input_dialog_anchor(
    data: Mapping[str, Any],
    *,
    min_chars: int = MIN_SYSTEM_ANCHOR_CHARS,
    system_anchor_enabled: bool | None = None,
) -> list[dict[str, Any]] | None:
    """Системный якорь для Responses ``input`` с одним несистемным элементом.

    Возвращает только системные части (без первого user) либо ``None``,
    если якорь неприменим и нужна прежняя идентичность input.
    """
    enabled = (
        is_system_anchor_enabled()
        if system_anchor_enabled is None
        else system_anchor_enabled
    )
    if not enabled or "input" not in data:
        return None
    value = data["input"]
    if not isinstance(value, (str, Mapping, list, tuple)):
        return None
    items: list[Any] = list(value) if isinstance(value, (list, tuple)) else [value]
    system_items = [item for item in items if _is_system_item(item)]
    if len(items) - len(system_items) != 1:
        return None
    non_sys = [item for item in items if not _is_system_item(item)]
    if not _is_first_user_input(non_sys[0]):
        return None
    sources: list[tuple[str, Any]] = [
        (key, data.get(key)) for key in ("system", "instructions")
    ]
    sources.extend((str(item["role"]), item.get("content")) for item in system_items)
    texts = [(role, _plain_text(raw)) for role, raw in sources]
    texts = [(role, text) for role, text in texts if text]
    if not texts or sum(len(text) for _, text in texts) < min_chars:
        return None
    return [{"role": r, "type": "instruction", "content": t} for r, t in texts]
