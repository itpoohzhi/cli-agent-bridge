"""Доменный контракт терминала «клиент отключился» для passthrough-цепочки синков.

До доставки ответа сокет можно опросить (``probe_sink_client_gone``), после
доставки читается только защёлка: EOF клиента после ``[DONE]`` не является отменой.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MemberDescriptorType
from typing import Final, cast

from core.runtime_env import flag_enabled

FLAG_PASSTHROUGH_CLIENT_GONE_TERMINAL: Final[str] = (
    "passthrough_client_gone_terminal_enabled"
)
CLIENT_DISCONNECTED_REASON: Final[str] = "client_disconnected"
_INNER_ATTRS: Final[tuple[str, ...]] = ("inner", "_inner", "sink")
_HANDLER_LATCH: Final[str] = "_passthrough_client_gone_latched"


@dataclass(frozen=True, slots=True)
class ClientGoneTerminal:
    """Неизменяемый итог классификации отключения клиента."""

    is_gone: bool
    reason: str
    latched: bool


def client_gone_terminal_enabled() -> bool:
    """Возвращает состояние динамического флага терминала (по умолчанию выключен)."""
    return flag_enabled(FLAG_PASSTHROUGH_CLIENT_GONE_TERMINAL)


def _slot_attr(obj: object, name: str) -> tuple[bool, object]:
    """Читает заполненный слот объекта, не обращаясь к ``__getattr__``."""
    for klass in type(obj).__mro__:
        member: object = vars(klass).get(name)
        if isinstance(member, MemberDescriptorType):
            try:
                return True, cast(object, member.__get__(obj, klass))
            except AttributeError:
                break
    return False, None


def _own_attr(obj: object, name: str) -> tuple[bool, object]:
    """Читает собственный атрибут объекта без проброса через ``__getattr__``."""
    try:
        raw = cast(object, object.__getattribute__(obj, "__dict__"))
    except AttributeError:
        if hasattr(type(obj), "__getattr__"):
            return _slot_attr(obj, name)
        try:
            return True, cast(object, getattr(obj, name))
        except AttributeError:
            return False, None
    data = cast(Mapping[str, object], raw)
    if name in data:
        return True, data[name]
    return _slot_attr(obj, name)


def _next_link(link: object) -> object | None:
    """Находит следующее звено по собственным атрибутам обёртки."""
    for name in _INNER_ATTRS:
        found, value = _own_attr(link, name)
        if found and value is not None:
            return value
    found, boundary = _own_attr(link, "boundary")
    if found and boundary is not None:
        return _own_attr(boundary, "sink")[1]
    return None


def unwrap_sink_chain(sink: object, *, max_depth: int = 8) -> tuple[object, ...]:
    """Разворачивает цепочку синков с защитой от циклов и ограничением глубины."""
    chain: list[object] = []
    seen: set[int] = set()
    current: object | None = sink
    while current is not None and len(chain) < max_depth and id(current) not in seen:
        chain.append(current)
        seen.add(id(current))
        current = _next_link(current)
    return tuple(chain)


def is_latched_client_gone(sink: object) -> bool:
    """Пост-доставочно читает защёлку цепочки; сокет не опрашивается."""
    for link in unwrap_sink_chain(sink):
        found, value = _own_attr(link, "_client_gone_flag")
        if found and value is True:
            return True
    return False


def _own_client_gone(link: object) -> Callable[[], object] | None:
    """Возвращает ``client_gone``, объявленный самим звеном или его классом."""
    found, value = _own_attr(link, "client_gone")
    if not found and any("client_gone" in vars(k) for k in type(link).__mro__):
        value = cast(object, getattr(link, "client_gone", None))
    return cast("Callable[[], object]", value) if callable(value) else None


def probe_sink_client_gone(sink: object) -> bool:
    """До доставки опрашивает сокет не более одного раза через самое глубокое звено."""
    if is_latched_client_gone(sink):
        return True
    for link in reversed(unwrap_sink_chain(sink)):
        probe = _own_client_gone(link)
        if probe is not None:
            return bool(probe())
    fallback = cast(object, getattr(sink, "client_gone", None))
    return bool(fallback()) if callable(fallback) else False


def _latch_chain(sink: object) -> bool:
    """Защёлкивает флаг на владеющих им звеньях и помечает их handler."""
    latched = False
    for link in unwrap_sink_chain(sink):
        if _own_attr(link, "_client_gone_flag")[0]:
            setattr(link, "_client_gone_flag", True)
            latched = True
        found, handler = _own_attr(link, "_handler")
        if found and handler is not None and hasattr(handler, "__dict__"):
            setattr(handler, _HANDLER_LATCH, True)
    return latched


def latch_client_gone(sink: object) -> bool:
    """Защёлкивает отключение клиента; при выключенном флаге ничего не меняет."""
    if not client_gone_terminal_enabled():
        return False
    return _latch_chain(sink)


def clear_handler_client_gone_latched(handler: object) -> None:
    """Сбрасывает метку handler перед повторным использованием соединения."""
    if handler is not None and hasattr(handler, "__dict__"):
        setattr(handler, _HANDLER_LATCH, False)


def is_handler_client_gone_latched(handler: object) -> bool:
    """Проверяет метку handler; объекты без ``__dict__`` считаются незащёлкнутыми."""
    if handler is None or not hasattr(handler, "__dict__"):
        return False
    return vars(handler).get(_HANDLER_LATCH) is True


def check_open_client_gone(sink: object) -> bool:
    """Перед открытием ответа опрашивает клиента и защёлкивает его отключение."""
    if client_gone_terminal_enabled() and probe_sink_client_gone(sink):
        _ = latch_client_gone(sink)
        return True
    return False


def should_suppress_empty_result(sink: object, *, enabled: bool | None = None) -> bool:
    """Решает, подавить ли ``empty_result`` из-за ухода клиента до доставки."""
    active = client_gone_terminal_enabled() if enabled is None else enabled
    found, committed = _own_attr(sink, "content_committed")
    delivered = found and committed is True
    if not active or delivered or not probe_sink_client_gone(sink):
        return False
    _ = _latch_chain(sink)
    return True


def classify_passthrough_client_gone(
    sink: object, *, enabled: bool | None = None
) -> ClientGoneTerminal:
    """Пост-доставочно классифицирует терминал только по защёлке."""
    active = client_gone_terminal_enabled() if enabled is None else enabled
    if active:
        gone = is_latched_client_gone(sink)
    else:
        gone = bool(cast(object, getattr(sink, "_client_gone_flag", False)))
    reason = CLIENT_DISCONNECTED_REASON if gone else ""
    return ClientGoneTerminal(is_gone=gone, reason=reason, latched=gone)
