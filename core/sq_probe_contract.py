"""Readiness and cancellation contract for one physical quarantine probe."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from math import isfinite
from threading import Event
from typing import Any, Protocol, cast

from core.sq_types import ConfigSnapshot, PairKey, ProbeResult

CANONICAL_PROBE_EFFORT_ORDER: tuple[str, ...] = (
    "off",
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)


class BackendKind(str, Enum):
    """Semantic transport kinds, independent of registry IDs."""

    PASSTHROUGH = "passthrough"
    GIGACHAT_GOPRO_OPENAI = "gigachat_gopro_openai"
    STDIO_RESIDENT = "stdio_resident"
    DROID = "droid"
    OTHER = "other"


class ProbeUnavailable(RuntimeError):
    """No physical attempt: never feed this into backend health history."""


@dataclass(frozen=True, slots=True)
class ProbeTarget:
    """Immutable attempt limits; defaults come from the policy snapshot."""

    pair: PairKey
    backend_kind: str
    enabled: bool
    epoch: int
    deadline_s: float = ConfigSnapshot().probe_deadline_s
    cleanup_s: float = ConfigSnapshot().probe_cleanup_s
    max_tokens: int = ConfigSnapshot().probe_max_tokens
    retries: int = 0
    response_max_bytes: int = ConfigSnapshot().probe_response_max_bytes
    cancel_event: Event = field(default_factory=Event, compare=False, repr=False)

    def __post_init__(self) -> None:
        for name in ("deadline_s", "cleanup_s", "max_tokens", "response_max_bytes"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name}: expected a finite positive value")
            if name in ("max_tokens", "response_max_bytes") and not isinstance(
                value, int
            ):
                raise ValueError(f"{name}: expected an integer")
        if self.retries != 0:
            raise ValueError("retries: probe retries are forbidden")

    def check_cancelled(self) -> None:
        """Cancellation is neutral, including cancellation before dispatch."""
        if self.cancel_event.is_set():
            raise ProbeUnavailable("probe_cancelled")


class ProbeBackendAdapter(Protocol):
    """One attempt; readiness must be checked before acquiring a lease."""

    def ready(self, target: ProbeTarget) -> bool:
        """Legacy injected callables are configured; defaults are unavailable."""
        executor = getattr(self, "_sender", getattr(self, "_runner", None))
        check = getattr(executor, "ready", None)
        return bool(check(target)) if callable(check) else callable(executor)

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult: ...


def is_probe_eligible(target: ProbeTarget) -> bool:
    """Retain the deliberate Droid exclusion using semantic kind identity."""
    return target.enabled and target.backend_kind != BackendKind.DROID.value


def resolve_probe_model(adapter: Any, target: ProbeTarget) -> dict[str, Any]:
    """Resolve current catalog membership before each attempt."""
    if not any(model.id == target.pair.model_id for model in adapter.get_models()):
        raise ProbeUnavailable("probe_model_removed")
    catalog = cast(Mapping[str, Any], adapter._catalog_source())
    models = cast(Mapping[str, Any], catalog.get("models") or {})
    model = models.get(target.pair.model_id)
    if not isinstance(model, dict):
        raise ProbeUnavailable("probe_model_unavailable")
    return cast(dict[str, Any], model)


def _normalize_effort_token(value: str) -> str:
    """Нормализует отключающий effort-токен."""
    stripped = value.strip()
    return "" if stripped.lower() in ("off", "none") else stripped


def _validate_effort_token(value: object) -> str:
    """Проверяет канонический effort-токен."""
    if not isinstance(value, str):
        raise ProbeUnavailable("probe_effort_unavailable")
    stripped = value.strip()
    if stripped.lower() not in CANONICAL_PROBE_EFFORT_ORDER:
        raise ProbeUnavailable("probe_effort_unavailable")
    return stripped


def _select_catalog_effort(raw_efforts: object) -> str:
    """Выбирает минимальный допустимый effort из валидированного каталога."""
    if not isinstance(raw_efforts, (list, tuple)) or not raw_efforts:
        raise ProbeUnavailable("probe_effort_unavailable")
    valid = [
        _validate_effort_token(item)
        for item in cast(list[Any] | tuple[Any, ...], raw_efforts)
    ]
    ranks = {
        token: index for index, token in enumerate(CANONICAL_PROBE_EFFORT_ORDER)
    }
    chosen = min(valid, key=lambda token: ranks[token.lower()])
    return _normalize_effort_token(chosen)


def resolve_probe_effort(model: Mapping[str, Any] | None) -> str:
    """Выбирает минимальный допустимый effort для физического probe."""
    if model is None:
        return ""
    raw_efforts = model.get("efforts")
    if raw_efforts is not None:
        return _select_catalog_effort(raw_efforts)
    default = model.get("default_effort")
    if default is None:
        return ""
    return _normalize_effort_token(_validate_effort_token(default))
