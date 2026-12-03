"""Pure policy helpers for passthrough tool-call modes (T-11 / AD-010)."""

from __future__ import annotations

from typing import Any

from core.passthrough_response_text import (
    NormalizerModeSpec,
    ToolMode,
    ToollessTagPolicy,
)


def allows_prose_tags(spec: NormalizerModeSpec) -> bool:
    """Return True when tool-call/invoke tags are passed through as plain prose."""
    return (
        spec.mode in (ToolMode.FORBID, ToolMode.OFF)
        and spec.policy == ToollessTagPolicy.TEXT
    )


def strict_live_for_mode(spec: NormalizerModeSpec) -> bool:
    """Return True when live streaming must parse or reject tool-call tags."""
    return not allows_prose_tags(spec)


def reject_native_tool_calls(spec: NormalizerModeSpec) -> bool:
    """Return True when native upstream tool_calls payloads must be rejected."""
    return spec.mode == ToolMode.FORBID


def tool_policy_fingerprint(
    spec: NormalizerModeSpec,
    stream: bool = False,
    schema_count: int = 0,
    fail_class: str = "",
) -> dict[str, Any]:
    """Return a sanitized metadata-only fingerprint of the active tool policy."""
    return {
        "mode": str(spec.mode.value),
        "policy": str(spec.policy.value),
        "stream": bool(stream),
        "schema_count": int(schema_count),
        "fail_class": str(fail_class),
    }
