"""Universal zero-I/O turn-admission and suppression posture guard."""

from __future__ import annotations

from collections.abc import Mapping
import os
from typing import Literal, cast

from core.stdio_resident.tool_pass import BridgeTurnConfig

SUPPRESS_CUSTOM_TOOL_POLICY_ENV: str = "BRIDGE_SUPPRESS_CUSTOM_TOOL_POLICY"
FSM_STRICT_EPOCH_ENV: str = "BRIDGE_FSM_STRICT_EPOCH"

_ALLOWED_SUPPRESSED_SANDBOX_POLICIES: frozenset[str] = frozenset({"read-only"})
_REQUIRED_SUPPRESSED_APPROVAL_POLICY: str = "never"
_FALSY_ENV_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})

_FORBIDDEN_ITEM_TYPES: frozenset[str] = frozenset({
    "custom_tool_call",
    "commandExecution",
    "mcpToolCall",
})
_ITEM_LIFECYCLE_METHODS: frozenset[str] = frozenset({
    "item/started",
    "item/completed",
})
_FORBIDDEN_METHOD_SEGMENTS: frozenset[str] = frozenset({
    "custom_tool_call",
    "exec",
    "commandexecution",
    "mcptoolcall",
})
_PASS_BOUNDARY_METHODS: frozenset[str] = frozenset({"thread/tokenUsage/updated"})


class SecurityPostureViolation(RuntimeError):
    """Fail-closed violation when a suppressed turn lacks strict sandbox/approval posture."""

    code: str = "SECURITY_POSTURE_VIOLATION"

    def __init__(
        self,
        message: str,
        *,
        code: str = "SECURITY_POSTURE_VIOLATION",
    ) -> None:
        super().__init__(message)
        self.code = code


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _read_bool_env(
    name: str,
    *,
    default: bool,
    env: Mapping[str, str] | None = None,
) -> bool:
    raw = _env_source(env).get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if not normalized:
        return default
    if normalized in _FALSY_ENV_VALUES:
        return False
    return True


def read_suppress_custom_tool_policy(
    env: Mapping[str, str] | None = None,
) -> Literal["strict", "legacy"]:
    """Read BRIDGE_SUPPRESS_CUSTOM_TOOL_POLICY with fail-closed default 'strict'."""
    raw = _env_source(env).get(SUPPRESS_CUSTOM_TOOL_POLICY_ENV, "").strip().lower()
    if raw == "legacy":
        return "legacy"
    return "strict"


def validate_suppressed_posture(
    *,
    suppress_tools: bool,
    sandbox_policy: str | None,
    approval_policy: str | None,
) -> None:
    """Fail-closed check that suppressed turns enforce read-only sandbox and 'never' approval."""
    if not suppress_tools:
        return
    sandbox = sandbox_policy.strip() if sandbox_policy is not None else ""
    if sandbox not in _ALLOWED_SUPPRESSED_SANDBOX_POLICIES:
        raise SecurityPostureViolation(
            "suppressed turn requires read-only sandbox_policy, "
            f"got {sandbox_policy!r}"
        )
    approval = approval_policy.strip().lower() if approval_policy is not None else ""
    if approval != _REQUIRED_SUPPRESSED_APPROVAL_POLICY:
        raise SecurityPostureViolation(
            "suppressed turn requires approval_policy='never', "
            f"got {approval_policy!r}"
        )


def _extract_item_type(params: Mapping[str, object] | None) -> str | None:
    if params is None:
        return None
    item = params.get("item")
    if not isinstance(item, Mapping):
        return None
    item_map = cast(Mapping[str, object], item)
    item_type = item_map.get("type")
    return item_type if isinstance(item_type, str) and item_type else None


def _is_forbidden_native_method(method: str) -> bool:
    lower = method.strip().lower()
    if not lower:
        return False
    segments = tuple(part for part in lower.replace(".", "/").split("/") if part)
    return any(
        seg in _FORBIDDEN_METHOD_SEGMENTS or seg.startswith("exec_")
        for seg in segments
    )


def is_forbidden_native_tool_event(
    method: str,
    params: Mapping[str, object] | None,
    *,
    suppress_tools: bool,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when a native tool/exec event violates strict tool suppression."""
    if not suppress_tools or read_suppress_custom_tool_policy(env) != "strict":
        return False
    norm_method = method.strip()
    if norm_method in _ITEM_LIFECYCLE_METHODS:
        item_type = _extract_item_type(params)
        return item_type in _FORBIDDEN_ITEM_TYPES
    return _is_forbidden_native_method(norm_method)


def should_emit_codex_cancel(
    interrupt_request_id: int | str | None,
    *,
    strict_epoch: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Guard idempotent CANCEL_TURN under BRIDGE_FSM_STRICT_EPOCH (F-FSM-I3)."""
    if strict_epoch is None:
        strict_epoch = _read_bool_env(FSM_STRICT_EPOCH_ENV, default=True, env=env)
    return not strict_epoch or interrupt_request_id is None


def _is_commentary_agent_message_completion(
    method: str,
    params: Mapping[str, object] | None,
) -> bool:
    if method != "item/completed" or not isinstance(params, Mapping):
        return False
    item = params.get("item")
    if not isinstance(item, Mapping):
        return False
    item_map = cast(Mapping[str, object], item)
    return (
        item_map.get("type") == "agentMessage"
        and item_map.get("phase") == "commentary"
    )


def is_pass_boundary_event(
    method: str,
    *,
    saw_delta_in_turn: bool,
    suppress_tools: bool,
    params: Mapping[str, object] | None = None,
) -> bool:
    """Return True when an activity frame marks a potential suppressed inter-pass boundary."""
    if not (suppress_tools and saw_delta_in_turn):
        return False
    norm_method = method.strip()
    return (
        norm_method in _PASS_BOUNDARY_METHODS
        or _is_commentary_agent_message_completion(norm_method, params)
    )


def pin_turn_ledger_config(
    env: Mapping[str, str] | None = None,
) -> BridgeTurnConfig:
    """Capture an immutable BridgeTurnConfig snapshot at turn admission."""
    return BridgeTurnConfig.from_env(env)


__all__ = [
    "FSM_STRICT_EPOCH_ENV",
    "SUPPRESS_CUSTOM_TOOL_POLICY_ENV",
    "SecurityPostureViolation",
    "is_forbidden_native_tool_event",
    "is_pass_boundary_event",
    "pin_turn_ledger_config",
    "read_suppress_custom_tool_policy",
    "should_emit_codex_cancel",
    "validate_suppressed_posture",
]
