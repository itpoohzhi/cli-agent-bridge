from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final, cast

from core.quota_classifier import QuotaRules
from core.runtime_env import env_bool
from core.stdio_resident import rate_limit_policy as rl

FAST_FAIL_ENV: Final[str] = "BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED"
RETRY_AFTER_MAX_ENV: Final[str] = "BRIDGE_RESIDENT_RETRY_AFTER_MAX_S"


def fast_fail_enabled(environ: Mapping[str, str] | None = None) -> bool:
    return env_bool(os.environ if environ is None else environ, (FAST_FAIL_ENV,), True)


def retry_after_max_s(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    scoped = {"BRIDGE_QUOTA_COOLDOWN_MAX_S": env["BRIDGE_QUOTA_COOLDOWN_MAX_S"]} if "BRIDGE_QUOTA_COOLDOWN_MAX_S" in env else {}
    try:
        raw = QuotaRules.from_config(env=scoped).cooldown_max_s
    except ValueError:
        raw = QuotaRules.from_config(env={}).cooldown_max_s
    if raw < 1:
        raw = QuotaRules.from_config(env={}).cooldown_max_s
    ssot_max = max(1, min(int(raw), rl.MAX_RETRY_AFTER_WIRE_S))
    override = rl.parse_retry_after(env.get(RETRY_AFTER_MAX_ENV), max_s=rl.MAX_RETRY_AFTER_WIRE_S)
    return min(override, ssot_max) if override is not None else ssot_max


def ignore_retry(err: object, environ: Mapping[str, str] | None = None) -> bool:
    return not fast_fail_enabled(environ) or not rl.wire_signal(err, max_s=retry_after_max_s(environ)).is_rate_limit


def error_text(err: object, default: str, environ: Mapping[str, str] | None = None) -> str:
    err_map = cast(Mapping[str, object], err) if isinstance(err, Mapping) else None
    message = err_map.get("message") if err_map is not None else None
    raw_base = message if isinstance(message, str) and message else (str(err) if err else default)
    base = rl.strip_internal_markers(raw_base).strip() or default
    if not fast_fail_enabled(environ):
        return base
    sig = rl.wire_signal(err, max_s=retry_after_max_s(environ))
    if sig.is_rate_limit:
        return f"{base} {rl.render_marker(sig)}"
    if sig.http_status is not None and 400 <= sig.http_status <= 599 and sig.http_status != 429:
        return f"{base} {rl.render_non_429_marker(sig.http_status)}"
    return base


def retry_after_headers(text: str, *, status: int, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    if not fast_fail_enabled(environ):
        return {}
    return rl.retry_after_headers(text, status=status, max_s=retry_after_max_s(environ))
