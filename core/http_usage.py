"""HTTP JSON/SSE/error usage routing helpers delegating wire format to core.usage_wire."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

from core.turn_usage import TurnUsage
from core import usage_wire
from core.usage_wire import build_turn_wire_usage

LegacyWireFn = Callable[[object, object, object], dict[str, object]]
CounterFn = Callable[[object], int]
_positive_wire_usage = cast(
    Callable[[object], dict[str, object] | None],
    getattr(usage_wire, "positive_wire_usage"),
)

WIRE_CACHE_CREATION_ENV = "BRIDGE_WIRE_CACHE_CREATION_ENABLED"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _wire_cache_creation_enabled() -> bool:
    """Kill-switch (default `False`): выдавать `cache_creation_input_tokens` на wire.

    Restartless: dynamic_config/env через `core.claude_prompt`, либо явный env
    `BRIDGE_WIRE_CACHE_CREATION_ENABLED` (`1/true/yes/on`). Отсутствие ридера — OFF.
    """
    try:
        from core.claude_prompt import wire_cache_creation_enabled

        if wire_cache_creation_enabled():
            return True
    except Exception:  # noqa: BLE001
        pass
    return (
        os.environ.get(WIRE_CACHE_CREATION_ENV, "").strip().lower()
        in _TRUTHY_ENV_VALUES
    )


@dataclass(frozen=True, slots=True)
class SseUsageMeta:
    """Metadata envelope for the single final OpenAI SSE usage chunk."""

    completion_id: str
    created: int
    shown_model: str
    finish_reason: str | None


def nonstream_wire_usage(
    out: Mapping[str, object], legacy_wire_fn: LegacyWireFn
) -> dict[str, object]:
    """Select canonical TurnUsage wire dict when present, else legacy wire_usage."""
    tu = out.get("turn_usage")
    if isinstance(tu, TurnUsage):
        return build_turn_wire_usage(
            tu, include_cache_creation=_wire_cache_creation_enabled()
        )
    usage = cast(Mapping[str, object], out.get("usage") or {})
    return legacy_wire_fn(
        usage.get("input_tokens", 0),
        usage.get("output_tokens", 0),
        usage.get("cache_read_tokens"),
    )


def sse_usage_chunk(
    out: Mapping[str, object],
    meta: SseUsageMeta,
    legacy_wire_fn: LegacyWireFn,
) -> str | None:
    """Build single final SSE usage chunk (emits observed TurnUsage even if 0/0; skips absent)."""
    tu = out.get("turn_usage")
    wire: dict[str, object] | None = None
    if isinstance(tu, TurnUsage):
        wire = build_turn_wire_usage(
            tu, include_cache_creation=_wire_cache_creation_enabled()
        )
    else:
        out_usage = cast(Mapping[str, object], out.get("usage") or {})
        prompt_toks = out_usage.get("input_tokens", 0)
        compl_toks = out_usage.get("output_tokens", 0)
        if prompt_toks or compl_toks:
            wire = legacy_wire_fn(
                prompt_toks, compl_toks, out_usage.get("cache_read_tokens")
            )
    if wire is None:
        return None
    payload = terminal_chunk_metadata(meta, out)
    payload["usage"] = wire
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def terminal_chunk_metadata(
    meta: SseUsageMeta, out: Mapping[str, object] | None = None
) -> dict[str, object]:
    """Pure terminal SSE envelope before [DONE]; never infer a finish reason.

    Explicit nonempty metadata takes precedence over the output's reason.
    No usage counters are added or changed.
    """
    reason: object = meta.finish_reason
    if not reason and out is not None:
        reason = out.get("finish_reason")
    reason = reason if isinstance(reason, str) and reason else None
    return {
        "id": meta.completion_id,
        "object": "chat.completion.chunk",
        "created": meta.created,
        "model": meta.shown_model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
    }


def error_wire_usage(
    out: Mapping[str, object],
    err_turn_usage: TurnUsage | None = None,
    *,
    legacy_wire_fn: LegacyWireFn,
    counter_fn: CounterFn,
) -> dict[str, object] | None:
    """Select positive-only wire usage for mid-stream error envelopes."""
    out_turn_usage = out.get("turn_usage")
    tu = (
        err_turn_usage
        if isinstance(err_turn_usage, TurnUsage)
        else (out_turn_usage if isinstance(out_turn_usage, TurnUsage) else None)
    )
    if tu is not None:
        wire = build_turn_wire_usage(
            tu, include_cache_creation=_wire_cache_creation_enabled()
        )
        return _positive_wire_usage(wire)
    err_usage = cast(Mapping[str, object], out.get("usage") or {})
    try:
        return _positive_wire_usage(
            legacy_wire_fn(
                counter_fn(err_usage.get("input_tokens")),
                counter_fn(err_usage.get("output_tokens")),
                counter_fn(err_usage.get("cache_read_tokens")),
            )
        )
    except (TypeError, ValueError, AttributeError):
        return None
