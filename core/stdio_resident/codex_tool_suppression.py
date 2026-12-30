"""Профиль подавления встроенных инструментов Codex для CLI и thread/start."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final, cast

from core.codex_zero_canon_slim import resolve_disabled_features
from core.stdio_resident.codex_commentary_policy import resolve_developer_instructions
from core.stdio_resident.sampling_guard import SecurityPostureViolation, validate_suppressed_posture
from core.stdio_resident.tool_turn_outcome import use_legacy_suppression_policy
from core.stdio_resident.types import SLOT_PROFILE_TOOLS_SUPPRESSED
from core.subbridge_zero_canon import is_zero_canon_profile

_LEGACY_DISABLED_FEATURES: Final[tuple[str, ...]] = (
    "code_mode", "code_mode_only", "multi_agent_v2", "standalone_web_search",
)
EXTRA_DISABLED_FEATURES: Final[tuple[str, ...]] = (
    "code_mode",
    "code_mode_host",
    "code_mode_only",
    "multi_agent_v2",
    "standalone_web_search",
    "unified_exec",
    "unified_exec_tty",
    "exec_permission_approvals",
    "write_stdin_approval",
)
SUPPRESSION_DISABLED_TOOLS: Final[tuple[str, ...]] = (
    "update_plan", "experimental_request_user_input",
)
SUPPRESSION_SLIM_CONFIG: Final[Mapping[str, bool]] = MappingProxyType({
    "include_permissions_instructions": False,
    "include_apps_instructions": False,
    "include_collaboration_mode_instructions": False,
    "include_environment_context": False,
    "include_environment_context_time": False,
})
# Tag-free directives (contract: test_protocol_prompt_echo_safety.py).
SUPPRESSION_BASE_INSTRUCTIONS: Final[str] = (
    "You are an assistant connected to an external client that executes tools on your behalf. "
    "You do NOT have built-in local tools; when the prompt declares external tools, follow the "
    "Tool calling protocol in the prompt and emit calls directly as plain text in your assistant reply."
)
SUPPRESSION_DEVELOPER_INSTRUCTIONS: Final[str] = (
    "Built-in host and sandbox tools are intentionally disabled in this session. "
    "When the prompt declares external client tools (including read, search, command, edit, and write tools), "
    "those external tools ARE enabled and executed by the caller whenever you output a plain-text tool_call XML element."
)

_POSTURE_KEYS: Final = frozenset({
    "approval_policy", "approvalPolicy", "ask_for_approval", "sandbox",
    "sandbox_mode", "sandboxMode", "sandbox_policy", "sandboxPolicy", "sandbox_workspace_write",
})
_POSTURE_FLAGS: Final = frozenset({
    "--approval-policy", "--ask-for-approval", "--sandbox", "--full-auto",
    "--dangerously-bypass-approvals-and-sandbox", "--yolo",
})


def resolve_suppression_developer_instructions(env: Mapping[str, str] | None = None) -> str:
    return resolve_developer_instructions(SUPPRESSION_DEVELOPER_INSTRUCTIONS, env)


def _native_mcp_host_enabled(env: Mapping[str, str] | None, native_mcp_enabled: bool | None) -> bool:
    if native_mcp_enabled is not None:
        return native_mcp_enabled
    from core.stdio_resident.codex_mcp_wire import read_native_mcp_flag

    return read_native_mcp_flag(env)


def disabled_suppression_features(env: Mapping[str, str] | None = None, *,
                                  native_mcp_enabled: bool | None = None) -> tuple[str, ...]:
    extra = _LEGACY_DISABLED_FEATURES if use_legacy_suppression_policy(env) else EXTRA_DISABLED_FEATURES
    disabled = dict.fromkeys((*resolve_disabled_features(env), *extra))
    if _native_mcp_host_enabled(env, native_mcp_enabled):
        disabled.pop("code_mode_host", None)
    return tuple(disabled)


def build_codex_suppression_config(env: Mapping[str, str] | None = None, *,
                                   native_mcp_enabled: bool | None = None) -> dict[str, object]:
    """Создаёт независимую конфигурацию для каждого потока."""
    host = _native_mcp_host_enabled(env, native_mcp_enabled)
    features = {name: False for name in disabled_suppression_features(env, native_mcp_enabled=host)}
    if host:
        features["code_mode_host"] = True
    return {
        **SUPPRESSION_SLIM_CONFIG,
        "features": features,
        "agents": {"enabled": False},
        "web_search": "disabled",
        "tools": {name: {"enabled": False} for name in SUPPRESSION_DISABLED_TOOLS},
    }


def build_codex_suppression_cli_args(env: Mapping[str, str] | None = None, *,
                                     native_mcp_enabled: bool | None = None) -> list[str]:
    host = _native_mcp_host_enabled(env, native_mcp_enabled)
    args: list[str] = []
    for key, val in SUPPRESSION_SLIM_CONFIG.items():
        args.extend(("-c", f"{key}={'true' if val else 'false'}"))
    for name in disabled_suppression_features(env, native_mcp_enabled=host):
        args.extend(("-c", f"features.{name}=false"))
    if host:
        args.extend(("-c", "features.code_mode_host=true"))
    args.extend(("-c", "agents.enabled=false", "-c", 'web_search="disabled"'))
    for name in SUPPRESSION_DISABLED_TOOLS:
        args.extend(("-c", f"tools.{name}.enabled=false"))
    return args


def should_suppress_codex_envelope(options: Mapping[str, Any], envelope: Any) -> bool:
    """Учитывает явное отключение и оставляет Zero-Canon собственный профиль."""
    if options.get("suppress_builtin_tools") is False:
        return False
    if getattr(envelope, "zero_canon", False):
        return False
    if is_zero_canon_profile(str(getattr(envelope, "review_profile", "") or "")):
        return False
    if getattr(envelope, "slot_profile", "") != SLOT_PROFILE_TOOLS_SUPPRESSED:
        return False
    identity = getattr(envelope, "identity", None)
    return not getattr(identity, "zero_canon", False)


def _validate_turn_posture(options: Mapping[str, Any], args: Sequence[object]) -> None:
    sandbox: object = options.get("sandbox_mode", "read-only")
    approval: object = options.get("approval_policy", "never")
    if not isinstance(sandbox, str) or not isinstance(approval, str):
        raise SecurityPostureViolation("Invalid sandbox or approval policy")
    validate_suppressed_posture(suppress_tools=True, sandbox_policy=sandbox, approval_policy=approval)
    if sandbox != "read-only" or approval != "never":
        raise SecurityPostureViolation("Sandbox or approval override on a suppressed turn")
    if (_POSTURE_KEYS - {"sandbox_mode", "approval_policy"}).intersection(options):
        raise SecurityPostureViolation("Ambiguous sandbox or approval options")
    config: object = options.get("config")
    if isinstance(config, Mapping) and any(key in config for key in _POSTURE_KEYS):
        raise SecurityPostureViolation("Sandbox or approval override in config")
    for arg in args:
        if not isinstance(arg, str):
            continue
        flag = arg.partition("=")[0]
        if flag in _POSTURE_FLAGS or (not arg.startswith("--") and arg.startswith(("-a", "-s"))):
            raise SecurityPostureViolation("Sandbox or approval override in CLI arguments")
        setting = arg.removeprefix("--config=").removeprefix("-c").lstrip("= ")
        key = setting.partition("=")[0].partition(".")[0].strip(" \"'")
        if key in _POSTURE_KEYS:
            raise SecurityPostureViolation("Sandbox or approval override in CLI config")


def build_codex_turn_options(base_options: Mapping[str, Any], envelope: Any) -> Mapping[str, Any]:
    options = dict(base_options)
    if should_suppress_codex_envelope(base_options, envelope):
        raw_args: object = base_options.get("cli_args")
        args = list(cast(Sequence[object], raw_args)) if isinstance(raw_args, (list, tuple)) else []
        _validate_turn_posture(base_options, args)
        args.extend(build_codex_suppression_cli_args(
            env=base_options["env"] if isinstance(base_options.get("env"), Mapping) else None
        ))
        options["cli_args"] = args
    return options
