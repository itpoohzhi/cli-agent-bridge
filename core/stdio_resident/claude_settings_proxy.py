# pyright: strict
"""Apply the bridge's validated upstream proxy to Claude Code settings."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, NoReturn, cast

from core.claude_zero_canon import serialize_claude_json
from core.stdio_resident.claude_rewriter_proxy import (
    ClaudeProxyPolicyError,
    make_rewriter_request,
    resolve_rewriter_config,
)
from core.zero_canon_fs import read_regular_file_nofollow, replace_atomic_0600

CLAUDE_PROXY_KEYS: Final[tuple[str, ...]] = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
)
UPSTREAM_PROXY_ENV: Final[str] = "BRIDGE_CLAUDE_P_UPSTREAM_PROXY"
PROXY_ALLOWLIST_ENV: Final[str] = "BRIDGE_CLAUDE_P_PROXY_ALLOWLIST"


def _resolve_control_env(
    environ: Mapping[str, str] | None, control_environ: Mapping[str, str] | None,
) -> dict[str, str]:
    source: Mapping[str, str] = {} if environ is None else environ
    control = os.environ if control_environ is None else control_environ
    resolved = {
        UPSTREAM_PROXY_ENV: source.get(UPSTREAM_PROXY_ENV) or control.get(UPSTREAM_PROXY_ENV, ""),
    }
    allowlist = source.get(PROXY_ALLOWLIST_ENV, control.get(PROXY_ALLOWLIST_ENV))
    if allowlist is not None:
        resolved[PROXY_ALLOWLIST_ENV] = allowlist
    return resolved


def resolve_claude_settings_proxy_url(
    environ: Mapping[str, str] | None = None, control_environ: Mapping[str, str] | None = None,
) -> str | None:
    validation_env = _resolve_control_env(environ, control_environ)
    raw = validation_env[UPSTREAM_PROXY_ENV].strip()
    if not raw:
        return None
    validation_env.update({
        UPSTREAM_PROXY_ENV: raw,
        "BRIDGE_CLAUDE_P_UPSTREAM_SCHEME": "https",
        "BRIDGE_CLAUDE_P_UPSTREAM_HOST": "api.anthropic.com",
        "BRIDGE_CLAUDE_P_PROXY_REQUIRE": "1",
    })
    _ = resolve_rewriter_config(make_rewriter_request({}, validation_env, "explicit_only"))
    return raw


def _digest(raw: str) -> str:
    value = raw.strip()
    return hashlib.sha256(value.encode("utf-8")).hexdigest() if value else ""


def claude_settings_proxy_sig(
    environ: Mapping[str, str] | None = None, control_environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    control = _resolve_control_env(environ, control_environ)
    return _digest(control[UPSTREAM_PROXY_ENV]), _digest(control.get(PROXY_ALLOWLIST_ENV, ""))


def apply_claude_settings_proxy(
    settings: Mapping[str, Any],
    environ: Mapping[str, str] | None = None, control_environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    proxy_url = resolve_claude_settings_proxy_url(environ, control_environ)
    if proxy_url is None:
        return dict(settings)
    env: object = settings.get("env", {})
    if not isinstance(env, dict):
        raise ClaudeProxyPolicyError("invalid_claude_proxy_settings")
    updated = cast("dict[str, object]", env).copy()
    for key in CLAUDE_PROXY_KEYS:
        updated[key] = proxy_url
    return {**settings, "env": updated}


def _reject_json_constant(_: str) -> NoReturn:
    raise ClaudeProxyPolicyError("invalid_claude_proxy_settings")


def sync_claude_settings_file_proxy(
    path: Path, environ: Mapping[str, str] | None = None,
    control_environ: Mapping[str, str] | None = None,
) -> bool:
    proxy_url = resolve_claude_settings_proxy_url(environ, control_environ)
    if proxy_url is None:
        return False

    try:
        current = read_regular_file_nofollow(path)
    except FileNotFoundError:
        current = None
    try:
        raw: object = {} if current is None else json.loads(current, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise ClaudeProxyPolicyError("invalid_claude_proxy_settings") from None
    if not isinstance(raw, dict):
        raise ClaudeProxyPolicyError("invalid_claude_proxy_settings")
    settings = apply_claude_settings_proxy(cast("dict[str, object]", raw), environ, control_environ)
    payload = serialize_claude_json(settings).encode("utf-8")
    if current != payload:
        replace_atomic_0600(path, payload)
    return True
