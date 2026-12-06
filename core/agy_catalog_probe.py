"""Scoped, thread-safe observation of the live AGY model catalog."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from core.agy_anthropic_gate import parse_agy_models_output
from core.agy_models_stream_runner import default_agy_models_runner

EFFORT_SUFFIXES: tuple[str, ...] = ("low", "medium", "high", "xhigh")


def normalize_live_catalog(
    raw_models: Iterable[str],
) -> dict[str, tuple[str, ...]]:
    """Normalize advertised IDs with deterministic model and effort ordering."""
    collected: dict[str, set[str]] = {}
    for raw_model in raw_models:
        model = raw_model.strip()
        if not model:
            continue
        base, separator, suffix = model.rpartition("-")
        if separator and base and suffix in EFFORT_SUFFIXES:
            collected.setdefault(base, set()).add(suffix)
        else:
            collected.setdefault(model, set())
    return {
        model: tuple(level for level in EFFORT_SUFFIXES if level in levels)
        or ("off",)
        for model, levels in sorted(collected.items())
    }


@dataclass(frozen=True, slots=True)
class CatalogScope:
    execution_kind: Literal["host", "docker"]
    slot_id: str | None
    binary_fingerprint: str
    config_generation: str


@dataclass(frozen=True, slots=True)
class CatalogObservation:
    status: Literal["ok", "error", "stale"]
    efforts_by_model: Mapping[str, tuple[str, ...]]
    observed_at: float
    expires_at: float
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogProbeConfig:
    positive_ttl_s: float = 60.0
    negative_ttl_s: float = 15.0
    error_ttl_s: float = 5.0
    circuit_threshold: int = 3
    circuit_cooldown_s: float = 30.0
    runner_timeout_s: float = 5.0
    wait_timeout_s: float = 6.0
    max_output_bytes: int = 1048576
    max_scopes: int = 64


@dataclass(slots=True)
class _ScopeState:
    observation: CatalogObservation | None = None
    failures: int = 0
    open_until: float = 0.0
    inflight: bool = False
    waiters: int = 0


def _default_runner(
    scope: CatalogScope, timeout_s: float, max_output_bytes: int
) -> tuple[int, str]:
    if scope.execution_kind != "host":
        return 1, "scoped_docker_runner_unavailable"
    return default_agy_models_runner(timeout_s, max_output_bytes)


class AgyCatalogProbe:
    """Cache scoped observations and serialize probes within each scope."""

    def __init__(
        self,
        runner: Callable[[CatalogScope, float, int], tuple[int, str]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        config: CatalogProbeConfig | None = None,
    ) -> None:
        self._runner = runner if runner is not None else _default_runner
        self._clock = clock
        self._config = config if config is not None else CatalogProbeConfig()
        if self._config.max_scopes < 1:
            raise ValueError("max_scopes must be positive")
        if self._config.circuit_threshold < 1:
            raise ValueError("circuit_threshold must be positive")
        self._condition = threading.Condition()
        self._states: OrderedDict[CatalogScope, _ScopeState] = OrderedDict()

    def get(
        self, scope: CatalogScope, *, force: bool = False
    ) -> CatalogObservation:
        """Return a cached result or perform one scoped probe outside the lock."""
        with self._condition:
            state = self._state_for(scope)
            if state is None:
                return self._unavailable(None, "scope_capacity_exhausted")
            state.waiters += 1
            try:
                ready = self._ready_observation(state, force)
            finally:
                state.waiters -= 1
            if ready is not None:
                return ready
            state.inflight = True
        observation: CatalogObservation | None = None
        try:
            observation = self._observe(scope)
            return observation
        finally:
            with self._condition:
                try:
                    if observation is not None:
                        self._record(state, observation)
                finally:
                    state.inflight = False
                    self._condition.notify_all()

    def _state_for(self, scope: CatalogScope) -> _ScopeState | None:
        state = self._states.get(scope)
        if state is not None:
            self._states.move_to_end(scope)
            return state
        if len(self._states) >= self._config.max_scopes:
            victim = next(
                (
                    key
                    for key, candidate in self._states.items()
                    if not candidate.inflight and not candidate.waiters
                ),
                None,
            )
            if victim is None:
                return None
            del self._states[victim]
        state = _ScopeState()
        self._states[scope] = state
        return state

    def _ready_observation(
        self, state: _ScopeState, force: bool
    ) -> CatalogObservation | None:
        deadline = time.monotonic() + self._config.wait_timeout_s
        waited = False
        while state.inflight:
            waited = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._unavailable(state.observation, "probe_wait_timeout")
            self._condition.wait(remaining)
        now = self._clock()
        observation = state.observation
        if (
            observation is not None
            and observation.expires_at > now
            and (not force or waited)
        ):
            return observation
        if state.open_until > now:
            return self._unavailable(observation, "circuit_open")
        return None

    def _unavailable(
        self, previous: CatalogObservation | None, reason: str
    ) -> CatalogObservation:
        now = self._clock()
        if previous is not None and previous.status in ("ok", "stale"):
            return CatalogObservation(
                "stale",
                previous.efforts_by_model,
                previous.observed_at,
                min(previous.expires_at, now),
                reason,
            )
        return CatalogObservation(
            "error", MappingProxyType({}), now, now, reason
        )

    def _error(self, reason: str, *, negative: bool = False) -> CatalogObservation:
        now = self._clock()
        ttl = (
            self._config.negative_ttl_s
            if negative
            else self._config.error_ttl_s
        )
        return CatalogObservation(
            "error", MappingProxyType({}), now, now + ttl, reason
        )

    def _observe(self, scope: CatalogScope) -> CatalogObservation:
        try:
            rc, output = self._runner(
                scope,
                self._config.runner_timeout_s,
                self._config.max_output_bytes,
            )
            if rc != 0:
                reason = (
                    "scoped_docker_runner_unavailable"
                    if output == "scoped_docker_runner_unavailable"
                    else "catalog_runner_failed"
                )
                return self._error(reason)
            if len(output.encode("utf-8")) > self._config.max_output_bytes:
                return self._error("catalog_output_too_large")
            models = normalize_live_catalog(parse_agy_models_output(output))
            if not models:
                return self._error("empty_or_unparseable_catalog", negative=True)
            now = self._clock()
            return CatalogObservation(
                "ok",
                MappingProxyType(models),
                now,
                now + self._config.positive_ttl_s,
            )
        except Exception:
            return self._error("catalog_probe_exception")

    def _record(
        self, state: _ScopeState, observation: CatalogObservation
    ) -> None:
        state.observation = observation
        if observation.status == "ok":
            state.failures = 0
            state.open_until = 0.0
        else:
            state.failures += 1
            if state.failures >= self._config.circuit_threshold:
                state.open_until = (
                    self._clock() + self._config.circuit_cooldown_s
                )
