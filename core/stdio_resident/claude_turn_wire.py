"""Zero-I/O wire helpers for Claude CLI turns (ADR-3).

Pure functions only: no logging, no filesystem, no clock, no randomness.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any, Final

from core.attachment_contract import AttachmentSet
from core.claude_effort import normalize_claude_cli_effort
from core.delivery_methods import has_attachments
from core.stdio_resident.claude_attachment_wire import (
    MAX_CACHE_BLOCKS as _DEFAULT_MAX_CACHE_BLOCKS,
    _cached_text_blocks,
    _clean_text_block,
    _encode_payload,
    encode_attachment_turn,
)

MULTIBLOCK_CACHE_ENV: Final[str] = "BRIDGE_CLAUDE_P_MULTIBLOCK_CACHE_ENABLED"
MAX_CACHE_BLOCKS_ENV: Final[str] = "BRIDGE_CLAUDE_P_MAX_CACHE_BLOCKS"
_FALSY: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})


def _max_cache_blocks(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    raw = env.get(MAX_CACHE_BLOCKS_ENV)
    if raw is None or not raw.strip():
        return _DEFAULT_MAX_CACHE_BLOCKS
    try:
        val = int(raw.strip())
    except ValueError:
        return _DEFAULT_MAX_CACHE_BLOCKS
    return val if 1 <= val <= _DEFAULT_MAX_CACHE_BLOCKS else _DEFAULT_MAX_CACHE_BLOCKS


def is_multiblock_cache_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Kill-switch BRIDGE_CLAUDE_P_MULTIBLOCK_CACHE_ENABLED (default True; 0/false/no/off -> False)."""
    env = os.environ if environ is None else environ
    raw = env.get(MULTIBLOCK_CACHE_ENV)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _FALSY


def sanitize_claude_content_blocks(
    blocks: object, *, environ: Mapping[str, str] | None = None
) -> list[dict[str, Any]] | None:
    """Проверить и скопировать text-блоки с 1..4 блоками cache_control=ephemeral."""
    if not isinstance(blocks, (list, tuple)) or not blocks:
        return None
    cached = _cached_text_blocks(blocks, _max_cache_blocks(environ))
    return [block.as_dict() for block in cached] if cached is not None else None


def _extract_system_blocks(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Passthrough-only: сохраняет system-текст и только явно заданный клиентом cache_control."""
    sys_blocks: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            sys_blocks.append({"type": "text", "text": content})
        elif isinstance(content, (list, tuple)):
            for part in content:
                block = _clean_text_block(part)
                if block is not None and block.text:
                    sys_blocks.append(block.as_dict())
    return sys_blocks


def _single_user_turn(
    messages: object,
) -> tuple[list[Mapping[str, Any]], Mapping[str, Any]] | None:
    if not isinstance(messages, (list, tuple)) or not messages:
        return None
    sys_msgs: list[Mapping[str, Any]] = []
    user: Mapping[str, Any] | None = None
    for item in messages:
        if not isinstance(item, Mapping):
            return None
        role = str(item.get("role") or "").strip().lower()
        if role in ("system", "developer"):
            sys_msgs.append(item)
        elif role == "user" and user is None:
            user = item
        else:
            return None
    return (sys_msgs, user) if user is not None else None


def extract_claude_content_blocks(
    messages: object,
    *,
    emulate_tools: bool = False,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, Any]] | None:
    """Извлечь multi-block content для single-turn claude-p запроса (passthrough cache_control, <= 4)."""
    if emulate_tools or not is_multiblock_cache_enabled(environ):
        return None
    turn = _single_user_turn(messages)
    if turn is None:
        return None
    sys_msgs, user = turn
    user_blocks = sanitize_claude_content_blocks(user.get("content"), environ=environ)
    if not user_blocks:
        return None
    combined = [*_extract_system_blocks(sys_msgs), *user_blocks]
    cc_total = sum(1 for b in combined if "cache_control" in b)
    if not (1 <= cc_total <= _max_cache_blocks(environ)):
        return None
    return combined


def attach_claude_content_blocks(
    protocol: str,
    data: Mapping[str, Any],
    envelope: Any,
    extra_turn_context: dict[str, Any],
) -> dict[str, Any]:
    """Подложить claude_content_blocks в extra_turn_context для single-turn claude-p."""
    if protocol != "claude-stream-json" or not is_multiblock_cache_enabled() or "claude_content_blocks" in extra_turn_context:
        return extra_turn_context
    raw_messages = data.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        from core.native_turn_context import get_current_native_payload

        native_payload = get_current_native_payload()
        raw_messages = native_payload.to_messages_list() if native_payload is not None else None
    blocks = extract_claude_content_blocks(raw_messages, emulate_tools=bool(getattr(envelope, "emulate_tools", False)))
    if blocks is not None:
        extra_turn_context["claude_content_blocks"] = blocks
    return extra_turn_context


def encode_user_turn(
    prompt: str, turn_context: Mapping[str, Any] | None = None
) -> bytes:
    """Encode one user turn, preserving multi-block cache_control when enabled."""
    attachment_set = turn_context.get("attachment_set") if turn_context else None
    if isinstance(attachment_set, AttachmentSet) and has_attachments(attachment_set):
        return encode_attachment_turn(prompt, attachment_set, turn_context)
    if turn_context and is_multiblock_cache_enabled():
        blocks = _cached_text_blocks(turn_context.get("claude_content_blocks"), _max_cache_blocks())
        if blocks is not None:
            return _encode_payload(blocks, turn_context)
    return _encode_payload(prompt, turn_context)


def build_claude_turn_options(
    base_options: Mapping[str, Any], envelope: Any
) -> dict[str, Any]:
    """Derive per-turn options from ``envelope`` without mutating inputs."""
    opts: dict[str, Any] = dict(base_options)
    review_profile = str(getattr(envelope, "review_profile", "") or "").strip()
    if review_profile:
        opts.setdefault("review_profile", review_profile)
    model = str(getattr(envelope, "model", "") or "").strip()
    if model:
        opts.setdefault("model", model)
    raw_effort = str(getattr(envelope, "effort", "") or "").strip()
    if raw_effort and raw_effort.lower() != "default":
        opts.setdefault(
            "effort",
            normalize_claude_cli_effort(raw_effort, model or "claude-sonnet-5-5"),
        )
    opts.setdefault("include_partial_messages", True)
    emulate = bool(getattr(envelope, "emulate_tools", False))
    opts.setdefault("emulate_tools", emulate)
    slot_profile = str(getattr(envelope, "slot_profile", "") or "").strip()
    if slot_profile == "tools-suppressed":
        opts.setdefault("suppress_builtin_tools", True)
    elif slot_profile in ("default", "emulate-unsuppressed"):
        opts.setdefault("suppress_builtin_tools", False)
    return opts
