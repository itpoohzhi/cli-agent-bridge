"""Tests for bounded resident-process allocation and teardown."""

from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_pool import (
    ResidentProcessPool,
    SlotLeaseTimeoutError,
)
from core.stdio_resident.types import SlotAffinityKey

ROOT = Path(__file__).resolve().parents[1]
FAKE_PROCESS = ROOT / "tests" / "stdio_fake_agent.py"


def _config(*, max_slots: int = 2, lease_wait_s: float = 0.1) -> StdioPoolConfig:
    return StdioPoolConfig(
        max_slots=max_slots,
        idle_timeout_s=30.0,
        ttl_s=30.0,
        max_rss_bytes=128 * 1024 * 1024,
        lease_wait_s=lease_wait_s,
        cancel_grace_s=0.2,
        shutdown_timeout_s=0.2,
        enabled=True,
    )


def _key(name: str) -> SlotAffinityKey:
    return SlotAffinityKey(
        owner_hash=f"owner-{name}",
        chat_key=f"chat-{name}",
        backend_id="stdio",
        model="test-model",
        effort="test",
        cwd_norm=str(ROOT),
    )


def _argv() -> list[str]:
    return [sys.executable, str(FAKE_PROCESS), "--protocol", "stream-json"]


def test_pool_acquire_and_reuse_affinity() -> None:
    pool = ResidentProcessPool(_config())
    try:
        first = pool.acquire(_key("same"), _argv, str(ROOT))
        first_pid = first.handle.pid
        pool.release(first.slot_id)

        second = pool.acquire(_key("same"), _argv, str(ROOT))

        assert second.slot_id == first.slot_id
        assert second.handle.pid == first_pid
        pool.release(second.slot_id)
    finally:
        pool.shutdown()


def test_pool_lru_eviction_ready_only() -> None:
    pool = ResidentProcessPool(_config(max_slots=2))
    try:
        oldest = pool.acquire(_key("oldest"), _argv, str(ROOT))
        oldest_pid = oldest.handle.pid
        pool.release(oldest.slot_id)
        time.sleep(0.01)

        newest = pool.acquire(_key("newest"), _argv, str(ROOT))
        newest_pid = newest.handle.pid
        pool.release(newest.slot_id)

        replacement = pool.acquire(_key("replacement"), _argv, str(ROOT))

        assert not oldest.handle.is_alive()
        assert newest.handle.is_alive()
        assert replacement.handle.pid not in {oldest_pid, newest_pid}
        pool.release(replacement.slot_id)
    finally:
        pool.shutdown()


def test_pool_backpressure_when_full_busy() -> None:
    pool = ResidentProcessPool(_config(max_slots=1, lease_wait_s=0.1))
    held = pool.acquire(_key("held"), _argv, str(ROOT))
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                pool.acquire,
                _key("waiting"),
                _argv,
                str(ROOT),
            )
            error = future.exception(timeout=1.0)
            assert isinstance(error, SlotLeaseTimeoutError)
    finally:
        pool.release(held.slot_id, cancel=True)
        pool.shutdown()


def test_pool_cancel_tears_down_and_spawns_new_pid() -> None:
    pool = ResidentProcessPool(_config(max_slots=1))
    try:
        canceled = pool.acquire(_key("cancel"), _argv, str(ROOT))
        old_pid = canceled.handle.pid

        pool.release(canceled.slot_id, cancel=True)
        replacement = pool.acquire(_key("cancel"), _argv, str(ROOT))

        assert not canceled.handle.is_alive()
        assert replacement.handle.pid != old_pid
        pool.release(replacement.slot_id)
    finally:
        pool.shutdown()


def test_pool_configurable_shutdown() -> None:
    pool = ResidentProcessPool(_config(max_slots=2))
    first = pool.acquire(_key("first"), _argv, str(ROOT))
    second = pool.acquire(_key("second"), _argv, str(ROOT))

    pool.shutdown()

    assert not first.handle.is_alive()
    assert not second.handle.is_alive()


def test_shared_config_normalization_and_legacy_default() -> None:
    from dataclasses import replace

    assert StdioPoolConfig().max_total_slots is None
    assert StdioPoolConfig.from_env({}).max_total_slots is None
    for raw, expected in ((-1, 1), (0, 1), (1, 1), (20, 20), (64, 64), (99, 64)):
        config = StdioPoolConfig(max_slots=2, max_slots_per_principal=99, max_total_slots=raw)
        assert config.max_total_slots == expected
        assert config.max_slots_per_principal == 2
        assert replace(config, max_slots_per_principal=0).max_slots_per_principal == 2


def test_real_shared_pool_cross_bucket_lru_eviction() -> None:
    from dataclasses import replace

    pool = ResidentProcessPool(replace(_config(max_slots=20), max_total_slots=20, max_ephemeral_slots=20))
    try:
        entries = [pool.acquire(_key(str(i)), _argv, str(ROOT)) for i in range(20)]
        for i, entry in enumerate(entries):
            pool.release(entry.slot_id)
            entry.last_used_mono = float(i)
        replacement = pool.acquire(_key("ephemeral"), _argv, str(ROOT), is_ephemeral=True)
        assert replacement.is_ephemeral
        assert len(pool._slots) == 20
        assert not entries[0].handle.is_alive()
        assert all(entry.handle.is_alive() for entry in entries[1:])
    finally:
        pool.shutdown()


@pytest.mark.parametrize("teardown", ["cancel", "failure", "ephemeral", "idle", "maintenance"])
def test_shared_budget_remains_reserved_during_teardown(monkeypatch, teardown) -> None:
    import threading
    from dataclasses import replace

    pool = ResidentProcessPool(replace(_config(max_slots=1), max_total_slots=1))
    held = pool.acquire(_key("held"), _argv, str(ROOT), is_ephemeral=teardown == "ephemeral")
    if teardown in ("idle", "maintenance"):
        pool.release(held.slot_id)
    if teardown == "maintenance":
        held.last_used_mono = -1000.0
    terminating, proceed = threading.Event(), threading.Event()
    terminate = pool._terminate

    def blocked_terminate(entry, grace_s):
        terminating.set()
        assert proceed.wait(2)
        terminate(entry, grace_s)

    monkeypatch.setattr(pool, "_terminate", blocked_terminate)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            if teardown == "idle":
                future = executor.submit(pool.close_if_idle, held.slot_id, held.handle.generation)
            elif teardown == "maintenance":
                future = executor.submit(pool._maintenance_step)
            else:
                future = executor.submit(
                    pool.release, held.slot_id, cancel=teardown == "cancel", success=teardown != "failure",
                )
            try:
                assert terminating.wait(2)
                with pytest.raises(SlotLeaseTimeoutError):
                    pool.acquire(_key("overflow"), _argv, str(ROOT), is_ephemeral=True)
                assert len(pool._slots) + len(pool._closing_slot_ids) == 1
                assert pool.close_if_idle(held.slot_id, held.handle.generation) is False
            finally:
                proceed.set()
            result = future.result(timeout=2)
            assert result is (None if teardown == "maintenance" else True)
        assert len(pool._slots) == 0
        monkeypatch.setattr(pool, "_terminate", terminate)
        replacement = pool.acquire(_key("replacement"), _argv, str(ROOT), is_ephemeral=True)
        assert replacement.handle.pid != held.handle.pid
        assert len(pool._slots) == 1
    finally:
        proceed.set()
        monkeypatch.setattr(pool, "_terminate", terminate)
        pool.shutdown()


def test_shared_release_does_not_restore_reaped_quarantine(monkeypatch) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from core.stdio_resident import process_pool
    from core.stdio_resident.types import SlotState

    pool = ResidentProcessPool(StdioPoolConfig(max_total_slots=1))
    held = process_pool._SlotEntry(
        slot_id="held", affinity_key=_key("held"), handle=SimpleNamespace(),
        state=SlotState.BUSY, last_used_mono=0, lease_id="lease",
    )
    replacement = replace(held, slot_id="replacement")
    pool._slots[held.slot_id] = held

    def finish_teardown(entry, grace):
        entry.dead = True
        # Another acquire reaps the now-dead group and uses its capacity
        # before release's final bookkeeping regains the condition lock.
        pool._slots.pop(entry.slot_id, None)
        pool._closing_slot_ids.discard(entry.slot_id)
        pool._slots[replacement.slot_id] = replacement

    monkeypatch.setattr(pool, "_finish_teardown", finish_teardown)
    assert pool.release(held.slot_id, cancel=True)
    assert list(pool._slots) == [replacement.slot_id]


@pytest.mark.parametrize("cancel", [True, False])
def test_shared_teardown_events(monkeypatch, cancel):
    from dataclasses import replace
    from core.stdio_resident.types import SlotEvent

    pool = ResidentProcessPool(replace(_config(), max_total_slots=2))
    held = pool.acquire(_key("events"), _argv, str(ROOT))
    events = []
    transition = pool._transition

    def record(entry, event):
        events.append(event)
        return transition(entry, event)

    monkeypatch.setattr(pool, "_transition", record)
    try:
        pool.release(held.slot_id, cancel=cancel, success=False)
        assert events == ([SlotEvent.CancelRequested, SlotEvent.CancelConfirmed] if cancel
                          else [SlotEvent.WriteError, SlotEvent.TeardownDone])
    finally:
        pool.shutdown()


def test_shared_shutdown_during_teardown(monkeypatch):
    import threading
    from dataclasses import replace

    pool = ResidentProcessPool(replace(_config(), max_total_slots=2))
    held = pool.acquire(_key("shutdown"), _argv, str(ROOT))
    entered, proceed = threading.Event(), threading.Event()
    calls = []
    terminate = pool._terminate

    def blocked(entry, grace):
        calls.append(entry.slot_id)
        entered.set()
        assert proceed.wait(3)
        terminate(entry, grace)

    monkeypatch.setattr(pool, "_terminate", blocked)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(pool.release, held.slot_id, cancel=True)
        try:
            assert entered.wait(3)
            pool.shutdown()
        finally:
            proceed.set()
        assert future.result(timeout=3)
    assert calls == [held.slot_id]
    assert not pool._closing_slot_ids


def test_shared_unexpected_terminate_error(monkeypatch):
    from dataclasses import replace

    pool = ResidentProcessPool(replace(_config(), max_total_slots=1))
    held = pool.acquire(_key("error"), _argv, str(ROOT))
    terminate = pool._terminate

    def broken(entry, grace):
        terminate(entry, grace)
        raise RuntimeError("unexpected teardown failure")

    monkeypatch.setattr(pool, "_terminate", broken)
    try:
        pool.release(held.slot_id, cancel=True)
        assert not pool._closing_slot_ids
        monkeypatch.setattr(pool, "_terminate", terminate)
        replacement = pool.acquire(_key("after-error"), _argv, str(ROOT))
        assert replacement.slot_id != held.slot_id
    finally:
        monkeypatch.setattr(pool, "_terminate", terminate)
        pool.shutdown()


def test_shared_multithread_live_budget(monkeypatch):
    import threading
    from dataclasses import replace
    from core.stdio_resident import process_pool

    lock = threading.Lock()
    live = peak = 0

    class Handle:
        generation = 0
        created_at_mono = time.monotonic()
        _pgid_dead = True

        def __init__(self):
            nonlocal live, peak
            self.alive = True
            with lock:
                live += 1
                peak = max(peak, live)

        def is_alive(self):
            return self.alive

        def advance_generation(self):
            self.generation += 1

        def terminate_gracefully(self, grace_s):
            nonlocal live
            with lock:
                assert self.alive
                self.alive = False
                live -= 1

    monkeypatch.setattr(process_pool.ResidentProcessHandle, "spawn", lambda *a, **kw: Handle())
    pool = ResidentProcessPool(replace(_config(max_slots=20, lease_wait_s=10),
                                       enabled=False, max_total_slots=20, max_ephemeral_slots=20))
    barrier = threading.Barrier(30)

    def worker(index):
        barrier.wait(timeout=5)
        for turn in range(10):
            entry = pool.acquire(_key(f"{index}-{turn}"), _argv, str(ROOT), is_ephemeral=index % 2 == 0)
            pool.release(entry.slot_id, cancel=True)

    try:
        with ThreadPoolExecutor(max_workers=30) as executor:
            list(executor.map(worker, range(30)))
        assert 0 < peak <= 20
        assert live == 0
        assert not pool._closing_slot_ids
    finally:
        pool.shutdown()
