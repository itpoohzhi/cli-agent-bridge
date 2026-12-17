"""Управление drain саб-моста снаружи (management endpoint): статус и идемпотентный запуск."""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from typing import Any, Protocol


ENTER_WAIT_ENV = "BRIDGE_DRAIN_ENTER_WAIT_S"
DEFAULT_ENTER_WAIT_S = 2.0
_STATUS_FIELDS = ("ok", "draining", "state", "active", "active_http_turns", "active_procs", "drain_completed")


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
        if life.async_drain_started or life.state in (DrainState.DRAINING, DrainState.STOPPED):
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


def shutdown_server_once(life: Any, target: Any) -> bool:
    """Идемпотентно вызывает `target.shutdown()` ровно один раз за эпоху lifecycle."""
    with life.turns_lock:
        if life._shutdown_called:
            return True
        life._shutdown_called = True
    try:
        target.shutdown()
    except Exception as exc:  # noqa: BLE001
        life._log(f"drain_shutdown_error err={type(exc).__name__}")
        return False
    return True


def watch_lifecycle(life: Any, server: Any) -> None:
    """Ждёт сигнал/запрос; при HTTP pre-drain не выходит раньше `SIGTERM`/`SIGINT` или `reset()`."""
    gen: int = getattr(life, "_reset_gen", 0)
    target = life._server if server is None else server
    while getattr(life, "_reset_gen", 0) == gen:
        if life._signal_received:
            with life.turns_lock:
                async_started = bool(life.async_drain_started)
            if async_started:
                while not life.drain_completed.wait(life.config.poll_interval_s):
                    if getattr(life, "_reset_gen", 0) != gen:
                        return
                if getattr(life, "_reset_gen", 0) == gen:
                    _ = shutdown_server_once(life, target)
            else:
                _ = life.run_drain_once(target)
            return
        if life._shutdown_requested and not life.async_drain_started:
            _ = life.run_drain_once(target)
            return
        time.sleep(life.config.poll_interval_s)
