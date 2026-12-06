"""Проверки владения lease, отзыва и межтранспортной очереди cwd."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from typing import Literal

import pytest

from core.exec_profile_sessions import ExecBusyError, ExecSessionRegistry, ExecTurnLease
from core.exec_profile_types import ExecPlan


def plan(profile: str = "coder", generation: int = 1, scope: str = "scope") -> ExecPlan:
    return ExecPlan(
        requested_profile=profile,
        effective_profile=profile,
        execution_mode="server",
        canonical_cwd="/private/work",
        capabilities=None,
        authorization_scope=scope,
        grant_id="grant",
        config_generation=generation,
        requires_cwd_lock=profile in ("coder", "direct-full"),
    )


def wait_for_count(registry: ExecSessionRegistry, count: int) -> None:
    deadline = time.monotonic() + 2
    while len(registry.active_leases_snapshot()) != count:
        assert time.monotonic() < deadline, "Ожидающий поток не зарегистрирован"
        threading.Event().wait(0.001)


@pytest.mark.parametrize("terminal", ["COMPLETED", "UNKNOWN"])
def test_monotonic_lifecycle(terminal: Literal["COMPLETED", "UNKNOWN"]) -> None:
    lease = ExecSessionRegistry().acquire(plan())
    assert lease.phase == "AUTHORIZED" and lease.can_replay
    lease.mark_completed()
    lease.mark_unknown()
    assert lease.phase == "AUTHORIZED"
    assert lease.mark_possible_effect()
    assert not lease.mark_possible_effect()
    assert lease.possible_effect_reached and not lease.can_replay
    if terminal == "COMPLETED":
        lease.mark_completed()
    else:
        lease.mark_unknown()
    lease.mark_cancelled()
    lease.mark_completed()
    lease.mark_unknown()
    assert lease.phase == terminal and not lease.can_replay


def test_cancel_after_effect_stays_unknown() -> None:
    registry = ExecSessionRegistry()
    lease = registry.acquire(plan())
    assert lease.mark_possible_effect()
    lease.mark_cancelled()
    assert lease.phase == "UNKNOWN" and lease.possible_effect_reached
    assert not lease.can_replay
    registry.release(lease)
    assert lease.phase == "UNKNOWN"


def test_cancel_before_effect_and_secret_repr() -> None:
    lease = ExecSessionRegistry().acquire(plan())
    assert len(lease.ticket_token) == 32
    assert lease.ticket_token not in repr(lease)
    lease.request_cancel("untrusted-secret")
    assert lease.cancelled and lease.revoked
    assert not lease.mark_possible_effect() and not lease.can_replay
    assert "untrusted-secret" not in repr(lease)
    lease.mark_cancelled()
    assert lease.phase == "CANCELLED"
    with pytest.raises(FrozenInstanceError):
        setattr(lease, "plan", plan("ro"))


def test_ticket_rejects_forged_foreign_stale_off_and_released() -> None:
    registry = ExecSessionRegistry()
    lease = registry.acquire(plan())
    assert registry.verify_ticket(lease, 1)
    forged = ExecTurnLease(lease.plan, lease.owner_registry_id)
    object.__setattr__(forged, "lease_id", lease.lease_id)
    object.__setattr__(forged, "ticket_token", lease.ticket_token)
    assert not registry.verify_ticket(forged, 1)
    assert not ExecSessionRegistry().verify_ticket(lease, 1)
    assert not registry.verify_ticket(lease, 2)
    assert not registry.verify_ticket(lease, 1, feature_enabled=False)
    registry.release(forged)
    assert registry.verify_ticket(lease, 1)
    registry.release(lease)
    registry.release(lease)
    assert not registry.verify_ticket(lease, 1)
    assert not lease.mark_possible_effect()


def test_revoke_stale_then_all() -> None:
    registry = ExecSessionRegistry()
    old = registry.acquire(plan("ro"))
    new = registry.acquire(plan("ro", generation=2))
    assert old.mark_possible_effect()
    assert registry.revoke_stale(2) == 1
    assert old.revoked and old.cancelled
    assert not registry.verify_ticket(old, 1)
    old.mark_completed()
    assert old.phase == "UNKNOWN" and not old.can_replay
    assert registry.verify_ticket(new, 2)
    assert registry.revoke_all() == 2
    assert not registry.verify_ticket(new, 2)
    assert not new.mark_possible_effect()


def test_scope_and_snapshot_are_readonly() -> None:
    registry = ExecSessionRegistry()
    lease = registry.acquire(plan())
    snapshot = registry.active_leases_snapshot()
    assert snapshot == ((lease.lease_id, "grant", "AUTHORIZED"),)
    assert isinstance(snapshot, tuple) and isinstance(snapshot[0], tuple)
    assert registry.scoped_attach_allowed(lease.lease_id, "scope")
    assert not registry.scoped_attach_allowed(lease.lease_id, "another-scope")
    assert not registry.scoped_attach_allowed("forged", "scope")
    assert not registry.scoped_attach_allowed(lease.lease_id, "")
    registry.revoke_all()
    assert not registry.scoped_attach_allowed(lease.lease_id, "scope")
    registry.release(lease)
    assert snapshot[0][2] == "AUTHORIZED"
    assert registry.active_leases_snapshot() == ()


@pytest.mark.parametrize("profile", ["coder", "direct-full"])
def test_same_cwd_serializes_across_plans(profile: str) -> None:
    registry = ExecSessionRegistry()
    first = registry.acquire(plan())
    entered = threading.Event()

    def acquire_second() -> ExecTurnLease:
        lease = registry.acquire(plan(profile, scope="other-cli"))
        entered.set()
        return lease

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(acquire_second)
        wait_for_count(registry, 2)
        assert not entered.is_set()
        registry.release(first)
        second = future.result(timeout=2)
    assert entered.is_set()
    assert second.mark_possible_effect()
    registry.release(second)
    third = registry.acquire(plan(), wait_timeout_s=0)
    registry.release(third)


def test_ro_and_distinct_cwd_do_not_block() -> None:
    registry = ExecSessionRegistry()
    coder = registry.acquire(plan())
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(registry.acquire, plan("ro")) for _ in range(2)]
        readers = [future.result(timeout=2) for future in futures]
    other = registry.acquire(replace(plan(), canonical_cwd="/private/other"))
    for lease in [coder, other, *readers]:
        registry.release(lease)


def test_bounded_waiters_and_timeout_cleanup() -> None:
    registry = ExecSessionRegistry(max_cwd_waiters=1)
    first = registry.acquire(plan())
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(registry.acquire, plan(), wait_timeout_s=0.1)
        wait_for_count(registry, 2)
        with pytest.raises(ExecBusyError, match="exec_busy"):
            registry.acquire(plan())
        with pytest.raises(ExecBusyError, match="exec_busy"):
            waiting.result(timeout=2)
    assert len(registry.active_leases_snapshot()) == 1
    registry.release(first)
    registry.release(registry.acquire(plan()))


def test_active_limit_and_zero_waiters() -> None:
    registry = ExecSessionRegistry(max_active_leases=1)
    first = registry.acquire(plan("ro"))
    with pytest.raises(ExecBusyError, match="exec_busy"):
        registry.acquire(plan("ro"))
    registry.release(first)
    registry = ExecSessionRegistry(max_cwd_waiters=0)
    first = registry.acquire(plan())
    with pytest.raises(ExecBusyError, match="exec_busy"):
        registry.acquire(plan())
    registry.release(first)


@pytest.mark.parametrize("revoke", [False, True])
def test_waiting_acquire_cancelled_or_revoked(
    revoke: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_POLL_SLICE_S", "0.05")
    registry = ExecSessionRegistry()
    first = registry.acquire(plan())
    cancel = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(registry.acquire, plan(), cancel_event=cancel)
        wait_for_count(registry, 2)
        if revoke:
            registry.revoke_all()
        else:
            cancel.set()
        with pytest.raises(ExecBusyError):
            waiting.result(timeout=2)
    assert len(registry.active_leases_snapshot()) == 1
    registry.release(first)
    registry.release(registry.acquire(plan()))


def test_precancelled_acquire_and_zero_timeout() -> None:
    registry = ExecSessionRegistry()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ExecBusyError):
        registry.acquire(plan("ro"), cancel_event=cancel)
    assert registry.active_leases_snapshot() == ()
    first = registry.acquire(plan(), wait_timeout_s=0)
    with pytest.raises(ExecBusyError):
        registry.acquire(plan(), wait_timeout_s=0)
    registry.release(first)


@pytest.mark.parametrize("timeout", [-1.0, float("nan"), float("inf")])
def test_invalid_timeout_is_closed(timeout: float) -> None:
    with pytest.raises(ValueError):
        ExecSessionRegistry(cwd_wait_timeout_s=timeout)
    registry = ExecSessionRegistry()
    with pytest.raises(ExecBusyError):
        registry.acquire(plan(), wait_timeout_s=timeout)
    assert registry.active_leases_snapshot() == ()
