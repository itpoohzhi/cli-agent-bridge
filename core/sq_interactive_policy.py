"""Ограниченный fail-closed bypass карантина для interactive-запросов."""

from __future__ import annotations

import logging
import math
import os
import time
from collections import OrderedDict, deque
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from threading import RLock
from typing import TYPE_CHECKING, Literal, cast
from weakref import WeakKeyDictionary

from core.request_id import current_request_id
from core.runtime_env import ConfigSnapshotError, read_config_snapshot  # pyright: ignore[reportUnknownVariableType]
from core.sq_composition import SUCCESS_HOOKS, get_runtime
from core.sq_types import PairKey

if TYPE_CHECKING:
    from core.http_post_routing import PostRoute

FLAG = "BRIDGE_SLIDING_QUARANTINE_INTERACTIVE_BYPASS_ENABLED"
MAX_REQUESTS = "BRIDGE_SQ_INTERACTIVE_BYPASS_MAX_REQUESTS"
WINDOW_S = "BRIDGE_SQ_INTERACTIVE_BYPASS_WINDOW_S"
_LOG = logging.getLogger(__name__)
_Environ = Mapping[str, str] | None


def _get(obj: object, name: str, *args: object, call: bool = False) -> object:
    attr = cast("object", getattr(obj, name, None))
    if call:
        return attr(*args) if callable(attr) else None
    return attr


def _header(headers: object, name: str) -> object:
    items = cast("Iterable[tuple[str, object]]", _get(headers, "items", call=True) or ())
    return next((v for k, v in items if k.lower() == name), None)


def client_kind(headers: object) -> Literal["interactive", "automated", "unknown"]:
    """Отличает interactive-клиента от автоматического; нечитаемые заголовки закрыты."""
    if not all(callable(getattr(headers, m, None)) for m in ("get", "items")):
        return "unknown"
    value = _header(headers, "x-subagent-id")
    return "interactive" if value is None or not str(value).strip() else "automated"


def _snapshot(name: str) -> object:
    path = os.environ.get("BRIDGE_DYNAMIC_CONFIG_PATH") or os.path.expanduser(
        "~/.config/cli-agent-bridge/dynamic_config.json"
    )
    try:
        data = cast("Mapping[str, object] | None", read_config_snapshot(path))
    except ConfigSnapshotError:
        return None
    return None if data is None else data.get(name)


def interactive_bypass_enabled(environ: _Environ = None) -> bool:
    """Читает opt-in: env > dynamic config (строгий bool) > False; ошибки закрывают bypass."""
    env = os.environ if environ is None else environ
    if FLAG in env:
        return env[FLAG].strip().lower() in {"1", "true", "yes", "on"}
    return _snapshot(FLAG) is True


def _number(name: str, bounds: tuple[float, float, float], environ: _Environ) -> float:
    default, low, high = bounds
    env = os.environ if environ is None else environ
    raw = env[name] if name in env else _snapshot(name)
    try:
        value = default if isinstance(raw, bool) else float(cast("float", raw))
    except (TypeError, ValueError, OverflowError):
        return default
    return min(high, max(low, value)) if math.isfinite(value) else default


def interactive_bypass_max_requests(environ: _Environ = None) -> int:
    """Возвращает ограниченный предел попыток bypass на модель."""
    return int(_number(MAX_REQUESTS, (8.0, 1.0, 1000.0), environ))


def interactive_bypass_window_s(environ: _Environ = None) -> float:
    """Возвращает ограниченное окно скользящего лимита в секундах."""
    return _number(WINDOW_S, (60.0, 1.0, 3600.0), environ)


_MAX_ACTIVE_MODELS = 256
_MAX_OBS_RIDS = 512
_MAX_VERSION_MODELS = 512
_STALE = -1  # версия, которую CAS-reset никогда не примет (наблюдение до полного reset)
_Grant = tuple[str, str]
_Obs = tuple[int, int]  # (reset_epoch, version модели на момент ingress/гранта)
# Наблюдение бюджета per-request-контекст: {model: (reset_epoch, ver)}; dict копируется при записи.
_REQ_OBS: ContextVar[dict[str, _Obs] | None] = ContextVar("sq_interactive_req_obs", default=None)


def _prune(grants: deque[float], now: float, window: float) -> None:
    while grants and now - grants[0] >= window:
        _ = grants.popleft()


class _InteractiveBypassLimiter:
    """Единственный владелец sliding-window бюджетов и грантов per-ingress."""

    def __init__(self) -> None:
        self._lock: RLock = RLock()
        self._routes: dict[str, deque[float]] = {}
        self._versions: OrderedDict[str, int] = OrderedDict()
        self._version_seq: int = 0
        self._evicted_version_floor: int = 0
        self._by_ingress: WeakKeyDictionary[object, set[_Grant]] = WeakKeyDictionary()
        self._reset_epoch: int = 0
        self._obs_by_rid: OrderedDict[_Grant, _Obs] = OrderedDict()
        self._obs_by_ingress: WeakKeyDictionary[object, dict[str, _Obs]] = WeakKeyDictionary()

    def _bind(self, model: str, req_id: str | None, obs: _Obs, req_obj: object = None) -> None:
        """Под локом: фиксирует наблюдение в контексте и (при req_id) в ограниченной rid-карте."""
        _ = _REQ_OBS.set({**(_REQ_OBS.get() or {}), model: obs})
        if req_obj is not None:
            try:
                self._obs_by_ingress.setdefault(req_obj, {})[model] = obs
            except TypeError:
                pass
        if req_id:
            self._obs_by_rid[(model, req_id)] = obs
            self._obs_by_rid.move_to_end((model, req_id))
            while len(self._obs_by_rid) > _MAX_OBS_RIDS:
                _ = self._obs_by_rid.popitem(last=False)

    def observe_request(self, model: str, req_id: str | None = None, req_obj: object = None) -> None:
        """Привязывает запрос к версии бюджета при первом ingress (повторно не перепривязывает)."""
        with self._lock:
            by_ing: _Obs | None = None
            if req_obj is not None:
                try:
                    by_ing = (self._obs_by_ingress.get(req_obj) or {}).get(model)
                except TypeError:
                    by_ing = None
            known = by_ing or (self._obs_by_rid.get((model, req_id)) if req_id else (_REQ_OBS.get() or {}).get(model))
            # known (даже вытесненный/до reset) сохраняет birth-версию: новую версию B запрос не усыновит.
            fresh = (self._reset_epoch, self._versions.get(model, self._evicted_version_floor))
            self._bind(model, req_id, fresh if known is None else known, req_obj)

    def consume_success_version(self, model: str, req_id: str | None = None) -> int | None:
        """Версия, наблюдённая этим запросом (None — нет ingress-контекста; _STALE — наблюдение потеряно/до reset)."""
        with self._lock:
            if req_id:
                # Только своя rid-запись: _REQ_OBS может принадлежать ДРУГОМУ req_id того же
                # контекста, поэтому его не читаем и не трогаем. Нет записи (эвикция/reset) —
                # fail-closed _STALE, а не безусловный reset.
                obs = self._obs_by_rid.pop((model, req_id), None)
                if obs is None:
                    return _STALE
            else:
                ctx = dict(_REQ_OBS.get() or {})
                obs = ctx.pop(model, None)
                _ = _REQ_OBS.set(ctx or None)
                if obs is None:
                    return None
            return obs[1] if obs[0] == self._reset_epoch else _STALE

    def version(self, model: str) -> int:
        """Монотонная версия бюджета модели: растёт на каждый выданный грант."""
        with self._lock:
            return self._versions.get(model, self._evicted_version_floor)

    def reset(self, model: str | None = None, *, expected_version: int | None = None) -> None:
        """Сбрасывает окно модели (гранты in-flight сохраняются); с expected_version — CAS."""
        with self._lock:
            if model is None:
                self._reset_epoch += 1
                self._evicted_version_floor = self._version_seq
                self._routes.clear()
                self._versions.clear()
                self._by_ingress.clear()
                self._obs_by_rid.clear()
                _ = _REQ_OBS.set(None)
                return
            current = self._versions.get(model, self._evicted_version_floor)
            if expected_version is not None and current != expected_version:
                return  # устаревшее наблюдение: конкурент уже выдал новый грант
            _ = self._routes.pop(model, None)

    def _evict_version(self) -> None:
        """Вытесняет одну запись _versions: предпочитает неактивную модель, иначе самую старую."""
        evict_key = next((k for k in self._versions if k not in self._routes), next(iter(self._versions)))
        old_v = self._versions.pop(evict_key)
        self._evicted_version_floor = max(self._evicted_version_floor, old_v)

    def _spend(self, model: str, limit: int, window: float, now: float) -> bool:
        """Выдаёт токен окна, если есть место; активные бюджеты не вытесняются."""
        if model not in self._routes and len(self._routes) >= _MAX_ACTIVE_MODELS:
            for other in list(self._routes):
                _prune(self._routes[other], now, window)
                if not self._routes[other]:
                    del self._routes[other]
            if len(self._routes) >= _MAX_ACTIVE_MODELS:
                _LOG.warning("sq_interactive_bypass_capacity_full model=%s", model)
                return False
        grants = self._routes.setdefault(model, deque())
        _prune(grants, now, window)
        if len(grants) >= limit:
            _LOG.warning("sq_interactive_bypass_capped model=%s limit=%s", model, limit)
            return False
        grants.append(now)
        if model not in self._versions and len(self._versions) >= _MAX_VERSION_MODELS:
            self._evict_version()
        self._version_seq += 1
        self._versions[model] = self._version_seq
        self._versions.move_to_end(model)
        _LOG.info("sq_interactive_bypass model=%s %s/%s", model, len(grants), limit)
        return True

    def allow(self, model: str, req_obj: object, req_id: str | None = None) -> bool:
        """Один токен на (объект HTTP-запроса, модель, request-id); fail-closed."""
        limit, window = interactive_bypass_max_requests(), interactive_bypass_window_s()
        key = (model, req_id or "")
        with self._lock:
            now = time.monotonic()  # под локом: метки в deque строго монотонны
            try:
                bound = self._by_ingress.setdefault(req_obj, set())
            except TypeError:
                _LOG.warning("sq_interactive_bypass_unbindable model=%s", model)
                return False
            if key in bound or (not req_id and any(m == model for m, _ in bound)):
                return True
            if not self._spend(model, limit, window, now):
                return False
            bound.add(key)
            self._bind(model, req_id, (self._reset_epoch, self._versions[model]), req_obj)  # победитель владеет грантом
            return True


_LIMITER = _InteractiveBypassLimiter()


def is_penalized_route(route: PostRoute, transport_id: str | None = None) -> bool:
    """Read-only проверка SQ, legacy tracker и выбранного quarantine-gate."""
    host, model, runtime, now = _get(route, "host"), route.model_id, get_runtime(), time.time()
    pairs = [PairKey(model, t) for t in ("bridge", transport_id) if t]
    if runtime.is_enabled() and any(
        runtime.owner.snapshot(p) is not None
        and not runtime.owner.decide(p, now, runtime.epoch_owner.epoch).allow
        for p in pairs
    ):
        return True
    tracker = _get(host, "_PENALTY_TRACKER")
    status = _get(tracker, "get_model_status", model.strip().lower(), call=True)
    if status is not None and _get(status, "get", "is_penalized", False, call=True):
        return True
    sub = _header(_get(_get(route, "handler"), "headers"), "x-subagent-id")
    denial = _get(host, "_quarantine_denial", model, sub and str(sub), call=True)
    return denial is not None


def _model_pairs_denied(model: str) -> bool:
    """Read-only: отказывает ли SQ хоть одной паре модели (любой транспорт)."""
    runtime, now = get_runtime(), time.time()
    epoch = runtime.epoch_owner.epoch
    return runtime.is_enabled() and any(
        r.pair.model_id == model and not runtime.owner.decide(r.pair, now, epoch).allow
        for r in runtime.owner.snapshots()
    )


def try_allow_interactive(route: PostRoute, gate_name: str, *, transport_id: str | None = None) -> bool:
    """Выдаёт не более одного токена на HTTP request и не тратит бюджет на LIVE."""
    del gate_name
    model, headers = route.model_id.strip().lower(), _get(_get(route, "handler"), "headers")
    req_obj = _get(route, "ingress") or _get(route, "handler") or route
    _LIMITER.observe_request(model, current_request_id.get(None), req_obj)  # ДО любых ранних return
    if not interactive_bypass_enabled() or client_kind(headers) != "interactive":
        return False
    observed_ver = _LIMITER.version(model)  # ДО чтения состояния маршрута
    if not is_penalized_route(route, transport_id):
        if not _model_pairs_denied(route.model_id):  # иначе бюджет нужен selected-gate
            _LIMITER.reset(model, expected_version=observed_ver)
        return False
    return _LIMITER.allow(model, req_obj, current_request_id.get(None))


def record_interactive_success(model_id: str) -> None:
    """Освобождает бюджет модели после подтверждённого успеха."""
    model = model_id.strip().lower()
    expected = _LIMITER.consume_success_version(model, current_request_id.get(None))
    _LIMITER.reset(model, expected_version=expected)  # None: проба/прямой вызов без ingress — безусловно


def reset_interactive_bypass_state() -> None:
    """Полностью очищает состояние политики для изоляции тестов."""
    _LIMITER.reset()


SUCCESS_HOOKS.append(record_interactive_success)
