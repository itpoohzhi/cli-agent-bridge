"""Тесты межпоколенческого реестра байтового резервирования памяти."""

from __future__ import annotations

import threading
import time

import pytest

from core.sizing_reservation import (
    HostMemoryBudget,
    ReservationStats,
    SizingReservationLedger,
)

MIB = 1024 * 1024
GIB = 1024 * MIB


def test_r4_seat2_cross_generation_4gib_regression() -> None:
    """Старое поколение (2727.5 MiB) блокирует новое (1500 MiB) до освобождения."""
    budget = HostMemoryBudget(
        mem_limit_bytes=4 * GIB,
        mem_shared_bytes=256 * MIB,
        rss_budget_milli=800,
    )
    ledger = SizingReservationLedger(budget)
    old_slot_bytes = int(2727.5 * MIB)
    new_slot_bytes = 1500 * MIB

    assert ledger.admissible_concurrency(old_slot_bytes) == 1
    assert ledger.admissible_concurrency(new_slot_bytes) == 2

    gen1_lease = ledger.try_reserve(generation=1, slot_rss_bytes=old_slot_bytes)
    assert gen1_lease is not None
    assert gen1_lease.generation == 1
    assert gen1_lease.slot_rss_bytes == old_slot_bytes
    assert not gen1_lease.released

    # Несмотря на W=2 для нового поколения, сумма 2727.5 + 1500 + 256 > 3276.8 MiB.
    assert ledger.try_reserve(generation=2, slot_rss_bytes=new_slot_bytes) is None
    assert ledger.reserved_bytes == old_slot_bytes
    assert ledger.active_slots == 1

    gen1_lease.release()
    assert gen1_lease.released
    assert ledger.reserved_bytes == 0
    assert ledger.active_slots == 0

    gen2_first = ledger.try_reserve(generation=2, slot_rss_bytes=new_slot_bytes)
    gen2_second = ledger.try_reserve(generation=2, slot_rss_bytes=new_slot_bytes)
    assert gen2_first is not None
    assert gen2_second is not None
    assert ledger.active_slots == 2
    assert ledger.reserved_bytes == 2 * new_slot_bytes
    assert ledger.try_reserve(generation=2, slot_rss_bytes=new_slot_bytes) is None

    gen2_first.release()
    gen2_second.release()
    assert ledger.reserved_bytes == 0
    assert ledger.active_slots == 0


def test_budget_downscale_keeps_active_leases_and_blocks_new_admissions() -> None:
    """Снижение бюджета не сбрасывает активные аренды и блокирует новые до дренажа."""
    initial = HostMemoryBudget(mem_limit_bytes=14 * GIB, mem_shared_bytes=256 * MIB)
    ledger = SizingReservationLedger(initial)
    slot_bytes = 2000 * MIB

    leases = [ledger.try_reserve(generation=1, slot_rss_bytes=slot_bytes) for _ in range(4)]
    assert all(lease is not None for lease in leases)
    active_leases = [lease for lease in leases if lease is not None]
    assert ledger.active_slots == 4
    assert ledger.reserved_bytes == 4 * slot_bytes

    downscaled = HostMemoryBudget(
        mem_limit_bytes=4 * GIB,
        mem_shared_bytes=256 * MIB,
        max_slots=1,
    )
    ledger.update_budget(downscaled)
    assert ledger.budget == downscaled

    stats = ledger.snapshot_stats()
    assert stats == ReservationStats(
        reserved_bytes=4 * slot_bytes,
        active_slots=4,
        usable_bytes=downscaled.usable_bytes,
        available_bytes=0,
    )
    assert all(not lease.released for lease in active_leases)
    assert ledger.try_reserve(generation=2, slot_rss_bytes=100 * MIB) is None

    # Освобождение трёх из четырёх аренд оставляет active_slots == 1 == max_slots.
    for lease in active_leases[:3]:
        lease.release()
    assert ledger.active_slots == 1
    assert ledger.try_reserve(generation=2, slot_rss_bytes=100 * MIB) is None

    active_leases[3].release()
    assert ledger.active_slots == 0
    assert ledger.reserved_bytes == 0
    admitted = ledger.try_reserve(generation=2, slot_rss_bytes=100 * MIB)
    assert admitted is not None
    admitted.release()


def test_usable_bytes_boundary_conditions() -> None:
    """Точные границы usable_bytes - 1, usable_bytes и usable_bytes + 1."""
    budget = HostMemoryBudget(
        mem_limit_bytes=4 * GIB,
        mem_shared_bytes=256 * MIB,
        rss_budget_milli=800,
    )
    usable = budget.usable_bytes
    expected_usable = (4 * GIB * 800) // 1000 - 256 * MIB
    assert usable == expected_usable

    ledger = SizingReservationLedger(budget)
    assert ledger.try_reserve(generation=1, slot_rss_bytes=usable + 1) is None

    exact = ledger.try_reserve(generation=1, slot_rss_bytes=usable)
    assert exact is not None
    assert ledger.snapshot_stats().available_bytes == 0
    assert ledger.try_reserve(generation=1, slot_rss_bytes=1) is None
    exact.release()

    almost = ledger.try_reserve(generation=1, slot_rss_bytes=usable - 1)
    assert almost is not None
    assert ledger.snapshot_stats().available_bytes == 1
    assert ledger.try_reserve(generation=1, slot_rss_bytes=2) is None
    last_byte = ledger.try_reserve(generation=1, slot_rss_bytes=1)
    assert last_byte is not None
    assert ledger.snapshot_stats().available_bytes == 0
    almost.release()
    last_byte.release()

    exhausted = HostMemoryBudget(
        mem_limit_bytes=256 * MIB,
        mem_shared_bytes=512 * MIB,
        rss_budget_milli=800,
    )
    assert exhausted.usable_bytes == 0
    exhausted_ledger = SizingReservationLedger(exhausted)
    assert exhausted_ledger.try_reserve(generation=1, slot_rss_bytes=1) is None
    assert exhausted_ledger.admissible_concurrency(1) == 0


def test_idempotent_double_release_and_context_manager_exception_safety() -> None:
    """Повторное освобождение идемпотентно, исключение в with освобождает аренду."""
    ledger = SizingReservationLedger(
        HostMemoryBudget(mem_limit_bytes=4 * GIB, mem_shared_bytes=256 * MIB)
    )
    slot_bytes = 512 * MIB

    lease = ledger.try_reserve(generation=1, slot_rss_bytes=slot_bytes)
    assert lease is not None
    with lease as entered:
        assert entered is lease
        lease.release()
        lease.release()
        assert lease.released
        assert ledger.reserved_bytes == 0
        assert ledger.active_slots == 0
    lease.release()
    assert ledger.reserved_bytes == 0
    assert ledger.active_slots == 0

    failing_lease = ledger.try_reserve(generation=2, slot_rss_bytes=slot_bytes)
    assert failing_lease is not None
    with pytest.raises(RuntimeError, match="boom"):
        with failing_lease:
            assert ledger.active_slots == 1
            raise RuntimeError("boom")
    assert failing_lease.released
    assert ledger.reserved_bytes == 0
    assert ledger.active_slots == 0


def test_multithreaded_stress_never_exceeds_budget_and_drains_cleanly() -> None:
    """16 потоков по 50 попыток не превышают usable_bytes и полностью освобождают память."""
    budget = HostMemoryBudget(
        mem_limit_bytes=4 * GIB,
        mem_shared_bytes=256 * MIB,
        rss_budget_milli=800,
    )
    ledger = SizingReservationLedger(budget)
    num_threads = 16
    attempts_per_thread = 50
    slot_sizes = (300 * MIB, 500 * MIB, 750 * MIB, 1024 * MIB)
    barrier = threading.Barrier(num_threads)
    peak_lock = threading.Lock()
    peak_reserved = 0
    admitted_total = 0
    errors: list[BaseException] = []

    def worker(thread_id: int) -> None:
        nonlocal peak_reserved, admitted_total
        try:
            barrier.wait()
            for step in range(attempts_per_thread):
                slot_bytes = slot_sizes[(thread_id + step) % len(slot_sizes)]
                generation = (step % 3) + 1
                lease = ledger.try_reserve(generation=generation, slot_rss_bytes=slot_bytes)
                if lease is None:
                    continue
                with lease:
                    stats = ledger.snapshot_stats()
                    assert stats.reserved_bytes <= stats.usable_bytes
                    with peak_lock:
                        peak_reserved = max(peak_reserved, stats.reserved_bytes)
                        admitted_total += 1
                    time.sleep(0.0001)
        except BaseException as exc:
            with peak_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(idx,)) for idx in range(num_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert admitted_total > 0
    assert 0 < peak_reserved <= budget.usable_bytes
    assert ledger.reserved_bytes == 0
    assert ledger.active_slots == 0


def test_admissible_concurrency_scales_across_host_sizes() -> None:
    """admissible_concurrency корректно масштабирует W для 4 GiB, 14 GiB и 64 GiB."""
    slot_bytes = 1500 * MIB
    shared = 256 * MIB

    ledger_4 = SizingReservationLedger(HostMemoryBudget(4 * GIB, shared, 800))
    ledger_14 = SizingReservationLedger(HostMemoryBudget(14 * GIB, shared, 800))
    ledger_64 = SizingReservationLedger(HostMemoryBudget(64 * GIB, shared, 800))
    ledger_capped = SizingReservationLedger(
        HostMemoryBudget(64 * GIB, shared, 800, max_slots=5)
    )

    assert ledger_4.admissible_concurrency(slot_bytes) == 2
    assert ledger_14.admissible_concurrency(slot_bytes) == 7
    assert ledger_64.admissible_concurrency(slot_bytes) == 34
    assert ledger_capped.admissible_concurrency(slot_bytes) == 5
    assert ledger_4.admissible_concurrency(ledger_4.budget.usable_bytes + 1) == 0


def test_validation_errors() -> None:
    """Некорректные значения бюджета и размера слота отклоняются с ValueError."""
    with pytest.raises(ValueError, match="mem_limit_bytes"):
        HostMemoryBudget(mem_limit_bytes=0, mem_shared_bytes=0)
    with pytest.raises(ValueError, match="mem_shared_bytes"):
        HostMemoryBudget(mem_limit_bytes=GIB, mem_shared_bytes=-1)
    with pytest.raises(ValueError, match="rss_budget_milli"):
        HostMemoryBudget(mem_limit_bytes=GIB, mem_shared_bytes=0, rss_budget_milli=0)
    with pytest.raises(ValueError, match="rss_budget_milli"):
        HostMemoryBudget(mem_limit_bytes=GIB, mem_shared_bytes=0, rss_budget_milli=1001)
    with pytest.raises(ValueError, match="max_slots"):
        HostMemoryBudget(mem_limit_bytes=GIB, mem_shared_bytes=0, max_slots=-1)

    ledger = SizingReservationLedger(HostMemoryBudget(4 * GIB, 256 * MIB))
    with pytest.raises(ValueError, match="slot_rss_bytes"):
        ledger.try_reserve(generation=1, slot_rss_bytes=0)
    with pytest.raises(ValueError, match="slot_rss_bytes"):
        ledger.try_reserve(generation=1, slot_rss_bytes=-10)
    with pytest.raises(ValueError, match="slot_rss_bytes"):
        ledger.admissible_concurrency(0)
