"""Request deadline configuration and thread-safe health metadata."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Mapping
from dataclasses import replace

from core.agy_dynamic_config_path import resolve_agy_dynamic_config_env_str
from core.stream_deadline_contract import DeadlineInputs, parse_seconds, resolve_deadlines
from core.stream_resilience_runtime import StreamResilienceConfig


_LOG = logging.getLogger(__name__)


class DeadlineIngressState:
    """Keep the most recent resolution behind a lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: dict[str, object] = {
            "dynamic_config_path": None,
            "sources": {"defaults": "StreamResilienceConfig.from_env"},
        }

    def record(self, fields: Mapping[str, object]) -> None:
        with self._lock:
            self._last = dict(fields)
            sources = fields.get("sources", {})
            if isinstance(sources, Mapping):
                self._last["sources"] = dict(sources)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            result = dict(self._last)
            sources = result.get("sources", {})
            if isinstance(sources, Mapping):
                result["sources"] = dict(sources)
            return result


_STATE = DeadlineIngressState()
_FIELDS = (
    ("first_event_timeout_s", "BRIDGE_STREAM_FIRST_EVENT_TIMEOUT_S",
     "x-first-event-timeout-seconds"),
    ("idle_timeout_s", "BRIDGE_STREAM_IDLE_TIMEOUT_S", "x-timeout-seconds"),
    ("safety_cap_s", "BRIDGE_STREAM_SAFETY_CAP_S", "x-watchdog-cap-seconds"),
)


def _seconds(value: object) -> float | None:
    if value is None:
        return None
    try:
        parsed = parse_seconds(value)
        seconds = float(parsed)
        if 0 < seconds < float("inf"):
            return seconds
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _choose_value(
    field: tuple[str, str, str],
    headers: Mapping[str, str],
    env: Mapping[str, str],
    dynamic: Mapping[str, object],
    default: object,
) -> tuple[float | None, str]:
    name, env_key, header = field
    header_value = _seconds(headers.get(header))
    if header in headers and header_value is None:
        _LOG.warning("deadline_header_invalid header=%s", header)
    if header_value is not None:
        return header_value, "header"
    dynamic_value = _seconds(dynamic.get(name))
    if dynamic_value is not None:
        return dynamic_value, "dynamic_config"
    env_value = _seconds(env.get(env_key))
    if env_value is not None:
        return env_value, "env"
    if name == "first_event_timeout_s":
        primary_present = name in dynamic or env_key in env
        alias = _seconds(env.get("BRIDGE_TIMEOUT_FIRST_EVENT_S"))
        if not primary_present and alias is not None:
            return alias, "legacy_env"
    return _seconds(default), "default"


def resolve_resilience_config(
    headers: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    dynamic_config: Mapping[str, object] | None = None,
) -> StreamResilienceConfig:
    """Apply request headers, dynamic settings, environment, then defaults."""
    environment = os.environ if env is None else env
    normalized = {str(k).lower(): v for k, v in (headers or {}).items()}
    dynamic = {} if dynamic_config is None else dynamic_config
    baseline = StreamResilienceConfig.from_env(agy_scoped=True)
    values: dict[str, float] = {}
    sources: dict[str, str] = {}
    for field in _FIELDS:
        name = field[0]
        value, source = _choose_value(field, normalized, environment, dynamic, getattr(baseline, name))
        if value is not None:
            values[name] = value
        sources[name] = source
    resolved = resolve_deadlines(DeadlineInputs(
        config_first_event_s=values.get("first_event_timeout_s"),
        config_idle_s=values.get("idle_timeout_s"),
        config_safety_cap_s=values.get("safety_cap_s"),
        header_first_event_s=normalized.get("x-first-event-timeout-seconds"),
        header_idle_s=normalized.get("x-timeout-seconds"),
        header_safety_cap_s=normalized.get("x-watchdog-cap-seconds"),
    ))
    values.update(
        first_event_timeout_s=resolved.first_event_s,
        idle_timeout_s=resolved.idle_s,
        safety_cap_s=resolved.safety_cap_s,
        pre_output_budget_s=resolved.first_event_s,
    )
    sources["pre_output_budget_s"] = sources["first_event_timeout_s"]
    config = replace(baseline, **values)
    _STATE.record({
        "dynamic_config_path": resolve_agy_dynamic_config_env_str(environment),
        "sources": sources,
        **values,
    })
    return config


def config_for_request(
    headers: Mapping[str, str],
) -> StreamResilienceConfig:
    return resolve_resilience_config(headers=headers)


def resolve_first_event_timeout_s() -> float:
    return float(resolve_resilience_config().first_event_timeout_s)


def effective_lossless_ack_timeout_s(
    resilience_config: StreamResilienceConfig,
    chunk_ack_timeout_s: float,
    has_first_chunk: bool,
) -> float:
    if has_first_chunk:
        return chunk_ack_timeout_s
    return max(
        chunk_ack_timeout_s,
        resilience_config.first_event_timeout_s,
        resilience_config.pre_output_budget_s,
    )


def health_fields() -> dict[str, object]:
    return {"stream_deadlines": _STATE.snapshot()}
