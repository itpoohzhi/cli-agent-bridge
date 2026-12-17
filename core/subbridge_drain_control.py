"""Управление drain саб-моста снаружи (management endpoint): статус и идемпотентный запуск."""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from typing import Any, NamedTuple, Protocol


ENTER_WAIT_ENV = "BRIDGE_DRAIN_ENTER_WAIT_S"
DEFAULT_ENTER_WAIT_S = 2.0
DEFERRED_SHUTDOWN_RETRIES_ENV = "BRIDGE_DRAIN_DEFERRED_SHUTDOWN_RETRIES"
DEFAULT_DEFERRED_SHUTDOWN_RETRIES = 3
_STATUS_FIELDS = ("ok", "draining", "state", "active", "active_http_turns", "active_procs", "drain_completed")


class WatchSnapshot(NamedTuple):
    """Снимок состояния жизненного цикла для watcher'а (F-009/F-010): именованные поля вместо позиционного 6-кортежа."""

    same_gen: bool
    signal_received: bool
    shutdown_requested: bool
    async_started: bool
    target: Any
    signal_num: int


class DrainControllable(Protocol):
    """Минимальный контракт жизненного цикла саб-моста для management drain (без импорта `SubbridgeLifecycle`)."""

    state: str
    active_http_turns: int
    async_drain_started: bool
    keep_listener_open: bool
    drain_completed: threading.Event

    @property
    def turns_lock(self) -> AbstractContextManager[Any]: ...

    def is_draining(self) -> bool: ...

    def active_count(self) -> int: ...

    def active_procs(self) -> int: ...

    def run_drain_once(self, server: Any = None) -> dict[str, Any]: ...


class DrainWatchable(Protocol):
    """Узкий контракт жизненного цикла для watcher и идемпотентного `shutdown()` (без `turns_lock`: F-009)."""

    drain_completed: threading.Event

    @property
    def reset_gen(self) -> int: ...

    @property
    def drain_poll_interval_s(self) -> float: ...

    def watch_state(self, expected_gen: int, server: Any = None) -> WatchSnapshot: ...

    def try_claim_shutdown(self, expected_gen: int | None) -> int: ...

    def release_shutdown(self, expected_gen: int | None, ok: bool) -> None: ...

    def run_drain_once(self, server: Any = None, expected_gen: int | None = None) -> dict[str, Any]: ...

    def emit_log(self, msg: str) -> None: ...


@dataclass(frozen=True)
class DrainStatusDTO:
    """Строгий снимок drain: единый контракт сервера `/v1/drain` и потребителя в rollout."""

    ok: bool
    draining: bool
    state: str
    active: int
    active_http_turns: int
    active_procs: int
    drain_completed: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DrainTriggerDTO(DrainStatusDTO):
    """Ответ POST: снимок статуса плюс признак, что именно этот вызов запустил drain."""

    started: bool


def _bool(raw: dict[str, object], name: str) -> bool:
    value = raw.get(name)
    if type(value) is not bool:
        raise ValueError(f"drain status: {name} must be bool")
    return value


def _count(raw: dict[str, object], name: str) -> int:
    value = raw.get(name)
    if type(value) is not int or value < 0:
        raise ValueError(f"drain status: {name} must be a non-negative int")
    return value


def parse_drain_status(raw: object) -> DrainStatusDTO:
    """Строгий разбор тела `/v1/drain`; нарушение контракта — `ValueError` (потребитель fail-closed)."""
    if not isinstance(raw, dict):
        raise ValueError("drain status: body must be an object")
    body: dict[str, object] = {str(key): value for key, value in raw.items()}  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType]
    state = body.get("state")
    if type(state) is not str or not state:
        raise ValueError("drain status: state must be a non-empty str")
    dto = DrainStatusDTO(
        _bool(body, "ok"), _bool(body, "draining"), state, _count(body, "active"),
        _count(body, "active_http_turns"), _count(body, "active_procs"), _bool(body, "drain_completed"),
    )
    if dto.drain_completed and (dto.active, dto.active_http_turns, dto.active_procs) != (0, 0, 0):
        raise ValueError("drain status: drain_completed with active work")
    return dto


def status_dto(life: DrainControllable) -> DrainStatusDTO:
    completed = life.drain_completed.is_set()  # читается первым: после завершения active уже не растёт
    return DrainStatusDTO(
        True, life.is_draining(), str(life.state).lower(), 0 if completed else life.active_count(),
        0 if completed else life.active_http_turns, 0 if completed else life.active_procs(), completed,
    )


def status(life: DrainControllable) -> dict[str, Any]:
    """Снимок состояния drain; поля стабильны для опроса из blue/green rollout."""
    return status_dto(life).to_dict()


def enter_wait_s(environ: Mapping[str, str] | None = None) -> float:
    """Окно ожидания входа в `DRAINING` после POST; настраивается окружением, мусор — безопасный дефолт."""
    raw = (os.environ if environ is None else environ).get(ENTER_WAIT_ENV)
    try:
        value = float(raw) if raw else DEFAULT_ENTER_WAIT_S
    except ValueError:
        return DEFAULT_ENTER_WAIT_S
    return value if math.isfinite(value) and value > 0 else DEFAULT_ENTER_WAIT_S


MAX_DEFERRED_SHUTDOWN_RETRIES = 20


def deferred_shutdown_retries(environ: Mapping[str, str] | None = None) -> int:
    """Число попыток `target.shutdown()` watcher'ом при временной ошибке (F-002); настраивается окружением.

    Ограничено сверху `MAX_DEFERRED_SHUTDOWN_RETRIES`, чтобы мусорное значение не запустило
    фактически бесконечный ретрай-цикл (каждая попытка ждёт `drain_poll_interval_s`).
    """
    raw = (os.environ if environ is None else environ).get(DEFERRED_SHUTDOWN_RETRIES_ENV)
    try:
        value = int(raw) if raw else DEFAULT_DEFERRED_SHUTDOWN_RETRIES
    except ValueError:
        return DEFAULT_DEFERRED_SHUTDOWN_RETRIES
    if value <= 0:
        return DEFAULT_DEFERRED_SHUTDOWN_RETRIES
    return min(value, MAX_DEFERRED_SHUTDOWN_RETRIES)


def trigger(life: DrainControllable, server: Any = None) -> bool:
    """Запускает drain в фоне ровно один раз; listener остаётся открытым для опроса статуса.

    Флаги и старт потока атомарны под `turns_lock` (сбой `Thread.start()` откатывает флаги);
    возврат происходит уже после входа worker в `DRAINING`, поэтому статус сразу честный.
    """
    from core.lifecycle import DrainState  # лениво: парсер статуса нужен rollout без тяжёлого ядра

    candidate = getattr(life, "drain_entered", None)
    entered = candidate if isinstance(candidate, threading.Event) else threading.Event()

    def worker() -> None:
        try:
            _ = life.run_drain_once(server)
        finally:
            entered.set()  # и для подменённого `run_drain_once`: ожидание не зависает

    with life.turns_lock:
        if life.async_drain_started or life.is_draining() or life.state in (DrainState.DRAINING, DrainState.STOPPED):
            return False
        life.async_drain_started = life.keep_listener_open = True
        entered.clear()
        try:
            threading.Thread(target=worker, daemon=True, name="subbridge-pre-drain").start()
        except BaseException:
            life.async_drain_started = life.keep_listener_open = False
            raise
    _ = entered.wait(timeout=enter_wait_s())
    return True


def management_payload(life: DrainControllable, server: Any = None, *, start: bool = False) -> dict[str, Any]:
    """Тело ответа `/v1/drain`: `start=True` (POST) идемпотентно запускает drain, GET только читает."""
    started = trigger(life, server) if start else False
    snapshot = status_dto(life)
    if not start:
        return snapshot.to_dict()
    return DrainTriggerDTO(**{name: getattr(snapshot, name) for name in _STATUS_FIELDS}, started=started).to_dict()


def shutdown_server_once(life: DrainWatchable, target: Any, expected_gen: int | None = None) -> bool:
    """Идемпотентно вызывает `target.shutdown()` ровно один раз за эпоху; при ошибке возможен ретрай.

    F-007: эпоха фиксируется ДО захвата claim, чтобы `expected_gen=None` тоже был защищён от `reset()`.
    """
    gen = life.reset_gen if expected_gen is None else expected_gen
    state = life.try_claim_shutdown(gen)
    if state == 0:
        return True
    if state < 0:
        return False
    try:
        target.shutdown()
    except Exception as exc:  # noqa: BLE001
        life.release_shutdown(gen, False)
        life.emit_log(f"drain_shutdown_error err={type(exc).__name__}")
        return False
    except BaseException:
        life.release_shutdown(gen, False)
        raise
    life.release_shutdown(gen, True)
    return True


def _watch_claim_and_shutdown(life: DrainWatchable, target: Any, gen: int, sig_num: int) -> None:
    """После подтверждённого `drain_completed` перехватывает shutdown с ограниченным ретраем (F-002).

    F-003/F-008/F-012: `try_claim_shutdown` <= 0 (уже выполнено/устарела эпоха/в процессе) — чужая
    работа, лог `drain_deferred_shutdown` не пишется (без дублей рядом с `_finish_drain`).
    """
    if life.try_claim_shutdown(gen) != 1:
        return
    attempts, ok = deferred_shutdown_retries(), False
    for attempt in range(attempts):
        if not life.watch_state(gen, target).same_gen:
            life.release_shutdown(gen, False)  # F-002/F-005: reset() между ретраями — без лога устаревшей эпохи
            return
        try:
            target.shutdown()
            ok = True
            break
        except Exception as exc:  # noqa: BLE001 — временная ошибка допускает ограниченный ретрай
            life.emit_log(f"drain_shutdown_error err={type(exc).__name__}")
            if attempt + 1 < attempts:
                time.sleep(life.drain_poll_interval_s)
        except BaseException:
            life.release_shutdown(gen, False)
            raise
    life.release_shutdown(gen, ok)
    life.emit_log(f"drain_deferred_shutdown sig={sig_num} ok={int(ok)}")


def watch_lifecycle(life: DrainWatchable, server: Any) -> None:
    """Ждёт сигнал/запрос; при HTTP pre-drain не выходит раньше `SIGTERM`/`SIGINT` или `reset()`.

    Контракт (F-003): при HTTP pre-drain (`async_drain_started=True`) сервер намеренно держит
    listener открытым для опроса `/v1/drain` до `SIGTERM`/`SIGINT` от supervisor (или `reset()`).
    """
    gen = life.reset_gen
    while True:
        snap = life.watch_state(gen, server)
        if not snap.same_gen:
            return
        if snap.signal_received:
            if snap.async_started:
                while not life.drain_completed.wait(life.drain_poll_interval_s):
                    if not life.watch_state(gen, server).same_gen:
                        return
                if not life.watch_state(gen, server).same_gen:
                    return
                _watch_claim_and_shutdown(life, snap.target, gen, snap.signal_num)
            else:
                _ = life.run_drain_once(snap.target, expected_gen=gen)
            return
        if snap.shutdown_requested and not snap.async_started:
            _ = life.run_drain_once(snap.target, expected_gen=gen)
            return
        time.sleep(life.drain_poll_interval_s)
