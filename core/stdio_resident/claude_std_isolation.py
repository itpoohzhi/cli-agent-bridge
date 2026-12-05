"""Изоляция Standard-маршрута Claude; Zero-Canon владеет своими флагами."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from core.subbridge_zero_canon import is_zero_canon_profile
from core.stdio_resident import codex_std_home as home

_LOGGER = logging.getLogger(__name__)


def _user_settings(argv: list[str], options: Mapping[str, Any],
                   has_flag: Callable[[list[str], str], bool]) -> None:
    enabled = (home.is_claude_std_disable_user_settings_enabled()
               or options.get("disable_user_settings") is True)
    explicit = (has_flag(argv, "--setting-sources")
                or options.get("setting_sources") is not None
                or options.get("--setting-sources") is not None)
    if not enabled or explicit:
        return
    explicit_settings = (has_flag(argv, "--settings")
                         or options.get("settings") is not None
                         or options.get("--settings") is not None)
    try:
        path = None if explicit_settings else home.ensure_claude_std_filtered_settings_file()
    except (OSError, ValueError):
        _LOGGER.warning("Claude Standard settings isolation skipped: unsafe host settings")
        return
    argv.extend(("--setting-sources", ""))
    if path is not None:
        argv.extend(("--settings", path))


def apply_claude_std_isolation(argv: list[str], options: Mapping[str, Any],
                               has_flag: Callable[[list[str], str], bool]) -> None:
    """Per-call opt-in и restartless kill-switch без дублирования явных флагов."""
    if is_zero_canon_profile(str(options.get("review_profile") or "")):
        return
    strict = home.is_claude_std_strict_mcp_enabled() or options.get("strict_mcp_config") is True
    if strict:
        if not has_flag(argv, "--strict-mcp-config"):
            argv.append("--strict-mcp-config")
        if not has_flag(argv, "--mcp-config"):
            argv.extend(("--mcp-config", home.ensure_empty_mcp_config_file()))
        if not has_flag(argv, "--exclude-dynamic-system-prompt-sections"):
            argv.append("--exclude-dynamic-system-prompt-sections")
    slash = (home.is_claude_std_disable_slash_commands_enabled()
             or options.get("disable_slash_commands") is True)
    if slash and not has_flag(argv, "--disable-slash-commands"):
        argv.append("--disable-slash-commands")
    _user_settings(argv, options, has_flag)
