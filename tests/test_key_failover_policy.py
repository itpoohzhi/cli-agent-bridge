"""RED T-08 (AD-008, QA-004, VER-008): чистая политика обхода пула ключей.

Тестируется будущий `core/key_failover_policy.py`. Ожидаемый контракт:

* `ceiling_for(transient_limit, pool_size) -> int` = `max(transient_limit, pool_size)`;
* `classify_failure(status) -> "key_scoped" | "transient" | "other"`;
* `KeyFailoverWalk(slots, *, transient_limit, pool_size=None, is_denied=None,
  is_circuit_open=None)` с методами `next_slot()`, `record_failure(slot, status)`
  (возвращает вердикт с `.kind` и `.spends_retry_token`), `record_success(slot)` и
  свойствами `ceiling`, `attempts`, `transient_failures`.

Политика чистая: без I/O, без обращения к `RetryTokenBucket` и `RouteCB` напрямую.
"""

from __future__ import annotations


import pytest

from core.key_failover_policy import KeyFailoverWalk, ceiling_for, classify_failure

KEY_SCOPED = (401, 402, 403, 429)
TRANSIENT = (502, 503, 504)
OTHER = (400, 404, 500)


def _drain(walk: KeyFailoverWalk, status: int) -> list[str]:
    """Прогоняет обход до исчерпания, отвечая каждому слоту одним и тем же статусом."""
    offered: list[str] = []
    while (slot := walk.next_slot()) is not None:
        offered.append(slot)
        _ = walk.record_failure(slot, status)
    return offered


@pytest.mark.parametrize(
    ("transient_limit", "pool_size", "expected"),
    [(3, 3, 3), (2, 5, 5), (4, 2, 4), (3, 1, 3), (1, 1, 1)],
)
def test_ceiling_is_max_of_transient_limit_and_pool_size(transient_limit: int, pool_size: int, expected: int) -> None:
    assert ceiling_for(transient_limit, pool_size) == expected


@pytest.mark.parametrize(("transient_limit", "slots"), [(3, "ABC"), (2, "ABCDE"), (5, "AB")])
def test_walk_exposes_ceiling_from_configuration(transient_limit: int, slots: str) -> None:
    walk = KeyFailoverWalk(tuple(slots), transient_limit=transient_limit)
    assert walk.ceiling == max(transient_limit, len(slots))


def test_each_unique_slot_is_offered_at_most_once() -> None:
    walk = KeyFailoverWalk(("A", "B", "A", "C", "B"), transient_limit=3)
    assert _drain(walk, 401) == ["A", "B", "C"]
    assert walk.attempts == 3


def test_key_scoped_pool_walk_stops_exactly_at_ceiling() -> None:
    walk = KeyFailoverWalk(("A", "B", "C", "D"), transient_limit=2)
    offered = _drain(walk, 429)
    assert len(offered) == walk.attempts == walk.ceiling == 4
    assert walk.next_slot() is None


def test_attempts_never_exceed_unique_pool_even_if_limit_is_larger() -> None:
    walk = KeyFailoverWalk(("A", "B"), transient_limit=5)
    assert _drain(walk, 403) == ["A", "B"]
    assert walk.attempts <= walk.ceiling


def test_transient_failures_are_bounded_by_transient_limit() -> None:
    walk = KeyFailoverWalk(("A", "B", "C", "D", "E"), transient_limit=3)
    assert len(_drain(walk, 503)) == 3
    assert walk.transient_failures == 3


def test_policy_denied_slots_are_skipped_without_attempt() -> None:
    walk = KeyFailoverWalk(("A", "B", "C"), transient_limit=3, is_denied=lambda slot: slot == "B")
    assert _drain(walk, 401) == ["A", "C"]
    assert walk.attempts == 2


def test_open_circuit_slots_are_skipped_without_attempt() -> None:
    walk = KeyFailoverWalk(("A", "B", "C"), transient_limit=3, is_circuit_open=lambda slot: slot == "A")
    assert _drain(walk, 401) == ["B", "C"]
    assert walk.attempts == 2


def test_denied_and_open_slots_do_not_consume_the_ceiling() -> None:
    def denied(slot: str) -> bool:
        return slot == "B"
    def opened(slot: str) -> bool:
        return slot == "C"
    walk = KeyFailoverWalk(("A", "B", "C"), transient_limit=3, is_denied=denied, is_circuit_open=opened)
    assert walk.next_slot() == "A"
    _ = walk.record_failure("A", 401)
    assert walk.next_slot() is None
    assert walk.attempts == 1


def test_every_slot_denied_gives_empty_walk() -> None:
    walk = KeyFailoverWalk(("A", "B"), transient_limit=3, is_denied=lambda slot: True)
    assert walk.next_slot() is None
    assert walk.attempts == 0


def test_empty_pool_is_terminal_immediately() -> None:
    walk = KeyFailoverWalk((), transient_limit=3)
    assert walk.next_slot() is None


def test_success_ends_the_walk() -> None:
    walk = KeyFailoverWalk(("A", "B"), transient_limit=3)
    slot = walk.next_slot()
    assert slot == "A"
    walk.record_success(slot)
    assert walk.next_slot() is None


@pytest.mark.parametrize("status", KEY_SCOPED)
def test_key_scoped_failures_do_not_spend_retry_token(status: int) -> None:
    walk = KeyFailoverWalk(("A", "B"), transient_limit=3)
    verdict = walk.record_failure(walk.next_slot() or "", status)
    assert classify_failure(status) == "key_scoped"
    assert verdict.kind == "key_scoped"
    assert verdict.spends_retry_token is False
    assert walk.transient_failures == 0


@pytest.mark.parametrize("status", TRANSIENT)
def test_transient_failures_spend_retry_token(status: int) -> None:
    walk = KeyFailoverWalk(("A", "B"), transient_limit=3)
    verdict = walk.record_failure(walk.next_slot() or "", status)
    assert classify_failure(status) == "transient"
    assert verdict.kind == "transient"
    assert verdict.spends_retry_token is True
    assert walk.transient_failures == 1


@pytest.mark.parametrize("status", OTHER)
def test_other_statuses_are_neither_key_scoped_nor_transient(status: int) -> None:
    walk = KeyFailoverWalk(("A", "B"), transient_limit=3)
    verdict = walk.record_failure(walk.next_slot() or "", status)
    assert classify_failure(status) == "other"
    assert verdict.spends_retry_token is False


@pytest.mark.parametrize("limit", [0, -1, 2.5, True, None, "3"])
def test_invalid_transient_limit_is_rejected_fail_closed(limit: object) -> None:
    with pytest.raises(ValueError):
        KeyFailoverWalk(("A", "B"), transient_limit=limit)  # type: ignore[arg-type]


def test_mixed_failures_keep_ceiling_without_hidden_inflation() -> None:
    walk = KeyFailoverWalk(("A", "B", "C"), transient_limit=3)
    statuses = {"A": 503, "B": 401, "C": 401}
    offered: list[str] = []
    while (slot := walk.next_slot()) is not None:
        offered.append(slot)
        _ = walk.record_failure(slot, statuses[slot])
    assert offered == ["A", "B", "C"]
    assert walk.attempts == walk.ceiling == 3
