"""Pure route-aware output budget policy; no transport or provider dependencies.

Defaults are read per call from BRIDGE_DEFAULT_SAFETY_MARGIN,
BRIDGE_DEFAULT_OUTPUT_CAP, BRIDGE_COMPACTION_OUTPUT_DEFAULT and
BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP. Keyword options override environment defaults.
Only exact/tokenizer bounds authorize uncapped route defaults; other provenance
uses the conservative unknown-bound cap. Opt-out affects injection, not admission.
"""

from __future__ import annotations

# pyright: strict

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypedDict, Unpack, cast

# Headroom for JSON/message framing and tokenizer rounding, below 32K windows.
DEFAULT_SAFETY_MARGIN = 1024
# Configurable route/compaction caps; admission still clamps these to headroom.
DEFAULT_OUTPUT_CAP = 65536

_ALIASES = ("max_tokens", "max_completion_tokens")


class OutputBudgetOptions(TypedDict, total=False):
    context_window: int | None
    route_output_cap: int | None
    input_upper_bound: int | None
    bound_provenance: str
    safety_margin: int | None
    is_compaction: bool
    output_field: str
    disable_injection: bool
    default_output_cap: int
    compaction_output_default: int
    unknown_bound_output_cap: int
    sizing_decision: object


@dataclass(frozen=True, slots=True)
class OutputBudgetDecision:
    payload: dict[str, object]
    effective_output_limit: int | None
    error_code: str | None
    error_message: str | None
    provenance: str


@dataclass(frozen=True, slots=True)
class _Settings:
    context: int | None
    route: int
    bound: int | None
    margin: int
    compact: int | None
    unknown: int
    provenance: str
    field: str
    disabled: bool


def _mapping(value: object) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        return cast(Mapping[str, object], value)
    return {}


def _number(value: object, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError("invalid output budget option: expected integer in range")
    return value


def _default(options: OutputBudgetOptions, key: str, env: str) -> int:
    value = cast(Mapping[str, object], options).get(key)
    if value is not None:
        return _number(value, minimum=0 if key == "safety_margin" else 1)
    return _number(
        int(
            os.environ.get(
                env,
                str(
                    DEFAULT_SAFETY_MARGIN
                    if key == "safety_margin"
                    else DEFAULT_OUTPUT_CAP
                ),
            )
        ),
        minimum=0 if key == "safety_margin" else 1,
    )


def _sizing_tokens(raw: object) -> tuple[int | None, int | None]:
    if raw is None:
        return None, None
    mode: object = getattr(raw, "mode", None)
    if mode not in (None, "enforce"):
        return None, None
    decision: object = getattr(raw, "applied", raw) if mode == "enforce" else raw
    tokens: object = getattr(decision, "tokens", None)
    if tokens is None:
        return None, None
    ctx: object = getattr(tokens, "effective_context_window", None)
    out: object = getattr(tokens, "max_output_tokens", None)
    return (
        None if ctx is None else _number(ctx),
        None if out is None else _number(out),
    )


def _settings(options: OutputBudgetOptions, payload: Mapping[str, object]) -> _Settings:
    context, bound = options.get("context_window"), options.get("input_upper_bound")
    field = options.get("output_field", "max_tokens")
    if field not in _ALIASES:
        raise ValueError("invalid output budget option: unsupported output_field")
    metadata = _mapping(payload.get("metadata"))
    disabled = options.get("disable_injection", False) or any(
        metadata.get(key) is True
        for key in ("disable_injection", "disable_output_budget_injection")
    )
    route = options.get("route_output_cap")
    s_ctx, s_out = _sizing_tokens(options.get("sizing_decision"))
    if s_ctx is not None:
        context = s_ctx
    elif context is not None:
        context = _number(context)
    margin = _default(options, "safety_margin", "BRIDGE_DEFAULT_SAFETY_MARGIN")
    if options.get("safety_margin") is None and "BRIDGE_DEFAULT_SAFETY_MARGIN" not in os.environ:
        margin = (
            min(DEFAULT_SAFETY_MARGIN, max(0, context // 8))
            if context is not None
            else DEFAULT_SAFETY_MARGIN
        )
    if s_out is not None:
        route_cap = s_out
    elif route is None:
        route_cap = _default(options, "default_output_cap", "BRIDGE_DEFAULT_OUTPUT_CAP")
    else:
        route_cap = _number(route)
    return _Settings(
        context,
        route_cap,
        None if bound is None else _number(bound, minimum=0),
        margin,
        _default(
            options, "compaction_output_default", "BRIDGE_COMPACTION_OUTPUT_DEFAULT"
        )
        if options.get("is_compaction", False)
        else None,
        _default(
            options, "unknown_bound_output_cap", "BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP"
        ),
        options.get("bound_provenance", "unknown").strip().lower(),
        field,
        disabled,
    )


def _explicit(payload: Mapping[str, object]) -> int | None:
    limits: list[int] = []
    for source in (payload, _mapping(payload.get("extra_body"))):
        for field in _ALIASES:
            value = source.get(field)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("Output limits must be positive integers.")
            limits.append(value)
    return min(limits) if limits else None


def _headroom(settings: _Settings) -> int | None:
    if settings.provenance in ("unknown", "none", ""):
        return None
    if settings.context is None or settings.bound is None:
        return None
    return settings.context - settings.bound - settings.margin


def _normalize(
    payload: Mapping[str, object], field: str, limit: int | None
) -> dict[str, object]:
    cleaned = {key: value for key, value in payload.items() if key not in _ALIASES}
    extra = payload.get("extra_body")
    if isinstance(extra, Mapping):
        cleaned["extra_body"] = {
            key: value
            for key, value in _mapping(payload.get("extra_body")).items()
            if key not in _ALIASES
        }
    if limit is not None:
        cleaned[field] = limit
    return cleaned


def _limit(
    settings: _Settings, explicit: int | None, available: int | None
) -> int | None:
    caps = [settings.route]
    if settings.context is not None:
        caps.append(settings.context)
    if settings.compact is not None:
        caps.append(settings.compact)
    if settings.bound is None or settings.provenance not in ("exact", "tokenizer"):
        caps.append(settings.unknown)
    if available is not None:
        caps.append(available)
    if explicit is not None:
        caps.append(explicit)
    return None if settings.disabled and explicit is None else min(caps)


def resolve_output_budget(
    payload: Mapping[str, object], **options: Unpack[OutputBudgetOptions]
) -> OutputBudgetDecision:
    """Normalize aliases and enforce output/headroom caps on a request copy.

    Invalid client limits return a decision; invalid configuration raises
    ValueError. Provenance records the supplied bound source and is stable
    under repeated normalization with the same options.
    """
    settings = _settings(options, payload)
    try:
        explicit = _explicit(payload)
    except ValueError as exc:
        return OutputBudgetDecision(
            dict(payload), None, "invalid_output_limit", str(exc), settings.provenance
        )
    available = _headroom(settings)
    if available is not None and available <= 0:
        return OutputBudgetDecision(
            dict(payload),
            None,
            "context_budget_exhausted",
            "Input and safety margin exhaust the context window.",
            settings.provenance,
        )
    limit = _limit(settings, explicit, available)
    return OutputBudgetDecision(
        _normalize(payload, settings.field, limit),
        limit,
        None,
        None,
        settings.provenance,
    )
