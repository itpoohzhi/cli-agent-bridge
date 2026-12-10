"""Проверки монотонности эпох, отбрасывания старых проб и конкурентного доступа."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from threading import Barrier
from uuid import UUID

import pytest

from core.sq_epoch import EpochOwner, EpochStamp
from core.sq_types import Outcome, PairKey, ProbeResult


def _probe(epoch: int) -> ProbeResult:
    """Создаёт результат пробы с заданной эпохой."""
    return ProbeResult(PairKey("model", "route"), epoch, Outcome.SUCCESS, 0.0)


def _assert_current_only(owner: EpochOwner, history: list[EpochStamp]) -> int:
    """Проверяет текущую пару и считает ошибочно принятые старые результаты."""
    current = owner.current()
    assert owner.accept_probe_result(_probe(current.epoch), current.boot_id) is True
    assert owner.accept_probe_result(_probe(current.epoch)) is True
    accepted = 0
    for stale in history:
        accepted += owner.accept_probe_result(_probe(stale.epoch), stale.boot_id)
        assert owner.accept_probe_result(_probe(stale.epoch)) is False
        assert owner.accept_probe_result(_probe(stale.epoch), current.boot_id) is False
        if stale.boot_id != current.boot_id:
            accepted += owner.accept_probe_result(_probe(current.epoch), stale.boot_id)
    assert accepted == 0
    return accepted


def test_hundred_on_off_on_restart_cycles() -> None:
    """Сто циклов смены режима и загрузки не допускают ни одного старого результата."""
    owner = EpochOwner()
    history: list[EpochStamp] = []
    boot_ids = {owner.boot_id}
    stale_accepted = 0
    for _ in range(100):
        stamp_on = owner.current()
        stamp_off = owner.bump("OFF")
        history.append(stamp_on)
        stale_accepted += _assert_current_only(owner, history)
        stamp_on_again = owner.bump("ON")
        history.append(stamp_off)
        stale_accepted += _assert_current_only(owner, history)
        stamp_restart = owner.restart()
        history.append(stamp_on_again)
        assert stamp_on.epoch < stamp_off.epoch < stamp_on_again.epoch < stamp_restart.epoch
        assert stamp_on.boot_id == stamp_off.boot_id == stamp_on_again.boot_id
        assert stamp_restart.boot_id not in boot_ids
        boot_ids.add(stamp_restart.boot_id)
        stale_accepted += _assert_current_only(owner, history)
    assert stale_accepted == 0
    assert owner.epoch == 301
    assert len(boot_ids) == 101


def test_defaults_and_immutable_snapshot() -> None:
    """UUID4 создаётся по умолчанию, а снимок не меняется вместе с владельцем."""
    owner = EpochOwner()
    stamp = owner.current()
    assert UUID(stamp.boot_id).version == 4
    assert stamp.epoch == owner.epoch == 1
    assert stamp.boot_id == owner.boot_id
    with pytest.raises(FrozenInstanceError):
        setattr(stamp, "epoch", 99)
    assert not hasattr(stamp, "__dict__")
    assert owner.bump() == EpochStamp(stamp.boot_id, 2)
    assert stamp.epoch == 1


def test_explicit_identity_and_epoch_matching() -> None:
    """Явные настройки сохраняются; будущие эпохи и чужие загрузки отвергаются."""
    owner = EpochOwner("boot-a", 7)
    assert owner.current() == EpochStamp("boot-a", 7)
    assert owner.is_current(7) is True
    assert owner.is_current(7, "boot-a") is True
    assert owner.is_current(6) is False
    assert owner.is_current(8) is False
    assert owner.is_current(7, "boot-b") is False
    assert owner.accept_probe_result(_probe(8), "boot-a") is False
    assert owner.restart("boot-b") == EpochStamp("boot-b", 8)
    assert owner.accept_probe_result(_probe(8), "boot-a") is False
    assert owner.accept_probe_result(_probe(7), "boot-b") is False
    assert owner.accept_probe_result(_probe(8), "boot-b") is True


@pytest.mark.parametrize("boot_id", ["", " ", "\t\n"])
def test_invalid_boot_id(boot_id: str) -> None:
    """Пустая загрузка отвергается при создании и перезапуске без изменения состояния."""
    with pytest.raises(ValueError):
        EpochOwner(boot_id)
    owner = EpochOwner("boot-a")
    before = owner.current()
    with pytest.raises(ValueError):
        owner.restart(boot_id)
    assert owner.current() == before


@pytest.mark.parametrize("epoch", [0, -1])
def test_invalid_initial_epoch(epoch: int) -> None:
    """Неположительная начальная эпоха недопустима."""
    with pytest.raises(ValueError):
        EpochOwner(initial_epoch=epoch)


def test_restart_refuses_same_boot_id() -> None:
    """Повтор текущей загрузки не меняет ни эпоху, ни загрузку."""
    owner = EpochOwner("boot-a", 10)
    with pytest.raises(ValueError):
        owner.restart("boot-a")
    assert owner.current() == EpochStamp("boot-a", 10)


def test_concurrent_bumps_and_reads() -> None:
    """Параллельные записи не теряются, чтения монотонны, старые эпохи отвергаются."""
    owner = EpochOwner("boot-a")
    workers, iterations = 8, 100
    barrier = Barrier(workers)

    def exercise(worker: int) -> list[int]:
        """Синхронно начинает записи либо чтения и проверяет допустимые гонки снимков."""
        barrier.wait()
        written: list[int] = []
        previous = owner.current()
        for _ in range(iterations):
            if worker % 2 == 0:
                written.append(owner.bump().epoch)
            stamp = owner.current()
            assert stamp.epoch >= previous.epoch
            assert stamp.boot_id == "boot-a"
            assert owner.is_current(stamp.epoch - 1, stamp.boot_id) is False
            matched = owner.is_current(stamp.epoch, stamp.boot_id)
            after = owner.current()
            assert after.epoch >= stamp.epoch
            assert matched or after.epoch > stamp.epoch
            previous = stamp
        return written

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(exercise, range(workers)))
    epochs = [epoch for batch in results for epoch in batch]
    expected = workers // 2 * iterations
    assert sorted(epochs) == list(range(2, expected + 2))
    assert owner.current() == EpochStamp("boot-a", expected + 1)
