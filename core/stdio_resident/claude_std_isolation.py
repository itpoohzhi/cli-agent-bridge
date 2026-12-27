"""Изоляция Standard-маршрута Claude; Zero-Canon владеет своими флагами."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from core.subbridge_zero_canon import is_zero_canon_profile
from core.stdio_resident import codex_std_home as home
from core.stdio_resident.claude_rewriter_proxy import ClaudeProxyPolicyError

_LOGGER = logging.getLogger(__name__)


def _isolated_user_settings(argv: list[str], explicit_settings: bool) -> None:
    try:
        path = None if explicit_settings else home.ensure_claude_std_filtered_settings_file()
    except ClaudeProxyPolicyError:
        raise
    except (OSError, ValueError):
        _LOGGER.warning("Claude Standard settings isolation skipped: unsafe host settings")
        overlay = home.ensure_claude_std_proxy_overlay_file()
        if overlay is not None:
            argv.extend(("--setting-sources", "", "--settings", overlay))
        return
    argv.extend(("--setting-sources", ""))
    if path is not None:
        argv.extend(("--settings", path))


def _user_settings(argv: list[str], norm: Mapping[str, Any],
                   has_flag: Callable[[list[str], str], bool]) -> None:
    enabled = (home.is_claude_std_disable_user_settings_enabled()
               or norm.get("disable_user_settings") is True)
    explicit = (has_flag(argv, "--setting-sources")
                or norm.get("setting_sources") is not None)
    if explicit:
        return
    explicit_settings = (has_flag(argv, "--settings")
                         or norm.get("settings") is not None)
    if enabled:
        _isolated_user_settings(argv, explicit_settings)
    elif not explicit_settings:
        overlay = home.ensure_claude_std_proxy_overlay_file()
        if overlay is not None:
            argv.extend(("--settings", overlay))


def apply_claude_std_isolation(argv: list[str], options: Mapping[str, Any],
                               has_flag: Callable[[list[str], str], bool]) -> None:
    """Per-call opt-in и restartless kill-switch без дублирования явных флагов."""
    norm = {k.removeprefix("--").replace("-", "_"): v for k, v in options.items()}
    if is_zero_canon_profile(str(norm.get("review_profile") or "")):
        return
    strict = home.is_claude_std_strict_mcp_enabled() or norm.get("strict_mcp_config") is True
    if strict:
        if not has_flag(argv, "--strict-mcp-config"):
            argv.append("--strict-mcp-config")
        if not has_flag(argv, "--mcp-config"):
            argv.extend(("--mcp-config", home.ensure_empty_mcp_config_file()))
        if not has_flag(argv, "--exclude-dynamic-system-prompt-sections"):
            argv.append("--exclude-dynamic-system-prompt-sections")
    slash = (home.is_claude_std_disable_slash_commands_enabled()
             or norm.get("disable_slash_commands") is True)
    if slash and not has_flag(argv, "--disable-slash-commands"):
        argv.append("--disable-slash-commands")
    _user_settings(argv, norm, has_flag)
