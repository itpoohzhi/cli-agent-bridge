"""Профиль подавления встроенных инструментов Codex для CLI и thread/start."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from core.codex_zero_canon_slim import resolve_disabled_features
from core.stdio_resident.types import SLOT_PROFILE_TOOLS_SUPPRESSED
from core.subbridge_zero_canon import is_zero_canon_profile

EXTRA_DISABLED_FEATURES: Final[tuple[str, ...]] = (
    "code_mode", "code_mode_only", "multi_agent_v2", "standalone_web_search",
)
SUPPRESSION_DISABLED_TOOLS: Final[tuple[str, ...]] = (
    "update_plan", "experimental_request_user_input",
)


def disabled_suppression_features(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*resolve_disabled_features(env), *EXTRA_DISABLED_FEATURES)))


def build_codex_suppression_config(env: Mapping[str, str] | None = None) -> dict[str, object]:
    """Создаёт независимую конфигурацию для каждого потока."""
    return {
        "features": {name: False for name in disabled_suppression_features(env)},
        "agents": {"enabled": False},
        "web_search": "disabled",
        "tools": {name: {"enabled": False} for name in SUPPRESSION_DISABLED_TOOLS},
    }


def build_codex_suppression_cli_args(env: Mapping[str, str] | None = None) -> list[str]:
    args: list[str] = []
    for name in disabled_suppression_features(env):
        args.extend(("-c", f"features.{name}=false"))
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


def build_codex_turn_options(base_options: Mapping[str, Any], envelope: Any) -> Mapping[str, Any]:
    options = dict(base_options)
    if should_suppress_codex_envelope(base_options, envelope):
        raw_args = base_options.get("cli_args")
        args = list(raw_args) if isinstance(raw_args, (list, tuple)) else []
        args.extend(build_codex_suppression_cli_args())
        options["cli_args"] = args
    return options
