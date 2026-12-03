"""RED T-08 (AD-008, QA-004, VER-008): failover по пулу ключей поверх retry_control.

Связка будущего `core/key_failover_policy.py` с `RetryTokenBucket`, `RouteCircuitBreaker`
и `core/passthrough_facade.py`. Транспорт заменён скриптованным апстримом: слот -> статус.
"""

from __future__ import annotations

import inspect
from dataclasses import replace

import pytest

import core.passthrough_facade as facade
from core.key_failover_policy import KeyFailoverWalk
from core.retry_control import (
    MAX_RETRY_RATIO,
    MAX_TOTAL_ATTEMPTS_LIMIT,
    CircuitPolicy,
    CircuitState,
    HealthDomain,
    RetryReservation,
    RetrySizing,
    RetryTokenBucket,
    RouteCandidate,
    RouteCircuitBreaker,
    validate_retry_sizing,
)
from core.route_health_policy import RetryBudgetConfig

SIZING = RetrySizing(100.0, MAX_RETRY_RATIO, MAX_TOTAL_ATTEMPTS_LIMIT)
NOW = 100.0


def _reservation(admits: int, eligible: int) -> tuple[RetryTokenBucket, RetryReservation]:
    """Бакет стартует пустым: токены появляются только через admit_primary."""
    bucket = RetryTokenBucket(SIZING)
    for _ in range(admits):
        bucket.admit_primary()
    return bucket, bucket.reserve(eligible)


def _drive(walk: KeyFailoverWalk, outcomes: dict[str, int], reservation: RetryReservation) -> list[str]:
    """Драйвер: токен расходуется только перед попыткой, следующей за transient-отказом."""
    attempts: list[str] = []
    needs_token = False
    while (slot := walk.next_slot()) is not None:
        if needs_token and not reservation.consume():
            break
        attempts.append(slot)
        status = outcomes[slot]
        if status < 400:
            walk.record_success(slot)
            break
        needs_token = walk.record_failure(slot, status).spends_retry_token
    return attempts


def _candidates(slots: tuple[str, ...]) -> dict[str, RouteCandidate]:
    return {
        slot: RouteCandidate(f"route-{slot}", "model-x", f"node-{slot}", f"scope-{slot}", "model-x:high")
        for slot in slots
    }


def test_mixed_503_401_401_stops_exactly_at_ceiling() -> None:
    # Три уникальных слота: A, A2 (второй ключ того же провайдера) и B.
    bucket, reservation = _reservation(admits=5, eligible=3)
    assert reservation.reserved == 1
    walk = KeyFailoverWalk(("A", "A2", "B"), transient_limit=3)
    attempts = _drive(walk, {"A": 503, "A2": 401, "B": 401}, reservation)
    assert attempts == ["A", "A2", "B"]
    assert len(attempts) == walk.attempts == walk.ceiling == 3
    assert walk.next_slot() is None


def test_mixed_sequence_spends_only_the_transient_token() -> None:
    bucket, reservation = _reservation(admits=5, eligible=3)
    walk = KeyFailoverWalk(("A", "A2", "B"), transient_limit=3)
    _ = _drive(walk, {"A": 503, "A2": 401, "B": 401}, reservation)
    assert bucket.tokens == 0.0
    assert reservation.release_unused() == 0


def test_cold_bucket_pool_is_reachable_for_key_scoped_failures() -> None:
    bucket, reservation = _reservation(admits=1, eligible=3)
    assert reservation.reserved == 0
    tokens_before = bucket.tokens
    walk = KeyFailoverWalk(("A", "B", "C"), transient_limit=3)
    attempts = _drive(walk, {"A": 401, "B": 429, "C": 403}, reservation)
    assert attempts == ["A", "B", "C"]
    assert bucket.tokens == tokens_before


def test_cold_bucket_still_blocks_transient_retry() -> None:
    _, reservation = _reservation(admits=1, eligible=3)
    walk = KeyFailoverWalk(("A", "B", "C"), transient_limit=3)
    assert _drive(walk, {"A": 503, "B": 503, "C": 503}, reservation) == ["A"]


@pytest.mark.parametrize(
    ("transient_limit", "slots", "expected_attempts"),
    [(3, ("A", "B", "C"), 3), (2, ("A", "B", "C"), 3), (3, ("A", "B"), 2), (3, ("A", "B", "C", "D", "E"), 5)],
)
def test_all_slots_failing_finishes_cleanly_at_ceiling(
    transient_limit: int, slots: tuple[str, ...], expected_attempts: int
) -> None:
    _, reservation = _reservation(admits=1, eligible=len(slots))
    walk = KeyFailoverWalk(slots, transient_limit=transient_limit)
    attempts = _drive(walk, {slot: 401 for slot in slots}, reservation)
    assert len(attempts) == expected_attempts
    assert len(attempts) <= walk.ceiling == max(transient_limit, len(slots))
    assert len(set(attempts)) == len(attempts)
    assert walk.next_slot() is None


def test_retry_sizing_validation_is_not_weakened() -> None:
    too_many = {"capacity": 100.0, "retry_ratio": MAX_RETRY_RATIO, "max_total_attempts": MAX_TOTAL_ATTEMPTS_LIMIT + 1}
    assert validate_retry_sizing(too_many).failover_enabled is False
    assert RetryTokenBucket(too_many).enabled is False
    assert RetrySizing(100.0, MAX_RETRY_RATIO + 0.01, MAX_TOTAL_ATTEMPTS_LIMIT).failover_enabled is False
    assert SIZING.failover_enabled is True


def test_per_slot_route_cb_open_slot_is_skipped() -> None:
    cands = _candidates(("A", "B", "C"))
    breaker = RouteCircuitBreaker(CircuitPolicy(failure_threshold=1, cooldown_s=30.0))
    breaker.record_failure(cands["B"], HealthDomain.ROUTE, NOW, cooldown_s=30.0, reason="transient")
    def is_open(slot):
        return breaker.state(cands[slot], HealthDomain.ROUTE, NOW) is CircuitState.OPEN
    walk = KeyFailoverWalk(("A", "B", "C"), transient_limit=3, is_circuit_open=is_open)
    _, reservation = _reservation(admits=1, eligible=3)
    attempts = _drive(walk, {slot: 401 for slot in "ABC"}, reservation)
    assert attempts == ["A", "C"]


def test_external_4xx_block_is_scoped_to_one_credential() -> None:
    cands = _candidates(("A", "B"))
    breaker = RouteCircuitBreaker(CircuitPolicy())
    breaker.record_failure(cands["A"], HealthDomain.CREDENTIAL_SCOPE, NOW, reason="quota")
    assert breaker.quota_block_info(cands["A"], NOW)[0] is True
    assert breaker.quota_block_info(cands["B"], NOW)[0] is False
    def blocked(slot):
        return breaker.quota_block_info(cands[slot], NOW)[0]
    walk = KeyFailoverWalk(("A", "B"), transient_limit=3, is_denied=blocked)
    assert walk.next_slot() == "B"


def test_facade_cold_request_reserves_no_retry_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("BRIDGE_TRANSPORT_RETRY_BUCKET_CAPACITY", "BRIDGE_TRANSPORT_RETRY_BUCKET_RATIO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())
    config = replace(RetryBudgetConfig(), max_attempts=MAX_TOTAL_ATTEMPTS_LIMIT)
    assert facade._begin_retry_request(config, 3).reserved == 0


def test_facade_run_routes_is_wired_to_key_failover_policy() -> None:
    assert "key_failover_policy" in inspect.getsource(facade)


def test_facade_run_routes_keeps_route_cb_guard_and_retry_token_gate() -> None:
    source = inspect.getsource(facade._run_routes)
    for marker in ("acquire_cb_guard", "guard.record_error", "_retry_token", "finalize_routes_exit"):
        assert marker in source
