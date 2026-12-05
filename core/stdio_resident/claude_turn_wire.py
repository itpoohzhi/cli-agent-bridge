"""Zero-I/O wire helpers for Claude CLI turns (ADR-3).

Pure functions only: no logging, no filesystem, no clock, no randomness.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import Any, Final

from core.claude_effort import normalize_claude_cli_effort

_WIRE_TURN_KEYS: Final[frozenset[str]] = frozenset({"session_id"})
MULTIBLOCK_CACHE_ENV: Final[str] = "BRIDGE_CLAUDE_P_MULTIBLOCK_CACHE_ENABLED"
MAX_CACHE_BLOCKS_ENV: Final[str] = "BRIDGE_CLAUDE_P_MAX_CACHE_BLOCKS"
_DEFAULT_MAX_CACHE_BLOCKS: Final[int] = 4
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


def _sanitize_cache_control(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    if raw.get("type") != "ephemeral":
        return None
    out: dict[str, Any] = {"type": "ephemeral"}
    ttl = raw.get("ttl")
    if isinstance(ttl, str) and ttl.strip():
        out["ttl"] = ttl.strip()
    return out


def sanitize_claude_content_blocks(
    blocks: object, *, environ: Mapping[str, str] | None = None
) -> list[dict[str, Any]] | None:
    """Проверить и скопировать text-блоки с 1..4 блоками cache_control=ephemeral."""
    if not isinstance(blocks, (list, tuple)) or not blocks:
        return None
    out: list[dict[str, Any]] = []
    cc_count = 0
    for item in blocks:
        if not isinstance(item, Mapping):
            return None
        if item.get("type") != "text":
            return None
        text = item.get("text")
        if not isinstance(text, str):
            return None
        if not text:
            continue
        clean: dict[str, Any] = {"type": "text", "text": text}
        cc = _sanitize_cache_control(item.get("cache_control"))
        if cc is not None:
            clean["cache_control"] = cc
            cc_count += 1
        out.append(clean)
    return out if (out and 1 <= cc_count <= _max_cache_blocks(environ)) else None


def _extract_system_blocks(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Passthrough-only: сохраняет system-текст и только явно заданный клиентом cache_control."""
    sys_blocks: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            sys_blocks.append({"type": "text", "text": content})
        elif isinstance(content, (list, tuple)):
            for part in content:
                if isinstance(part, Mapping) and part.get("type") == "text" and isinstance(part.get("text"), str) and part["text"]:
                    block: dict[str, Any] = {"type": "text", "text": part["text"]}
                    cc = _sanitize_cache_control(part.get("cache_control"))
                    if cc is not None:
                        block["cache_control"] = cc
                    sys_blocks.append(block)
    return sys_blocks


def extract_claude_content_blocks(
    messages: object,
    *,
    emulate_tools: bool = False,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, Any]] | None:
    """Извлечь multi-block content для single-turn claude-p запроса (passthrough cache_control, <= 4)."""
    if emulate_tools or not is_multiblock_cache_enabled(environ):
        return None
    if not isinstance(messages, (list, tuple)) or not messages:
        return None
    sys_msgs: list[Mapping[str, Any]] = []
    non_sys: list[Mapping[str, Any]] = []
    for item in messages:
        if not isinstance(item, Mapping):
            return None
        role = str(item.get("role") or "").strip().lower()
        if role in ("system", "developer"):
            sys_msgs.append(item)
        else:
            non_sys.append(item)
    if len(non_sys) != 1 or str(non_sys[0].get("role") or "").strip().lower() != "user":
        return None
    user_blocks = sanitize_claude_content_blocks(non_sys[0].get("content"), environ=environ)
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
    content: Any = prompt
    if turn_context and is_multiblock_cache_enabled():
        blocks = sanitize_claude_content_blocks(turn_context.get("claude_content_blocks"))
        if blocks is not None:
            content = blocks
    payload: dict[str, Any] = {
        "type": "user",
        "message": {"role": "user", "content": content},
    }
    if turn_context:
        for key in _WIRE_TURN_KEYS:
            val = turn_context.get(key)
            if isinstance(val, str) and bool(val):
                payload[key] = val
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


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
