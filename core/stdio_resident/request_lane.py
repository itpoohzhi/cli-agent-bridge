"""Маршрутизация запросов между основной и вспомогательной линией без инструментов."""

from __future__ import annotations

import secrets
from collections.abc import Sized
from dataclasses import dataclass
from functools import lru_cache
from typing import Generic, Literal, Protocol, TypeVar

from core.resident_canonical import compute_tool_contract_fingerprint

_SelfT = TypeVar("_SelfT", bound="TurnEnvelopeProtocol")
EnvelopeT = TypeVar("EnvelopeT", bound="TurnEnvelopeProtocol")


class TurnIdentityProtocol(Protocol):
    """Минимальный контракт идентичности хода для маршрутизации линии."""

    @property
    def ephemeral(self) -> bool: ...
    @property
    def scoped_session_id(self) -> str: ...


class TurnEnvelopeProtocol(Protocol):
    """Минимальный структурный контракт конверта хода."""

    @property
    def identity(self) -> TurnIdentityProtocol: ...
    @property
    def tool_schemas(self) -> Sized | None: ...
    def with_ephemeral_identity(self: _SelfT, reason: str, /) -> _SelfT: ...


class CommittedSessionProtocol(Protocol):
    """Минимальный контракт зафиксированного состояния сессии."""

    @property
    def tool_fingerprint(self) -> str: ...


@dataclass(frozen=True, slots=True)
class RequestLaneDecision(Generic[EnvelopeT]):
    """Иммутабельное решение маршрутизации запроса по линии выполнения."""

    lane: Literal["main", "auxiliary"]
    envelope: EnvelopeT
    session_key: str
    lane_nonce: str
    reason: str


@lru_cache(maxsize=1)
def _empty_tool_fingerprints() -> frozenset[str]:
    """Кэширует известные отпечатки пустых (без инструментов) контрактов."""
    return frozenset((compute_tool_contract_fingerprint(False, {}, None), compute_tool_contract_fingerprint(True, {}, None), ""))


def is_toolless_request(envelope: TurnEnvelopeProtocol) -> bool:
    """Возвращает True, если в запросе структурно отсутствуют схемы инструментов."""
    return envelope.tool_schemas is None or len(envelope.tool_schemas) == 0


def committed_has_tools(committed: CommittedSessionProtocol | None) -> bool:
    """Возвращает True, если зафиксированная сессия имеет непустой контракт инструментов."""
    return committed is not None and committed.tool_fingerprint not in _empty_tool_fingerprints()


def route_request_lane(envelope: EnvelopeT, session_key: str, committed: CommittedSessionProtocol | None) -> RequestLaneDecision[EnvelopeT]:
    """Маршрутизирует структурно пустой запрос на сессии с инструментами в эфемерную линию."""
    if not envelope.identity.ephemeral and is_toolless_request(envelope) and committed_has_tools(committed):
        lane_nonce = secrets.token_hex(16)
        aux_envelope = envelope.with_ephemeral_identity(f"auxiliary_toolless_lane:{lane_nonce}")
        return RequestLaneDecision(lane="auxiliary", envelope=aux_envelope, session_key=aux_envelope.identity.scoped_session_id, lane_nonce=lane_nonce, reason="auxiliary_toolless_on_tool_session")
    return RequestLaneDecision(lane="main", envelope=envelope, session_key=session_key, lane_nonce="", reason="main_lane")
