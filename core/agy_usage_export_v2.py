"""AGY session counter deltas and typed usage export."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Literal, TypeGuard, cast

from core.turn_usage import (
    NormalizeResult,
    TurnUsage,
    UsageScope,
    UsageUpdate,
    normalize_usage_update,
)

FLAG_AGY_USAGE_V2: Final[str] = "BRIDGE_AGY_USAGE_V2_ENABLED"
_WITHOUT_BASELINE: Final[str] = "session_counter_without_baseline"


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


@dataclass(frozen=True, slots=True)
class UsageExportContext:
    http_status: int | None = None
    not_reached: bool = False
    missing_reason: str | None = None
    egress_proxy: str | None = None
    source: str = "agy_stream_json"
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
    if _is_integer_counter(value) and value >= 0:
        return value
    return None


def _read_session_baseline(
    update: UsageUpdate,
) -> tuple[SessionBaseline | None, str | None]:
    rejection = update.rejection_reason
    if rejection:
        return None, rejection
    raw_input = update.input_tokens
    raw_output = update.output_tokens
    if not (_is_integer_counter(raw_input) and _is_integer_counter(raw_output)):
        return None, "invalid_counter_type"
    if raw_input < 0 or raw_output < 0:
        return None, "negative_counter"
    return SessionBaseline(
        input_tokens=raw_input,
        output_tokens=raw_output,
        cache_read_tokens=_optional_counter(update.cache_read_tokens),
        cache_creation_tokens=_optional_counter(update.cache_creation_tokens),
        reasoning_tokens=_optional_counter(update.reasoning_tokens),
    ), None


def _optional_delta(current: int | None, baseline: int | None) -> int | None:
    if current is None or baseline is None or current < baseline:
        return None
    return current - baseline


def _normalize_session_delta(
    current: SessionBaseline, baseline: SessionBaseline, update: UsageUpdate
) -> NormalizeResult:
    input_tokens = current.input_tokens - baseline.input_tokens
    output_tokens = current.output_tokens - baseline.output_tokens
    cache_read = _optional_delta(current.cache_read_tokens, baseline.cache_read_tokens)
    cache_creation = _optional_delta(
        current.cache_creation_tokens, baseline.cache_creation_tokens
    )
    reasoning = _optional_delta(current.reasoning_tokens, baseline.reasoning_tokens)
    if not any((input_tokens, output_tokens, cache_read, cache_creation, reasoning)):
        return NormalizeResult(None, "session_counter_duplicate")

    return normalize_usage_update(
        UsageUpdate(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            reasoning_tokens=reasoning,
            reported_total_tokens=None,
            input_includes_cache=update.input_includes_cache,
            output_includes_reasoning=update.output_includes_reasoning,
            source=update.source,
            scope=UsageScope.TURN_SNAPSHOT,
        )
    )


class SessionUsageTracker:
    """Track cumulative counters in memory for sequential observations."""

    def __init__(self) -> None:
        self._baselines: dict[SessionCounterKey, SessionBaseline] = {}

    def observe_session_counter(
        self, key: SessionCounterKey | None, update: UsageUpdate
    ) -> tuple[TurnUsage | None, str | None]:
        if key is None:
            return None, _WITHOUT_BASELINE

        baseline = self._baselines.get(key)
        current, reason = _read_session_baseline(update)
        if current is None:
            return None, _WITHOUT_BASELINE if baseline is None else reason
        if baseline is None:
            self._baselines[key] = current
            return None, _WITHOUT_BASELINE
        if (
            current.input_tokens < baseline.input_tokens
            or current.output_tokens < baseline.output_tokens
        ):
            self._baselines[key] = current
            return None, "session_counter_reset"

        result = _normalize_session_delta(current, baseline, update)
        if result.usage is None:
            return None, result.reason or "invalid"
        self._baselines[key] = current
        return result.usage, None

    def reset(self, key: SessionCounterKey) -> None:
        self._baselines.pop(key, None)


def is_expected_agy_cache_total(update: UsageUpdate, usage: TurnUsage) -> bool:
    reported = update.reported_total_tokens
    if update.source != "agy_stream_json" or type(reported) is not int:
        return False
    uncached_prompt = (
        usage.prompt_tokens
        - (usage.cache_read_tokens or 0)
        - (usage.cache_creation_tokens or 0)
    )
    return reported == uncached_prompt + usage.completion_tokens


def evaluate_agy_usage_v2(update: UsageUpdate) -> NormalizeResult:
    """Normalize a usage update with the AGY cache-excluded total convention."""
    result = normalize_usage_update(update)
    usage = result.usage
    if (
        usage is not None
        and result.advisory == "usage_total_mismatch"
        and is_expected_agy_cache_total(update, usage)
    ):
        return replace(result, advisory=None)
    return result


def _nonempty_text(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def _proxy_address(value: object) -> str | None:
    proxy = _nonempty_text(value)
    if proxy is not None and proxy.startswith(":") and " (" in proxy:
        return None
    return proxy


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
        return proxy
    if front_status_path is None and is_agy_usage_v2_enabled(values):
        configured_path = _nonempty_text(values.get("BRIDGE_AGY_FRONT_STATUS_PATH"))
        if configured_path is not None:
            front_status_path = Path(configured_path)
    if front_status_path is None:
        return "unknown"
    return _front_status_proxy(front_status_path) or "unknown"


def _export_missing_usage(ctx: UsageExportContext) -> UsageExportRecordV2:
    fallback_reason = "hop_not_reached" if ctx.not_reached else "usage_missing_in_stream"
    return UsageExportRecordV2(
        usage_state="not_reached" if ctx.not_reached else "missing",
        usage_present=False,
        usage_missing_reason=ctx.missing_reason or fallback_reason,
        prompt_tokens=None,
        completion_tokens=None,
        cached_tokens=None,
        cache_creation_tokens=None,
        reasoning_tokens=None,
        total_tokens=None,
        http_status=ctx.http_status,
        status=ctx.http_status,
        egress_proxy=ctx.egress_proxy,
        source=ctx.source,
        advisory=ctx.advisory,
    )


def export_agy_usage_record_v2(
    usage: TurnUsage | None, ctx: UsageExportContext | None = None
) -> UsageExportRecordV2:
    """Export a measured snapshot or an explicit missing-usage state."""
    context = ctx if ctx is not None else UsageExportContext()
    if usage is None:
        return _export_missing_usage(context)
    return UsageExportRecordV2(
        usage_state="measured",
        usage_present=True,
        usage_missing_reason=None,
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        cached_tokens=usage.cache_read_tokens,
        cache_creation_tokens=usage.cache_creation_tokens,
        reasoning_tokens=usage.reasoning_tokens,
        total_tokens=usage.total_tokens,
        http_status=context.http_status,
        status=context.http_status,
        egress_proxy=context.egress_proxy,
        source=context.source,
        advisory=context.advisory,
    )
