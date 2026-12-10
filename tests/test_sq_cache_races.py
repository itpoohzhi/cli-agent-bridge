"""Гонки атомарного зеркала: поколения, файловая безопасность и скорость."""

import json
import os
import random
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast

import pytest

from core.sq_cache_lock import CacheLockError, LockedCacheMirror
from core.sq_cache_projection import CacheProjectionDelta


def _delta(key: str, action: str, stamp: tuple[str, int, int],
           expires: float = 1000.0) -> CacheProjectionDelta:
    """Создаёт намерение без зависимости от планировщика."""
    return CacheProjectionDelta(key, action, expires, *stamp)


def _json(path: Path) -> dict[str, object]:
    """Проверяет JSON обычным чтением параллельно атомарным заменам."""
    value: object = json.loads(path.read_text())
    assert isinstance(value, dict)
    return cast("dict[str, object]", value)


def _race_worker(path: Path, worker: int, barrier: threading.Barrier) -> int:
    """Исполняет 1000 операций с проверкой каждой публикации и старых намерений."""
    mirror = LockedCacheMirror(path)
    key = f"model-{worker}@transport"
    barrier.wait()
    operations = 0
    for iteration in range(200):
        epoch = iteration // 20 + 1
        boot = f"boot-{epoch}"
        version = iteration % 20 * 4
        newest = (boot, epoch, version + 3)
        cleared = (boot, epoch, version + 4)
        stale = (boot, epoch, version + 1)
        if iteration % 2 == 0:
            stale = (f"boot-{epoch - 1}", epoch - 1, 99999)
        steps = (
            (_delta(key, "set", newest), True, 1),
            (_delta(key, "clear", (boot, epoch, version + 2)), True, 0),
            (_delta(key, "clear", cleared), False, 1),
            (_delta(key, "set", stale), False, 0),
            (_delta(key, "clear", stale), False, 0),
        )
        for delta, present, accepted in steps:
            result = mirror.apply_deltas((delta,), 100.0)
            assert result.applied == accepted
            assert (key in mirror.read_active(100.0)) == present
            assert (key in _json(path)) == present
            operations += 1
    return operations


def test_ten_thousand_interleaved_operations(tmp_path: Path) -> None:
    """10 потоков не воскрешают удалённое и не удаляют более новое: 10 000 операций."""
    path = tmp_path / "quota.json"
    barrier = threading.Barrier(10)
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [pool.submit(_race_worker, path, worker, barrier) for worker in range(10)]
        assert sum(future.result() for future in futures) == 10_000
    mirror = LockedCacheMirror(path)
    assert mirror.read_active(100.0) == {}
    assert len(cast(dict[str, object], _json(path)["_tombstones"])) == 10
    assert path.stat().st_ino != mirror.lock_path.stat().st_ino
    assert mirror.lock_path == tmp_path / "quota.json.lock"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_same_key_contenders(tmp_path: Path) -> None:
    """Независимые экземпляры конкурируют за один ключ и сходятся к максимуму."""
    path = tmp_path / "quota.json"
    deltas = [_delta("k", "clear" if v % 2 else "set", ("b", 1, v))
              for v in range(1, 101)]
    random.Random(11).shuffle(deltas)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda d: LockedCacheMirror(path).apply_deltas((d,), 1),
                                deltas))
    assert sum(result.applied for result in results) >= 1
    mirror = LockedCacheMirror(path)
    assert mirror.read_active(1)["k"]["mirror_version"] == 100
    assert mirror.clear_key("k", ("b", 1, 101), 1)
    assert mirror.apply_deltas((_delta("k", "set", ("b", 1, 100)),), 1).applied == 0
    assert mirror.read_active(1) == {}


def test_batch_performance(tmp_path: Path) -> None:
    """Пакет из 128 ключей укладывается в 100 мс вместе с записью файла."""
    mirror = LockedCacheMirror(tmp_path / "quota.json")
    deltas = tuple(_delta(f"k-{i}", "set", ("b", 1, i)) for i in range(128))
    started = time.perf_counter()
    result = mirror.apply_deltas(deltas, 1.0)
    elapsed = time.perf_counter() - started
    assert elapsed <= 0.100, f"128 ключей: {elapsed * 1000:.3f} мс"
    assert result.applied == 128
    assert len(mirror.read_active(1.0)) == 128


@pytest.mark.parametrize("target", ["cache", "lock"])
@pytest.mark.parametrize("dangling", [False, True])
def test_symlinks_fail_closed(tmp_path: Path, target: str, dangling: bool) -> None:
    """Существующие и висячие симлинки запрещены для обоих файлов."""
    path = tmp_path / "quota.json"
    victim = tmp_path / "victim"
    if not dangling:
        victim.write_text("{}")
    mirror = LockedCacheMirror(path)
    link = path if target == "cache" else mirror.lock_path
    link.symlink_to(victim)
    with pytest.raises(CacheLockError):
        mirror.apply_deltas((_delta("k", "set", ("b", 1, 1)),), 1)
    with pytest.raises(CacheLockError):
        mirror.read_active(1)
    with pytest.raises(CacheLockError):
        mirror.clear_key("k", ("b", 1, 2), 1)
    assert link.is_symlink()
    assert victim.read_text() == "{}" if not dangling else not victim.exists()


@pytest.mark.parametrize("payload", [
    "{", "[]", '{"k":null}', '{"k":{"expires_at":true,"reason":"r"}}',
    '{"k":{"expires_at":NaN,"reason":"r"}}',
    '{"k":{"expires_at":99,"reason":"r","mirror_epoch":1}}',
    '{"k":{"expires_at":99,"reason":"r","mirror_version":1.5,"mirror_boot_id":"b"}}',
    '{"k":{"expires_at":99,"reason":"r","mirror_version":1.5,"mirror_epoch":null}}',
    '{"k":{"expires_at":99,"reason":"r","mirror_version":1.5,"mirror_boot_id":null}}',
    '{"_tombstones":{"k":{}}}', '{"k":{},"k":{}}',
])
def test_corruption_preserved(tmp_path: Path, payload: str) -> None:
    """Повреждение не затирается ни чтением, ни записью, ни удалением."""
    path = tmp_path / "quota.json"
    path.write_text(payload)
    mirror = LockedCacheMirror(path)
    with pytest.raises(CacheLockError):
        mirror.read_active(1)
    with pytest.raises(CacheLockError):
        mirror.apply_deltas((_delta("k", "set", ("b", 1, 1)),), 1)
    with pytest.raises(CacheLockError):
        mirror.clear_key("k", ("b", 1, 1), 1)
    assert path.read_text() == payload


def test_tombstones_survive_restart_and_time(tmp_path: Path) -> None:
    """Удаление отсутствующего ключа защищает после перезапуска и любого TTL."""
    path = tmp_path / "quota.json"
    assert LockedCacheMirror(path).clear_key("k", ("b", 3, 5), 1)
    mirror = LockedCacheMirror(path)
    old = _delta("k", "set", ("a", 2, 999), expires=1e12)
    equal = _delta("k", "set", ("b", 3, 5), expires=1e12)
    assert mirror.apply_deltas((old, equal), 1e9).rejected == 2
    assert mirror.read_active(1e9) == {}
    assert mirror.apply_deltas((_delta("k", "set", ("c", 4, 0), 1e12),), 1e9).applied == 1
    assert not mirror.clear_key("k", ("b", 3, 9999), 1e9)


def test_expiry_retains_version_and_legacy_entries(tmp_path: Path) -> None:
    """Истечение удаляет значение, сохраняя поколение и совместимые чужие записи."""
    path = tmp_path / "quota.json"
    path.write_text('{"legacy":{"expires_at":999,"reason":"legacy"}}')
    mirror = LockedCacheMirror(path)
    assert mirror.apply_deltas((_delta("k", "set", ("b", 1, 8), 10),), 1).applied == 1
    result = mirror.apply_deltas((), 10)
    assert result.pruned == 1
    assert set(mirror.read_active(10)) == {"legacy"}
    assert mirror.apply_deltas((_delta("k", "set", ("b", 1, 7)),), 10).rejected == 1
    assert mirror.apply_deltas((_delta("k", "set", ("b", 1, 9), 10),), 10).applied == 1
    assert "k" not in mirror.read_active(10)
    assert mirror.apply_deltas((_delta("k", "set", ("b", 1, 8)),), 10).rejected == 1


@pytest.mark.parametrize("action", ["set", "clear"])
def test_legacy_quarantine_version_can_be_replaced(tmp_path: Path, action: str) -> None:
    """Legacy mirror_version не мешает чтению, обновлению и удалению через SQ."""
    path = tmp_path / "quota.json"
    legacy = {"expires_at": 999.0, "reason": "quarantine_v2", "mirror_version": 1234.5}
    path.write_text(json.dumps({"k": legacy}))
    mirror = LockedCacheMirror(path)
    assert mirror.read_active(1) == {"k": legacy}
    assert mirror.apply_deltas((_delta("k", action, ("b", 1, 0)),), 1).applied == 1
    stamp = {"mirror_boot_id": "b", "mirror_epoch": 1, "mirror_version": 0}
    if action == "set":
        expected = {**stamp, "expires_at": 1000.0, "reason": "sliding_quarantine"}
        assert mirror.read_active(1) == {"k": expected}
        assert _json(path)["k"] == expected
    else:
        assert mirror.read_active(1) == {}
        assert _json(path) == {"_tombstones": {"k": stamp}}


def test_equal_versions_and_boot_conflict(tmp_path: Path) -> None:
    """Повторная установка запрещена; равное удаление разрешено; UUID не сортируется."""
    mirror = LockedCacheMirror(tmp_path / "quota.json")
    delta = _delta("k", "set", ("z", 2, 3))
    assert mirror.apply_deltas((delta,), 1).applied == 1
    assert mirror.apply_deltas((delta,), 1).rejected == 1
    assert not mirror.clear_key("k", ("a", 2, 999), 1)
    assert mirror.apply_deltas((_delta("k", "set", ("a", 2, 999)),), 1).rejected == 1
    assert mirror.clear_key("k", ("z", 2, 3), 1)
    assert mirror.apply_deltas((delta,), 1).rejected == 1


def test_capacity_does_not_evict_protection(tmp_path: Path) -> None:
    """Переполнение отменяет весь пакет и не вытесняет tombstone."""
    path = tmp_path / "quota.json"
    mirror = LockedCacheMirror(path, max_keys=1)
    assert mirror.clear_key("k", ("b", 1, 9), 1)
    before = path.read_bytes()
    with pytest.raises(CacheLockError):
        mirror.apply_deltas((_delta("k", "set", ("b", 1, 10)),
                             _delta("other", "set", ("b", 1, 1))), 1)
    assert path.read_bytes() == before
    assert mirror.apply_deltas((_delta("k", "set", ("b", 1, 8)),), 1).rejected == 1
    assert LockedCacheMirror(path, max_keys=2).clear_key("other", ("b", 1, 1), 1)


def test_missing_reserved_and_nonregular(tmp_path: Path) -> None:
    """Пустой кэш читается; метаданные и нерегулярные цели недопустимы."""
    mirror = LockedCacheMirror(tmp_path / "quota.json")
    assert mirror.read_active(1) == {}
    with pytest.raises(CacheLockError):
        mirror.clear_key("_tombstones", ("b", 1, 1), 1)
    mirror.cache_path.mkdir()
    with pytest.raises(CacheLockError):
        mirror.read_active(1)


def test_hardlinked_lock_refused(tmp_path: Path) -> None:
    """Жёсткая ссылка не позволяет запереть заменяемый inode самого JSON."""
    mirror = LockedCacheMirror(tmp_path / "quota.json")
    mirror.cache_path.write_text("{}")
    os.link(mirror.cache_path, mirror.lock_path)
    with pytest.raises(CacheLockError):
        mirror.apply_deltas((_delta("k", "set", ("b", 1, 1)),), 1)
    assert mirror.cache_path.read_text() == "{}"


def test_replace_failure_preserves_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой публикации сохраняет исходный файл и удаляет временный."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    mirror = LockedCacheMirror(cache_dir / "quota.json")
    assert mirror.clear_key("k", ("b", 1, 1), 1)
    before = mirror.cache_path.read_bytes()

    def fail_replace(source: object, destination: object) -> None:
        """Имитирует отказ файловой системы до атомарной замены."""
        raise OSError("Нет места")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(CacheLockError):
        mirror.apply_deltas((_delta("k", "set", ("b", 1, 2)),), 1)
    assert mirror.cache_path.read_bytes() == before
    assert set(cache_dir.iterdir()) == {mirror.cache_path, mirror.lock_path}
