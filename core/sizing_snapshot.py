# pyright: strict
"""Загрузка каталога и атомарная публикация лимитов маршрутов."""

import logging
import os
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from threading import Lock
from typing import cast

from core.model_sizing import (
    BodyCaps, ByteCaps, FrameCaps, OutputCaps, RetentionEnvelope, TransportProfile, WireEnvelope,
    LimitFact, MemoryProfile, ModelCapabilities, TokenLimits, TokenPolicy, AttemptSizing, RouteKey,
    RouteSizing, SizingDecision, SizingSnapshot, build_model_sizing, build_snapshot, compute_slot_rss_bytes, resolve_model_sizing,
)
from core.runtime_env import ConfigSnapshotError, read_config_snapshot  # pyright: ignore[reportUnknownVariableType]
from core.sizing_reservation import HostMemoryBudget, SizingReservationLedger, get_default_ledger

active_attempt_sizing: ContextVar[AttemptSizing | None] = ContextVar("active_attempt_sizing", default=None)

_Document = Mapping[str, object]
_MIB = 1024**2
_BASIS_POINTS = 10_000
_UNKNOWN_FACT = LimitFact(None, "unknown")
_UNKNOWN = ModelCapabilities(_UNKNOWN_FACT, _UNKNOWN_FACT, _UNKNOWN_FACT, _BASIS_POINTS, "omit")
_DEFAULT_MEMORY = MemoryProfile(64 * _MIB, 3, 1250)
_DEFAULT_TOKENS = TokenPolicy(128_000, 32_000, 16_384)


@dataclass(frozen=True, slots=True)
class MemoryBudget:
    """Параметры общего бюджета памяти для потребителей снимка."""

    limit_bytes: int = 16 * 1024**3
    shared_bytes: int = 256 * _MIB
    rss_budget_milli: int = 800


@dataclass(frozen=True, slots=True)
class FleetSizingSnapshot(SizingSnapshot):
    """Индекс маршрутов с резервным решением и бюджетом того же поколения."""

    unknown: SizingDecision
    memory_budget: MemoryBudget


def build_legacy_decision() -> SizingDecision:
    """Собрать прежние ограничения транспорта и ответа."""
    byte_caps = ByteCaps(
        FrameCaps(4 * _MIB, 4 * _MIB),
        OutputCaps(4 * _MIB, 16 * _MIB, 8 * _MIB),
        BodyCaps(16 * _MIB, 16 * _MIB),
    )
    context = _DEFAULT_TOKENS.unknown_context
    output = 65_536
    return SizingDecision(
        TokenLimits(context, output, context - output), byte_caps, "omit",
        compute_slot_rss_bytes(byte_caps, _DEFAULT_MEMORY), None,
    )


_LEGACY = build_legacy_decision()
_UNKNOWN_LEGACY = replace(_LEGACY, source=_UNKNOWN)
_DEFAULT_BUDGET = MemoryBudget()


def _read_dynamic(environ: Mapping[str, str]) -> _Document:
    path = environ.get("BRIDGE_DYNAMIC_CONFIG_PATH") or os.path.expanduser("~/.config/cli-agent-bridge/dynamic_config.json")
    err: Exception | None = None
    try:
        if (data := cast("_Document | None", read_config_snapshot(path))) is not None:
            return data
    except ConfigSnapshotError as exc:
        err = exc
    try:
        _ = os.lstat(path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        err = err or exc
    logging.getLogger(__name__).warning("Не удалось прочитать динамическую конфигурацию sizing: %s", err or path)
    raise ValueError(f"dynamic_config_unreadable: {err or path}") from err


def _number(config: _Document, suffix: str, default: int, minimum: int = 1) -> int:
    key = f"BRIDGE_SIZING_{suffix}"
    value = config.get(key, default)
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            raise ValueError(f"invalid {key}") from None
    if type(value) is not int or value < minimum:
        raise ValueError(f"invalid {key}")
    return value


def _profiles(config: _Document) -> tuple[TransportProfile, TokenPolicy, MemoryProfile]:
    frame = _number(config, "FLOOR_FRAME_BYTES", 4 * _MIB)
    queue = _number(config, "FLOOR_QUEUE_BYTES", 8 * _MIB)
    agg = _number(config, "FLOOR_AGG_BYTES", 16 * _MIB)
    ceiling_in = _number(config, "CEILING_IN_BYTES", 64 * _MIB)
    ceiling_out = _number(config, "CEILING_OUT_BYTES", 256 * _MIB)
    wire = WireEnvelope(
        _number(config, "IN_MILLI_BPT", 8000), _number(config, "OUT_MILLI_BPT", 256_000), 0, 0
    )
    floor = ByteCaps(FrameCaps(frame, frame), OutputCaps(queue, agg, agg), BodyCaps(frame, agg))
    ceiling = ByteCaps(
        FrameCaps(ceiling_in, ceiling_out),
        OutputCaps(ceiling_out, ceiling_out, ceiling_out),
        BodyCaps(ceiling_in, ceiling_out),
    )
    transport = TransportProfile(wire, RetentionEnvelope(0, 1000, 0), floor, ceiling)
    tokens = TokenPolicy(
        _number(config, "UNKNOWN_CONTEXT", _DEFAULT_TOKENS.unknown_context),
        _number(config, "UNKNOWN_OUTPUT", _DEFAULT_TOKENS.unknown_output),
        _number(config, "RESERVE_TOKENS", _DEFAULT_TOKENS.reserve_tokens, 0),
    )
    memory = MemoryProfile(
        _number(config, "BASE_RSS_BYTES", _DEFAULT_MEMORY.base_rss_bytes, 0),
        _number(config, "COPY_FACTOR", _DEFAULT_MEMORY.copy_factor),
        _number(config, "MARGIN_MILLI", _DEFAULT_MEMORY.margin_milli, minimum=1000),
    )
    return transport, tokens, memory


def _memory_budget(config: _Document) -> MemoryBudget:
    budget = MemoryBudget(
        _number(config, "MEM_LIMIT_BYTES", _DEFAULT_BUDGET.limit_bytes),
        _number(config, "MEM_SHARED_BYTES", _DEFAULT_BUDGET.shared_bytes, 0),
        _number(config, "RSS_BUDGET_MILLI", _DEFAULT_BUDGET.rss_budget_milli),
    )
    if budget.rss_budget_milli > 800:
        raise ValueError("RSS_BUDGET_MILLI cannot exceed 800")
    if budget.shared_bytes > budget.limit_bytes:
        raise ValueError("invalid sizing memory budget")
    return budget


def _model_rows(models: object) -> Iterator[tuple[object, object]]:
    if isinstance(models, list):
        yield from ((None, row) for row in cast(list[object], models))
    elif isinstance(models, Mapping):
        yield from cast(Mapping[object, object], models).items()
    else:
        raise ValueError("invalid fleet models")


def _document(raw: object) -> _Document:
    if not isinstance(raw, Mapping):
        raise ValueError("invalid fleet model or route")
    return cast(_Document, raw)


def _route_key(key: object, row: _Document) -> RouteKey:
    backend: object = None
    model: object = key
    if isinstance(key, tuple) and len(cast(tuple[object, ...], key)) == 2:
        backend, model = cast(tuple[object, object], key)
    backend, model = row.get("backend", backend), row.get("id", model)
    if not isinstance(backend, str) or not backend.strip():
        raise ValueError("invalid fleet model backend")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("invalid fleet model id")
    return backend, model


def _routed_rows(key: RouteKey, row: _Document) -> Iterator[tuple[RouteKey, _Document]]:
    routing = _document(row.get("routing") or {})
    primary = False
    for _, raw in _model_rows(routing.get("routes") or []):
        route = _document(raw)
        route_key = _route_key(None, {"id": key[1], "backend": route.get("backend")})
        primary |= route_key[0].strip().lower() == key[0].strip().lower()
        yield route_key, {**row, **route}
    if not primary:
        yield key, row


def _fact(row: _Document, field: str) -> LimitFact:
    value = row.get(field)
    if value is None:
        return _UNKNOWN_FACT
    if type(value) is not int or value <= 0:
        raise ValueError(f"invalid fleet model {field}")
    return LimitFact(value, "provisional")


def _capabilities(row: _Document) -> ModelCapabilities:
    bp = row.get("effective_context_bp", _BASIS_POINTS)
    inject = row.get("output_budget_injection", False)
    if type(bp) is not int or not 0 < bp <= _BASIS_POINTS:
        raise ValueError("invalid fleet model effective_context_bp")
    if not isinstance(inject, bool):
        raise ValueError("invalid fleet model output_budget_injection")
    return ModelCapabilities(
        _fact(row, "context_window"), _fact(row, "max_tokens"), _fact(row, "safe_input_tokens"),
        bp, "inject" if inject else "omit",
    )


def _routes(
    fleet: _Document, profiles: tuple[TransportProfile, TokenPolicy, MemoryProfile] | None
) -> Iterator[tuple[RouteKey, RouteSizing]]:
    for key, raw in _model_rows(fleet.get("models")):
        row = _document(raw)
        for route_key, fields in _routed_rows(_route_key(key, row), row):
            caps = _capabilities(fields)
            candidate = None if profiles is None else build_model_sizing(caps, *profiles)
            yield route_key, RouteSizing(_LEGACY, candidate)


def build_snapshot_from_fleet(
    fleet_doc: _Document, generation: int, environ: Mapping[str, str] | None = None,
    dynamic_config: _Document | None = None,
) -> FleetSizingSnapshot:
    """Рассчитать и проверить единый снимок каталога и конфигурации."""
    env = dict(os.environ if environ is None else environ)
    dynamic = _read_dynamic(env) if dynamic_config is None else dynamic_config
    config = {**env, **dynamic}
    mode = config.get("BRIDGE_MODEL_SIZING_MODE", "off")
    if mode not in ("off", "shadow", "enforce"):
        raise ValueError("invalid BRIDGE_MODEL_SIZING_MODE")
    profiles = None if mode == "off" else _profiles(config)
    snapshot = build_snapshot(generation, mode, _routes(fleet_doc, profiles))
    unknown = _UNKNOWN_LEGACY if profiles is None else build_model_sizing(_UNKNOWN, *profiles)
    budget = _DEFAULT_BUDGET if mode == "off" else _memory_budget(config)
    return FleetSizingSnapshot(generation, mode, snapshot.routes, unknown, budget)


_DEFAULT_UNKNOWN = build_model_sizing(_UNKNOWN, *_profiles({}))


class SizingSnapshotStore:
    """Публикует указатель целиком и закрепляет одно поколение за попыткой."""

    def __init__(
        self, initial: SizingSnapshot | None = None, *, ledger: SizingReservationLedger | None = None,
    ) -> None:
        self._lock = Lock()
        self._ledger = ledger
        self._snapshot = build_snapshot(0, "off", ()) if initial is None else initial

    def current(self) -> SizingSnapshot:
        return self._snapshot

    def publish(self, snapshot: SizingSnapshot) -> None:
        with self._lock:
            self._publish_locked(snapshot)

    def _publish_locked(self, snapshot: SizingSnapshot) -> None:
        if snapshot.generation <= self._snapshot.generation:
            raise ValueError("non-monotonic sizing snapshot generation")
        if self._ledger is not None and isinstance(snapshot, FleetSizingSnapshot):
            budget = snapshot.memory_budget
            self._ledger.update_budget(HostMemoryBudget(budget.limit_bytes, budget.shared_bytes, budget.rss_budget_milli))
        self._snapshot = snapshot

    def publish_mode_off(self) -> SizingSnapshot:
        """Переключить на прежние лимиты без чтения и проверки конфигурации."""
        with self._lock:
            snapshot = self._snapshot
            self._snapshot = replace(snapshot, mode="off", generation=snapshot.generation + 1)
            return self._snapshot

    def resolve(self, key: RouteKey) -> AttemptSizing:
        snapshot = self.current()
        found = resolve_model_sizing(snapshot, key)
        if found is not None:
            return found
        candidate = snapshot.unknown if isinstance(snapshot, FleetSizingSnapshot) else _DEFAULT_UNKNOWN
        mode = snapshot.mode
        applied = candidate if mode == "enforce" else _UNKNOWN_LEGACY
        shadow = candidate if mode == "shadow" else None
        return AttemptSizing(snapshot.generation, mode, applied, shadow)

    def reload_from_fleet(
        self, fleet_doc: _Document, environ: Mapping[str, str] | None = None,
        dynamic_config: _Document | None = None,
    ) -> FleetSizingSnapshot:
        """Рассчитать и опубликовать следующее поколение снимка."""
        with self._lock:
            generation = self._snapshot.generation + 1
            snapshot = build_snapshot_from_fleet(fleet_doc, generation, environ, dynamic_config)
            self._publish_locked(snapshot)
            return snapshot


_DEFAULT_STORE = SizingSnapshotStore(ledger=get_default_ledger())


def get_default_store() -> SizingSnapshotStore:
    return _DEFAULT_STORE


def resolve_attempt_sizing(
    backend_id: str, model_id: str, *, store: SizingSnapshotStore | None = None,
) -> AttemptSizing:
    return (get_default_store() if store is None else store).resolve((backend_id, model_id))
