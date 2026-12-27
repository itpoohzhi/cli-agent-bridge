# pyright: strict
"""Apply the bridge's validated upstream proxy to Claude Code settings."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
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


@dataclass(frozen=True, slots=True)
class ResolvedClaudeProxySnapshot:
    proxy_url: str = field(repr=False)
    signature: tuple[str, str]


def _pick_env(source: Mapping[str, str], control: Mapping[str, str], key: str) -> str:
    child = source.get(key, "").strip()
    return child if child else control.get(key, "").strip()


def _resolve_control_env(
    environ: Mapping[str, str] | None, control_environ: Mapping[str, str] | None,
) -> dict[str, str]:
    source: Mapping[str, str] = {} if environ is None else environ
    control = os.environ if control_environ is None else control_environ
    resolved = {UPSTREAM_PROXY_ENV: _pick_env(source, control, UPSTREAM_PROXY_ENV)}
    allowlist = _pick_env(source, control, PROXY_ALLOWLIST_ENV)
    if allowlist:
        resolved[PROXY_ALLOWLIST_ENV] = allowlist
    return resolved


def _digest(raw: str, error_code: str = "invalid_proxy_url") -> str:
    value = raw.strip()
    try:
        return hashlib.sha256(value.encode("utf-8")).hexdigest() if value else ""
    except UnicodeEncodeError:
        raise ClaudeProxyPolicyError(error_code) from None


def _sig_from_env(control: Mapping[str, str]) -> tuple[str, str]:
    return (
        _digest(control[UPSTREAM_PROXY_ENV], "invalid_proxy_url"),
        _digest(control.get(PROXY_ALLOWLIST_ENV, ""), "invalid_proxy_policy"),
    )


def resolve_claude_settings_proxy_snapshot(
    environ: Mapping[str, str] | None = None, control_environ: Mapping[str, str] | None = None,
) -> ResolvedClaudeProxySnapshot | None:
    validation_env = _resolve_control_env(environ, control_environ)
    raw = validation_env[UPSTREAM_PROXY_ENV]
    if not raw:
        return None
    signature = _sig_from_env(validation_env)
    validation_env.update({
        "BRIDGE_CLAUDE_P_UPSTREAM_SCHEME": "https",
        "BRIDGE_CLAUDE_P_UPSTREAM_HOST": "api.anthropic.com",
        "BRIDGE_CLAUDE_P_PROXY_REQUIRE": "1",
    })
    _ = resolve_rewriter_config(make_rewriter_request({}, validation_env, "explicit_only"))
    return ResolvedClaudeProxySnapshot(raw, signature)


def resolve_claude_settings_proxy_url(
    environ: Mapping[str, str] | None = None, control_environ: Mapping[str, str] | None = None,
) -> str | None:
    snapshot = resolve_claude_settings_proxy_snapshot(environ, control_environ)
    return None if snapshot is None else snapshot.proxy_url


def claude_settings_proxy_sig(
    environ: Mapping[str, str] | None = None, control_environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    control = _resolve_control_env(environ, control_environ)
    return _sig_from_env(control) if control[UPSTREAM_PROXY_ENV] else ("", "")


def apply_proxy_url(settings: Mapping[str, Any], proxy_url: str) -> dict[str, Any]:
    env: object = settings.get("env", {})
    if not isinstance(env, dict):
        raise ClaudeProxyPolicyError("invalid_claude_proxy_settings")
    updated = cast("dict[str, object]", env).copy()
    for key in CLAUDE_PROXY_KEYS:
        updated[key] = proxy_url
    return {**settings, "env": updated}


def apply_claude_settings_proxy(
    settings: Mapping[str, Any],
    environ: Mapping[str, str] | None = None, control_environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    snapshot = resolve_claude_settings_proxy_snapshot(environ, control_environ)
    return dict(settings) if snapshot is None else apply_proxy_url(settings, snapshot.proxy_url)


def reject_json_constant(_: str) -> NoReturn:
    raise ClaudeProxyPolicyError("invalid_claude_proxy_settings")


def sync_claude_settings_file_proxy(
    path: Path, environ: Mapping[str, str] | None = None,
    control_environ: Mapping[str, str] | None = None,
) -> bool:
    snapshot = resolve_claude_settings_proxy_snapshot(environ, control_environ)
    if snapshot is None:
        return False
    try:
        current = read_regular_file_nofollow(path)
    except FileNotFoundError:
        current = None
    except OSError:
        raise ClaudeProxyPolicyError("invalid_claude_proxy_settings") from None
    try:
        raw: object = {} if current is None else json.loads(current, parse_constant=reject_json_constant)
    except (ValueError, RecursionError):
        raise ClaudeProxyPolicyError("invalid_claude_proxy_settings") from None
    if not isinstance(raw, dict):
        raise ClaudeProxyPolicyError("invalid_claude_proxy_settings")
    settings = apply_proxy_url(cast("dict[str, object]", raw), snapshot.proxy_url)
    payload = serialize_claude_json(settings).encode("utf-8")
    if current != payload:
        replace_atomic_0600(path, payload)
    return True
