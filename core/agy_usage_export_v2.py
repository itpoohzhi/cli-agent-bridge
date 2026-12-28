from __future__ import annotations
# AGY session counter deltas and typed usage export.

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Literal, TypeGuard, cast
from urllib.parse import urlsplit

from core.turn_usage import NormalizeResult, TurnUsage, UsageScope, UsageUpdate, normalize_usage_update

FLAG_AGY_USAGE_V2: Final[str] = "BRIDGE_AGY_USAGE_V2_ENABLED"
DEFAULT_USAGE_SOURCE: Final[str] = "agy_stream_json"
_WITHOUT_BASELINE: Final[str] = "session_counter_without_baseline"
_CTRL_TRANS: Final[dict[int, None]] = dict.fromkeys((*range(32), 127))
_SECRET_MARKERS: Final[tuple[str, ...]] = ("bearer", "token=", "password=", "secret=", "api_key=", "cookie:")


def is_agy_usage_v2_enabled(env: Mapping[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    return values.get(FLAG_AGY_USAGE_V2, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True, slots=True)
class SessionCounterKey:
    session_id: str
    epoch: int


@dataclass(frozen=True, slots=True)
class SessionBaseline:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int | None
    cache_creation_tokens: int | None
    reasoning_tokens: int | None
    input_includes_cache: bool = True
    output_includes_reasoning: bool = True


@dataclass(frozen=True, slots=True)
class UsageExportContext:
    http_status: int | None = None
    not_reached: bool = False
    missing_reason: str | None = None
    egress_proxy: str | None = None
    source: str | None = None
    advisory: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageExportRecordV2:
    schema: str = "agy-usage/2"
    usage_state: Literal["measured", "missing", "not_reached"]
    usage_present: bool
    usage_missing_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    cached_tokens: int | None
    cache_creation_tokens: int | None
    reasoning_tokens: int | None
    total_tokens: int | None
    http_status: int | None
    status: int | None
    egress_proxy: str | None
    source: str
    advisory: str | None = None


def _is_integer_counter(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _optional_counter(value: object) -> int | None:
    return value if _is_integer_counter(value) and value >= 0 else None

def _read_session_baseline(update: UsageUpdate) -> tuple[SessionBaseline | None, str | None]:
    if update.rejection_reason:
        return None, update.rejection_reason
    raw_in, raw_out = update.input_tokens, update.output_tokens
    if not (_is_integer_counter(raw_in) and _is_integer_counter(raw_out)):
        return None, "invalid_counter_type"
    if raw_in < 0 or raw_out < 0:
        return None, "negative_counter"
    return SessionBaseline(
        raw_in, raw_out, _optional_counter(update.cache_read_tokens),
        _optional_counter(update.cache_creation_tokens), _optional_counter(update.reasoning_tokens),
        update.input_includes_cache, update.output_includes_reasoning,
    ), None

def _canonical_totals(b: SessionBaseline) -> tuple[int, int]:
    cache = (b.cache_read_tokens or 0) + (b.cache_creation_tokens or 0)
    prompt = b.input_tokens if b.input_includes_cache else b.input_tokens + cache
    out = b.output_tokens if b.output_includes_reasoning else b.output_tokens + (b.reasoning_tokens or 0)
    return prompt, out

def _opt_pairs(cur: SessionBaseline, base: SessionBaseline) -> tuple[tuple[int | None, int | None], ...]:
    return ((cur.cache_read_tokens, base.cache_read_tokens), (cur.cache_creation_tokens, base.cache_creation_tokens), (cur.reasoning_tokens, base.reasoning_tokens))

def _axis_comparable(same_flag: bool, pairs: tuple[tuple[int | None, int | None], ...]) -> bool:
    return same_flag or all((a is None) == (b is None) for a, b in pairs)
def _raw_decreased(cur: SessionBaseline, base: SessionBaseline) -> bool:
    same_in, same_out = cur.input_includes_cache == base.input_includes_cache, cur.output_includes_reasoning == base.output_includes_reasoning
    return (same_in and cur.input_tokens < base.input_tokens) or (same_out and cur.output_tokens < base.output_tokens)
def _has_counter_reset(cur: SessionBaseline, base: SessionBaseline) -> bool:
    cur_p, cur_c = _canonical_totals(cur)
    base_p, base_c = _canonical_totals(base)
    return cur_p < base_p or cur_c < base_c or _raw_decreased(cur, base) or any(
        c is not None and b is not None and c < b for c, b in _opt_pairs(cur, base)
    )

def _has_new_optional(cur: SessionBaseline, base: SessionBaseline) -> bool:
    return any(b is None and c is not None for c, b in _opt_pairs(cur, base))

def _optional_delta(current: int | None, baseline: int | None) -> int | None:
    return None if current is None or baseline is None or current < baseline else current - baseline

def _normalize_session_delta(cur: SessionBaseline, base: SessionBaseline, source: str) -> NormalizeResult:
    cur_p, cur_c = _canonical_totals(cur)
    base_p, base_c = _canonical_totals(base)
    in_d, out_d = cur_p - base_p, cur_c - base_c
    c_read = _optional_delta(cur.cache_read_tokens, base.cache_read_tokens)
    c_create = _optional_delta(cur.cache_creation_tokens, base.cache_creation_tokens)
    reas = _optional_delta(cur.reasoning_tokens, base.reasoning_tokens)
    if not any((in_d, out_d, c_read, c_create, reas)):
        return NormalizeResult(None, "session_counter_duplicate")
    return normalize_usage_update(UsageUpdate(
        in_d, out_d, c_read, c_create, reas, None, True, True, source, UsageScope.TURN_SNAPSHOT,
    ))

def _eval_session_step(
    cur: SessionBaseline, base: SessionBaseline, source: str
) -> tuple[TurnUsage | None, str | None, bool]:
    in_pairs = ((cur.cache_read_tokens, base.cache_read_tokens), (cur.cache_creation_tokens, base.cache_creation_tokens))
    out_pairs = ((cur.reasoning_tokens, base.reasoning_tokens),)
    same_in, same_out = cur.input_includes_cache == base.input_includes_cache, cur.output_includes_reasoning == base.output_includes_reasoning
    if not (_axis_comparable(same_in, in_pairs) and _axis_comparable(same_out, out_pairs)):
        return None, "session_counter_baseline_updated", True
    if _has_counter_reset(cur, base):
        return None, "session_counter_reset", True
    if cur == base:
        return None, "session_counter_duplicate", False
    res = _normalize_session_delta(cur, base, source)
    if res.usage is not None:
        return res.usage, None, True
    if res.reason == "session_counter_duplicate" and _has_new_optional(cur, base):
        return None, "session_counter_baseline_updated", True
    return None, res.reason or "invalid", False

class SessionUsageTracker:
    """Track cumulative counters in memory for sequential observations."""

    def __init__(self) -> None:
        self._baselines: dict[SessionCounterKey, SessionBaseline] = {}

    def observe_session_counter(
        self, key: SessionCounterKey | None, update: UsageUpdate
    ) -> tuple[TurnUsage | None, str | None]:
        cur, reason = _read_session_baseline(update)
        if cur is None:
            return None, reason
        if key is None:
            return None, _WITHOUT_BASELINE
        base = self._baselines.get(key)
        if base is None:
            self._baselines[key] = cur
            return None, _WITHOUT_BASELINE
        usage, step_reason, advance = _eval_session_step(cur, base, update.source)
        if advance:
            self._baselines[key] = cur
        return usage, step_reason

    def reset(self, key: SessionCounterKey) -> None:
        self._baselines.pop(key, None)


def is_expected_agy_cache_total(update: UsageUpdate, usage: TurnUsage) -> bool:
    reported = update.reported_total_tokens
    if update.source != "agy_stream_json" or type(reported) is not int:
        return False
    uncached = usage.prompt_tokens - (usage.cache_read_tokens or 0) - (usage.cache_creation_tokens or 0)
    return reported == uncached + usage.completion_tokens


def evaluate_agy_usage_v2(update: UsageUpdate) -> NormalizeResult:
    """Normalize a usage update with the AGY cache-excluded total convention."""
    res = normalize_usage_update(update)
    if res.usage is not None and res.advisory == "usage_total_mismatch" and is_expected_agy_cache_total(update, res.usage):
        return replace(res, advisory=None)
    return res


def _nonempty_text(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def _proxy_address(value: object) -> str | None:
    proxy = _nonempty_text(value)
    if proxy is not None and proxy.startswith(":") and " (" in proxy:
        return None
    return proxy

def _strip_url_userinfo(text: str) -> str:
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return "unknown"
    host = parts.hostname
    if not parts.scheme or not host or "@" in parts.path:
        return "unknown"
    host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    out = f"{parts.scheme}://{host}:{port}" if port is not None else f"{parts.scheme}://{host}"
    return "unknown" if "@" in out else out

def _sanitize_egress_proxy(value: object) -> str:
    if not isinstance(value, str):
        return "unknown"
    text = _proxy_address(value.translate(_CTRL_TRANS))
    if text is None:
        return "unknown"
    if "://" in text:
        text = _strip_url_userinfo(text)
    lower = text.lower()
    return "unknown" if any(m in lower for m in _SECRET_MARKERS) else text


def _front_status_proxy(path: Path) -> str | None:
    try:
        payload = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None

    status = cast(Mapping[str, object], payload)
    backend = _proxy_address(status.get("backend"))
    route = _nonempty_text(status.get("route"))
    protocol = _nonempty_text(status.get("protocol"))
    if route is not None and protocol is not None and backend is not None:
        return f"{route}:{protocol}@{backend}"
    return backend


def resolve_agy_egress_proxy(
    env: Mapping[str, str] | None = None,
    *,
    front_status_path: Path | None = None,
    explicit_proxy: str | None = None,
) -> str:
    """Resolve configured egress, with an opt-in front-status file fallback."""
    values = os.environ if env is None else env
    proxy = _proxy_address(explicit_proxy) or _proxy_address(
        values.get("BRIDGE_AGY_EGRESS_PROXY")
    )
    if proxy is not None:
        return _sanitize_egress_proxy(proxy)
    if front_status_path is None and is_agy_usage_v2_enabled(values):
        configured_path = _nonempty_text(values.get("BRIDGE_AGY_FRONT_STATUS_PATH"))
        if configured_path is not None:
            front_status_path = Path(configured_path)
    if front_status_path is None:
        return "unknown"
    return _sanitize_egress_proxy(_front_status_proxy(front_status_path))

def _export_missing_usage(ctx: UsageExportContext) -> UsageExportRecordV2:
    fallback = "hop_not_reached" if ctx.not_reached else "usage_missing_in_stream"
    egress = None if ctx.egress_proxy is None else _sanitize_egress_proxy(ctx.egress_proxy)
    return UsageExportRecordV2(
        usage_state="not_reached" if ctx.not_reached else "missing",
        usage_present=False, usage_missing_reason=ctx.missing_reason or fallback,
        prompt_tokens=None, completion_tokens=None, cached_tokens=None,
        cache_creation_tokens=None, reasoning_tokens=None, total_tokens=None,
        http_status=ctx.http_status, status=ctx.http_status,
        egress_proxy=egress, source=ctx.source if ctx.source is not None else DEFAULT_USAGE_SOURCE, advisory=ctx.advisory,
    )

def export_agy_usage_record_v2(
    usage: TurnUsage | None, ctx: UsageExportContext | None = None
) -> UsageExportRecordV2:
    """Export a measured snapshot or an explicit missing-usage state."""
    context = ctx if ctx is not None else UsageExportContext()
    if context.not_reached or usage is None:
        return _export_missing_usage(context)
    egress = None if context.egress_proxy is None else _sanitize_egress_proxy(context.egress_proxy)
    return UsageExportRecordV2(
        usage_state="measured", usage_present=True, usage_missing_reason=None,
        prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
        cached_tokens=usage.cache_read_tokens, cache_creation_tokens=usage.cache_creation_tokens,
        reasoning_tokens=usage.reasoning_tokens, total_tokens=usage.total_tokens,
        http_status=context.http_status, status=context.http_status, egress_proxy=egress,
        source=context.source if context.source is not None else usage.source,
        advisory=context.advisory,
    )
