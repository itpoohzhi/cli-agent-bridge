"""Scoped, thread-safe observation of the live AGY model catalog."""

from __future__ import annotations

import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from core.agy_anthropic_gate import parse_agy_models_output
from core.agy_models_stream_runner import default_agy_models_runner
from core.capability_cache_policy import is_catalog_observation_stale

EFFORT_SUFFIXES: tuple[str, ...] = ("low", "medium", "high", "xhigh")
_ENV_PREFIX = "AGY_LIVE_CATALOG_"
_BOOL_WORDS = {"1": True, "true": True, "yes": True, "on": True, "0": False, "false": False, "no": False, "off": False}


def normalize_live_catalog(raw_models: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Normalize advertised IDs with deterministic model and effort ordering."""
    collected: dict[str, set[str]] = {}
    for raw_model in raw_models:
        model = raw_model.strip()
        if not model:
            continue
        base, separator, suffix = model.rpartition("-")
        if separator and base and suffix in EFFORT_SUFFIXES:
            levels = collected.setdefault(base, set())
            levels.add(suffix)
        else:
            _ = collected.setdefault(model, set())
    return {model: tuple(level for level in EFFORT_SUFFIXES if level in levels) or ("off",) for model, levels in sorted(collected.items())}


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


def _num(env: Mapping[str, str], name: str, default: float, *, strict: bool = False) -> float:
    try:
        value = float(env.get("AGY_CATALOG_" + name, env.get(_ENV_PREFIX + name, default)))
    except ValueError:
        return default
    return value if math.isfinite(value) and (value > 0 or (not strict and value == 0)) else default


def _flag(env: Mapping[str, str], default: bool) -> bool:
    return _BOOL_WORDS.get(env.get(_ENV_PREFIX + "BG_REFRESH_ENABLED", "").strip().lower(), default)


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
    background_refresh: bool = False
    stale_grace_s: float = 15.0

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, *, default_bg: bool = False) -> CatalogProbeConfig:
        """Read catalog settings; AGY_CATALOG_* overrides legacy aliases."""
        env = os.environ if environ is None else environ
        d = cls()
        return cls(
            positive_ttl_s=_num(env, "TTL_S", d.positive_ttl_s, strict=True), negative_ttl_s=_num(env, "NEGATIVE_TTL_S", d.negative_ttl_s),
            error_ttl_s=_num(env, "ERROR_TTL_S", d.error_ttl_s), circuit_threshold=max(1, int(_num(env, "CIRCUIT_THRESHOLD", d.circuit_threshold, strict=True))),
            circuit_cooldown_s=_num(env, "CIRCUIT_COOLDOWN_S", d.circuit_cooldown_s), runner_timeout_s=_num(env, "RUNNER_TIMEOUT_S", d.runner_timeout_s, strict=True),
            wait_timeout_s=_num(env, "WAIT_TIMEOUT_S", d.wait_timeout_s), max_output_bytes=max(1, int(_num(env, "MAX_OUTPUT_BYTES", d.max_output_bytes, strict=True))),
            max_scopes=max(1, int(_num(env, "MAX_SCOPES", d.max_scopes, strict=True))), background_refresh=_flag(env, default_bg),
            stale_grace_s=_num(env, "STALE_GRACE_S", d.stale_grace_s))


@dataclass(slots=True)
class _ScopeState:
    observation: CatalogObservation | None = None
    last_good: CatalogObservation | None = None
    failures: int = 0
    open_until: float = 0.0
    inflight: bool = False
    waiters: int = 0


def _default_runner(scope: CatalogScope, timeout_s: float, max_output_bytes: int) -> tuple[int, str]:
    if scope.execution_kind != "host":
        return 1, "scoped_docker_runner_unavailable"
    return default_agy_models_runner(timeout_s, max_output_bytes)


class AgyCatalogProbe:
    """Cache scoped observations and serialize probes within each scope."""

    _runner: Callable[[CatalogScope, float, int], tuple[int, str]]
    _clock: Callable[[], float]
    _config: CatalogProbeConfig
    _condition: threading.Condition
    _closed: bool
    _states: OrderedDict[CatalogScope, _ScopeState]
    _threads: set[threading.Thread]

    def __init__(self, runner: Callable[[CatalogScope, float, int], tuple[int, str]] | None = None, clock: Callable[[], float] = time.monotonic, config: CatalogProbeConfig | None = None) -> None:
        self._runner = runner if runner is not None else _default_runner
        self._clock = clock
        self._config = config if config is not None else CatalogProbeConfig()
        if self._config.max_scopes < 1:
            raise ValueError("max_scopes must be positive")
        if self._config.circuit_threshold < 1:
            raise ValueError("circuit_threshold must be positive")
        self._condition = threading.Condition()
        self._states = OrderedDict()
        self._closed = False
        self._threads = set()

    def get(self, scope: CatalogScope, *, force: bool = False) -> CatalogObservation:
        """Return a cached result or perform one scoped probe outside the lock."""
        if self._config.background_refresh and not force:
            return self._background(scope)[0]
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
        return self._refresh(scope, state)

    def get_stale_observation(self, scope: CatalogScope) -> CatalogObservation | None:
        """Return the last successful view only while its grace window is valid."""
        with self._condition:
            state = self._states.get(scope)
            obs = state.last_good if state is not None else None
            if obs is None:
                return None
            expired, within_grace = is_catalog_observation_stale(obs.observed_at, self._clock(), self._config.positive_ttl_s, self._config.stale_grace_s)
            if expired and not within_grace:
                return None
            return self._unavailable(obs, "stale_while_revalidate")

    def warm_up(self, scope: CatalogScope) -> bool:
        """Start a non-blocking background refresh; True if one was started."""
        return self._background(scope)[1]

    def close(self, timeout_s: float | None = None) -> None:
        """Stop scheduling refreshes and wait (bounded) for active ones."""
        with self._condition:
            self._closed = True
            threads = tuple(self._threads)
        deadline = time.monotonic() + (self._config.wait_timeout_s if timeout_s is None else timeout_s)
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))

    def _background(self, scope: CatalogScope) -> tuple[CatalogObservation, bool]:
        """Serve the cached view; start at most one refresh, never block."""
        with self._condition:
            state = self._state_for(scope)
            if state is None:
                return self._unavailable(None, "scope_capacity_exhausted"), False
            ready = self._cached(state)
            if ready is not None:
                return ready, False
            started = self._start_refresh(scope, state)
            obs = state.observation
            if obs is not None and obs.status == "ok":
                expired, within_grace = is_catalog_observation_stale(obs.observed_at, self._clock(), self._config.positive_ttl_s, self._config.stale_grace_s)
                if expired and not within_grace:
                    obs = self._unavailable(obs, "catalog_expired")
            return obs or self._unavailable(None, "warming_up"), started

    def _start_refresh(self, scope: CatalogScope, state: _ScopeState) -> bool:
        if self._closed or state.inflight:
            return False
        thread = threading.Thread(target=self._refresh, args=(scope, state), daemon=True)
        state.inflight = True
        self._threads.add(thread)
        try:
            thread.start()
        except RuntimeError:
            self._threads.discard(thread)
            state.inflight = False
            return False
        return True

    def _refresh(self, scope: CatalogScope, state: _ScopeState) -> CatalogObservation:
        """Probe outside the lock, record the result, release the scope."""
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
                    self._threads.discard(threading.current_thread())
                    self._condition.notify_all()

    def _state_for(self, scope: CatalogScope) -> _ScopeState | None:
        state = self._states.get(scope)
        if state is not None:
            self._states.move_to_end(scope)
            return state
        if len(self._states) >= self._config.max_scopes:
            victim = next((key for key, item in self._states.items() if not item.inflight and not item.waiters), None)
            if victim is None:
                return None
            del self._states[victim]
        state = _ScopeState()
        self._states[scope] = state
        return state

    def _cached(self, state: _ScopeState, *, usable: bool = True) -> CatalogObservation | None:
        now, obs = self._clock(), state.observation
        if usable and obs is not None and obs.expires_at > now:
            return obs
        if state.open_until > now:
            return self._unavailable(obs, "circuit_open")
        return None

    def _ready_observation(self, state: _ScopeState, force: bool) -> CatalogObservation | None:
        deadline = time.monotonic() + self._config.wait_timeout_s
        waited = False
        while state.inflight:
            waited = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._unavailable(state.observation, "probe_wait_timeout")
            _ = self._condition.wait(remaining)
        return self._cached(state, usable=waited or not force)

    def _unavailable(self, previous: CatalogObservation | None, reason: str) -> CatalogObservation:
        now = self._clock()
        if previous is not None and previous.status in ("ok", "stale"):
            return CatalogObservation("stale", previous.efforts_by_model, previous.observed_at, min(previous.expires_at, now), reason)
        return CatalogObservation("error", MappingProxyType({}), now, now, reason)

    def _error(self, reason: str, *, negative: bool = False) -> CatalogObservation:
        now, cfg = self._clock(), self._config
        ttl = cfg.negative_ttl_s if negative else cfg.error_ttl_s
        return CatalogObservation("error", MappingProxyType({}), now, now + ttl, reason)

    def _observe(self, scope: CatalogScope) -> CatalogObservation:
        cfg = self._config
        try:
            rc, output = self._runner(scope, cfg.runner_timeout_s, cfg.max_output_bytes)
            if rc != 0:
                return self._error(output if output == "scoped_docker_runner_unavailable" else "catalog_runner_failed")
            if len(output.encode("utf-8")) > cfg.max_output_bytes:
                return self._error("catalog_output_too_large")
            models = normalize_live_catalog(parse_agy_models_output(output))
            if not models:
                return self._error("empty_or_unparseable_catalog", negative=True)
            now = self._clock()
            return CatalogObservation("ok", MappingProxyType(models), now, now + cfg.positive_ttl_s)
        except Exception:
            return self._error("catalog_probe_exception")

    def _record(self, state: _ScopeState, observation: CatalogObservation) -> None:
        state.observation = observation
        if observation.status == "ok":
            state.last_good = observation
            state.failures, state.open_until = 0, 0.0
            return
        state.failures += 1
        if state.failures >= self._config.circuit_threshold:
            state.open_until = self._clock() + self._config.circuit_cooldown_s
