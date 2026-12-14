"""Трансляция серверного плана в изолированный Claude CLI wire."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final, TypeGuard, cast

from core.claude_zero_canon import (
    CLAUDE_PRESERVED_CA_FILES,
    CLAUDE_PROFILES,
    build_claude_zero_canon_env,
    filter_claude_settings,
    filter_claude_state,
    serialize_claude_json,
)
from core.exec_profile_types import ExecPlan
from core.stdio_resident.claude_std_isolation import apply_claude_std_isolation
from core.stdio_resident.claude_turn_wire import build_claude_turn_options
from core.zero_canon_fs import (
    ensure_private_dir,
    read_regular_file_nofollow,
    sanitize_zero_canon_env,
    write_atomic_0600,
    write_atomic_text_0600,
)

_CONFLICT_FLAGS: Final = frozenset((
    "--tools", "--allowedTools", "--disallowedTools", "--permission-mode",
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--add-dir", "--mcp-config", "--strict-mcp-config", "--plugin-dir", "--settings",
    "--setting-sources", "-c", "-r", "--continue", "--resume", "--bare",
))
_MANAGED: Final = frozenset((
    "print", "input_format", "output_format", "suppress_builtin_tools", "emulate_tools",
    "strict_mcp_config", "disable_slash_commands", "review_profile", "disable_user_settings",
    "exec_plan", "exec_lease", "exec_service", "protocol", "step_dedup",
    "max_tokens", "zero_canon", "ephemeral", "slot_profile",
))
_EXEC_OPTIONS: Final = frozenset(("model", "effort", "include_partial_messages", "verbose", *_MANAGED))
_EXEC_BASE_FLAGS: Final = frozenset((
    "--model", "--effort", "--include-partial-messages", "--verbose", "--print", "-p",
    "--input-format", "--output-format",
))


def is_claude_server_exec(plan: object) -> TypeGuard[ExecPlan]:
    """Принимает только внутренний DTO серверного исполнения."""
    return isinstance(plan, ExecPlan) and plan.execution_mode == "server"


def build_claude_exec_turn_options(
    base_options: Mapping[str, Any],
    envelope: Any,
) -> dict[str, Any]:
    """Сохраняет прежние options для Standard и Zero-Canon."""
    opts = build_claude_turn_options(base_options, envelope)
    plan: object = getattr(envelope, "exec_plan", None)
    if is_claude_server_exec(plan):
        opts["exec_plan"] = plan
        opts["suppress_builtin_tools"] = False
    return opts


def _normalize(name: str) -> str:
    return name.removeprefix("--").replace("-", "_")


def _exec_flags(base_argv: list[str], options: Mapping[str, Any], plan: ExecPlan) -> list[str]:
    """Запрещает переопределение управляемых прав и неизвестные options."""
    if any(token.startswith("-") and token.split("=", 1)[0] not in _EXEC_BASE_FLAGS for token in base_argv):
        raise ValueError("conflicting_claude_exec_flags")
    forbidden = frozenset(_normalize(flag) for flag in _CONFLICT_FLAGS)
    if any(_normalize(key) in forbidden or _normalize(key) not in _EXEC_OPTIONS for key in options):
        raise ValueError("conflicting_claude_exec_options")
    if plan.effective_profile == "ro":
        return [
            "--tools",
            CLAUDE_PROFILES["ro"].default_tools or "",
            "--permission-mode",
            "dontAsk",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--setting-sources",
            "",
        ]
    if plan.effective_profile in ("coder", "direct-full"):
        return ["--permission-mode", "bypassPermissions"]
    raise ValueError("unsupported_claude_exec_profile")


def _append_options(
    argv: list[str],
    options: Mapping[str, Any],
    has_flag: Callable[[list[str], str], bool],
) -> None:
    for name, value in options.items():
        if _normalize(name) in _MANAGED or value is None or value is False:
            continue
        flag = name if name.startswith("--") else f"--{name.replace('_', '-')}"
        if has_flag(argv, flag):
            continue
        argv.append(flag)
        if value is not True:
            argv.append(str(value))


def build_claude_exec_argv(
    base_argv: list[str],
    options: Mapping[str, Any],
    has_flag: Callable[[list[str], str], bool],
    suppress_tools: bool,
) -> list[str]:
    """Standard сохраняет прежнюю сборку; server получает один набор прав."""
    plan = options.get("exec_plan")
    managed = _exec_flags(base_argv, options, plan) if is_claude_server_exec(plan) else None
    argv = list(base_argv)
    for flag, values in (
        ("--print", ()),
        ("--input-format", ("stream-json",)),
        ("--output-format", ("stream-json",)),
    ):
        if not has_flag(argv, flag):
            argv.extend((flag, *values))
    if managed is None:
        if suppress_tools and not has_flag(argv, "--tools"):
            argv.extend(("--tools", ""))
        apply_claude_std_isolation(argv, options, has_flag)
    else:
        argv.extend(managed)
    _append_options(argv, options, has_flag)
    return argv


def format_claude_server_tool_progress(
    payload: Mapping[str, Any],
    event: Mapping[str, Any] | None,
) -> str:
    """Не переносит аргументы, вывод инструментов и клиентские tool_calls."""
    containers = [payload, event or {}]
    for parent in tuple(containers):
        for key in ("content_block", "delta", "message"):
            child: object = parent.get(key)
            if isinstance(child, Mapping):
                containers.append(cast(Mapping[str, Any], child))
    for item in containers:
        if (
            item.get("type") in ("tool_use", "tool_result", "tool_turn_stop", "input_json_delta")
            or item.get("stop_reason") == "tool_use"
            or bool(item.get("tool_calls") or item.get("tool_call"))
        ):
            return "[native tool progress]\n"
        content: object = item.get("content")
        if isinstance(content, list) and any(
            isinstance(c, dict) and cast(Mapping[str, Any], c).get("type") in ("tool_use", "tool_result")
            for c in cast(list[object], content)
        ):
            return "[native tool progress]\n"
    return ""


def _read_json(path: Path) -> dict[str, Any] | None:
    if path.is_symlink():
        return None
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else None


def build_claude_isolated_env(base_env: Mapping[str, str], root: str, profile: str = "strict") -> dict[str, str]:
    """Общая сборка HOME, без изменения действующего strict-контракта."""
    home = base_env.get("HOME", "")
    config = base_env.get("CLAUDE_CONFIG_DIR") or (f"{home}/.claude" if home else "")
    src = Path(config) if config else None
    dst = Path(root) / ".claude"
    ensure_private_dir(dst, 0o700)
    if src is not None:
        for name, keep, paths in (
            ("settings.json", filter_claude_settings, (src / "settings.json",)),
            (
                ".claude.json",
                filter_claude_state,
                (src / ".claude.json", src.parent / ".claude.json"),
            ),
        ):
            raw = next((r for r in map(_read_json, paths) if r is not None), None)
            if raw is not None:
                filtered = keep(raw)
                if profile == "ro" and name == "settings.json":
                    filtered = {k: v for k, v in filtered.items() if k not in ("env", "apiKeyHelper")}
                write_atomic_text_0600(dst / name, serialize_claude_json(filtered))
        for name in (
            *CLAUDE_PRESERVED_CA_FILES,
            ".credentials.json",
            "credentials.json",
            "auth.json",
        ):
            source = src / name
            if source.is_file() and not source.is_symlink():
                write_atomic_0600(dst / name, read_regular_file_nofollow(source))
    return build_claude_zero_canon_env(
        sanitize_zero_canon_env(base_env, root),
        root,
        profile=profile,
        config_dir=str(dst),
    )


def build_exec_env(base_env: Mapping[str, str], exec_plan: object, root: str) -> dict[str, str]:
    """Изолирует ro от пользовательских plugins/MCP и настроек."""
    if is_claude_server_exec(exec_plan) and exec_plan.effective_profile == "ro":
        clean = {
            k: v
            for k, v in base_env.items()
            if not k.startswith("CLAUDE_")
            or k
            in (
                "CLAUDE_CODE_OAUTH_TOKEN",
                "CLAUDE_CONFIG_DIR",
            )
        }
        ensure_private_dir(Path(root), 0o700)
        return build_claude_isolated_env(clean, root, "ro")
    return dict(base_env)


def clean_claude_zero_canon_head(argv: list[str], owned_settings: str | None) -> list[str]:
    """Извлечённая прежняя очистка управляемых Zero-Canon флагов."""
    value_flags = frozenset({"--tools", "--setting-sources", "--mcp-config"})
    bool_flags = frozenset({"--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"})
    cleaned: list[str] = []
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in ("-c", "-r"):
            raise ValueError(f"forbidden_claude_zero_canon_flags:{tok}")
        flag_name = tok.split("=", 1)[0]
        value = tok.split("=", 1)[1] if "=" in tok else (argv[idx + 1] if idx + 1 < len(argv) else None)
        if flag_name == "--settings" and owned_settings is not None and value == owned_settings:
            idx += 1 if "=" in tok else 2
        elif flag_name in bool_flags:
            idx += 1
        elif flag_name in value_flags:
            idx += 2 if ("=" not in tok and idx + 1 < len(argv)) else 1
        else:
            cleaned.append(tok)
            idx += 1
    return cleaned
