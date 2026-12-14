"""Политика удержания горячей сессии при транзиентном сбое (AD-004, BND-001).

Сохранять можно только немутированную сессию: `NETWORK_TRANSIENT`, `turns == 0` и
`conversation == "-"`. Любой мутированный ход (шаги идут, есть conversation_id)
инвалидируется как в базе: повтор по мутированному conversation не идемпотентен.
"""

from __future__ import annotations

from dataclasses import dataclass

from core.transport_failure_contracts import (
    FailureKind,
    HotSessionDecision,
    HotSessionFacts as LegacyHotSessionFacts,
)

NO_CONVERSATION = "-"


@dataclass(frozen=True)
class HotSessionIdentity:
    """Идентичность исполнителя; неизвестная компонента запрещает повторное использование."""

    model: str | None
    effective_effort: str | None
    cwd: str | None
    tools_hash: str | None
    gateway: str | None
    account_slot: str | None
    binary_sha_catalog_epoch: str | None


@dataclass(frozen=True)
class HotSessionFacts(LegacyHotSessionFacts):
    """Расширение фактов; прежний контракт остаётся допустимым до подключения фасада."""

    mutation_certainty: str = "unmutated"
    expected_identity: HotSessionIdentity | None = None
    actual_identity: HotSessionIdentity | None = None


def _identity_complete(identity: HotSessionIdentity | None) -> bool:
    if not isinstance(identity, HotSessionIdentity):
        return False
    components = (
        identity.model, identity.effective_effort, identity.cwd, identity.tools_hash,
        identity.gateway, identity.account_slot, identity.binary_sha_catalog_epoch,
    )
    return all(isinstance(value, str) and bool(value.strip()) for value in components)


def identities_compatible(expected: HotSessionIdentity | None, actual: HotSessionIdentity | None) -> bool:
    """Совместимы только полные идентичности с точным совпадением всех семи компонент."""
    return _identity_complete(expected) and _identity_complete(actual) and expected == actual


def should_retain_hot_session(facts: LegacyHotSessionFacts) -> HotSessionDecision:
    """Retain iff сбой транзиентный и сессия не мутирована; иначе invalidate с причиной."""
    if facts.kind is not FailureKind.NETWORK_TRANSIENT:
        return HotSessionDecision(False, "not_network_transient")
    if type(facts.turns) is not int or facts.turns != 0:
        return HotSessionDecision(False, "session_mutated_turns")
    if facts.conversation != NO_CONVERSATION:
        return HotSessionDecision(False, "session_mutated_conversation")
    if isinstance(facts, HotSessionFacts):
        if facts.mutation_certainty != "unmutated":
            return HotSessionDecision(False, "session_mutation_unproven")
        expected, actual = facts.expected_identity, facts.actual_identity
        if expected is not None or actual is not None:
            if not _identity_complete(expected) or not _identity_complete(actual):
                return HotSessionDecision(False, "identity_uncertain")
            if not identities_compatible(expected, actual):
                return HotSessionDecision(False, "identity_mismatch")
    return HotSessionDecision(True, "transient_untouched_session")
