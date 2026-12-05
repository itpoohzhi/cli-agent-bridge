"""Zero-I/O wire helpers for Claude CLI turns (ADR-3).

Pure functions only: no logging, no filesystem, no clock, no randomness.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final

from core.claude_effort import normalize_claude_cli_effort

_WIRE_TURN_KEYS: Final[frozenset[str]] = frozenset({"session_id"})


def encode_user_turn(
    prompt: str, turn_context: Mapping[str, Any] | None = None
) -> bytes:
    """Encode one user turn, copying only whitelisted string context keys."""
    payload: dict[str, Any] = {
        "type": "user",
        "message": {"role": "user", "content": prompt},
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
