from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final, cast

from core.quota_classifier import QuotaRules
from core.runtime_env import bounded_int, env_bool
from core.stdio_resident import rate_limit_policy as rl

FAST_FAIL_ENV: Final[str] = "BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED"
OVERLOAD_FAST_FAIL_ENV: Final[str] = "BRIDGE_RESIDENT_OVERLOAD_FAST_FAIL_ENABLED"
RETRY_AFTER_MAX_ENV: Final[str] = "BRIDGE_RESIDENT_RETRY_AFTER_MAX_S"
WILL_RETRY_MAX_COUNT_ENV: Final[str] = "BRIDGE_RESIDENT_WILL_RETRY_MAX_COUNT"
WILL_RETRY_MAX_WAIT_S_ENV: Final[str] = "BRIDGE_RESIDENT_WILL_RETRY_MAX_WAIT_S"
DEFAULT_WILL_RETRY_MAX_COUNT: Final[int] = 3
DEFAULT_WILL_RETRY_MAX_WAIT_S: Final[int] = 60


def fast_fail_enabled(environ: Mapping[str, str] | None = None) -> bool:
    return env_bool(os.environ if environ is None else environ, (FAST_FAIL_ENV,), True)


def overload_fast_fail_enabled(environ: Mapping[str, str] | None = None) -> bool:
    return env_bool(os.environ if environ is None else environ, (OVERLOAD_FAST_FAIL_ENV,), True)


def will_retry_max_count(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    return bounded_int(env, WILL_RETRY_MAX_COUNT_ENV, DEFAULT_WILL_RETRY_MAX_COUNT, 0, 1000)


def will_retry_max_wait_s(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    return bounded_int(env, WILL_RETRY_MAX_WAIT_S_ENV, DEFAULT_WILL_RETRY_MAX_WAIT_S, 0, rl.MAX_RETRY_AFTER_WIRE_S)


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
    sig = rl.wire_signal(err, max_s=retry_after_max_s(environ))
    if sig.is_rate_limit:
        return not fast_fail_enabled(environ)
    if sig.is_overload:
        return not overload_fast_fail_enabled(environ)
    max_wait = will_retry_max_wait_s(environ)
    if max_wait > 0 and sig.retry_after_s is not None and sig.retry_after_s > max_wait:
        return False
    return True


def error_text(err: object, default: str, environ: Mapping[str, str] | None = None) -> str:
    err_map = cast(Mapping[str, object], err) if isinstance(err, Mapping) else None
    message = err_map.get("message") if err_map is not None else None
    raw_base = message if isinstance(message, str) and message else (str(err) if err else default)
    base = rl.strip_internal_markers(raw_base).strip() or default
    sig = rl.wire_signal(err, max_s=retry_after_max_s(environ))
    if sig.is_rate_limit:
        if not fast_fail_enabled(environ):
            return base
        return f"{base} {rl.render_marker(sig)}"
    if sig.is_overload:
        if not overload_fast_fail_enabled(environ):
            return base
        status = sig.http_status if sig.http_status is not None and 400 <= sig.http_status <= 599 and sig.http_status != 429 else 503
        return f"{base} {rl.render_non_429_marker(status, retry_after_s=sig.retry_after_s)}"
    if fast_fail_enabled(environ) and sig.http_status is not None and 400 <= sig.http_status <= 599 and sig.http_status != 429:
        return f"{base} {rl.render_non_429_marker(sig.http_status)}"
    return base


def retry_after_headers(text: str, *, status: int, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    if status == 429 and not fast_fail_enabled(environ):
        return {}
    if status == 503 and not overload_fast_fail_enabled(environ):
        return {}
    return rl.retry_after_headers(text, status=status, max_s=retry_after_max_s(environ))
