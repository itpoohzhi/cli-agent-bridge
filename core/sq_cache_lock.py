"""Атомарное зеркало карантина с отдельным flock и долговечными поколениями."""

import json
import math
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import cast

from core.sq_cache_projection import CacheProjectionDelta
from core.sq_file_lock import file_lock, open_regular
from core.sq_mirror_fsm import (
    FENCE_KEY,
    OVERLAYS_KEY,
    RESERVED_KEYS,
    TOMBSTONES_KEY,
    CacheApplyResult as CacheApplyResult,
    CacheLockError as CacheLockError,
    MirrorSnapshot,
    Record as Record,
    Records as Records,
    Stamp as Stamp,
    active_records,
    apply_mirror_batch,
    generation_high_water_mark,
    is_owned_record as is_owned_record,
    record_expiry,
    record_stamp,
    stamp_record,
)
from core.sq_types import ConfigSnapshot

_THREAD_LOCK = RLock()


def _records(value: object, tombstones: bool | None = False) -> Records:
    """Validate entries, tombstones, or mixed stamped overlays."""
    if not isinstance(value, dict):
        raise CacheLockError("Ожидался JSON-объект")
    records = cast(Records, value)
    for key, record in records.items():
        if not isinstance(key, str) or not key.strip() or key in RESERVED_KEYS:
            raise CacheLockError("Некорректный ключ")
        if not isinstance(record, dict):
            raise CacheLockError("Некорректная запись")
        stamp = record_stamp(record)
        if stamp is None and tombstones is not False:
            raise CacheLockError("Tombstone без поколения")
        if stamp is not None and tombstones is True:
            records[key] = stamp_record(stamp)
        if tombstones is False or (tombstones is None and "expires_at" in record):
            _ = record_expiry(record)
            if not isinstance(record.get("reason"), str):
                raise CacheLockError("Некорректный reason")
    return records


def _fence_epoch(value: object) -> int:
    if isinstance(value, dict):
        epoch: object = value.get("epoch")
        if type(epoch) is int and epoch >= 0:
            return epoch
    raise CacheLockError("Некорректный _sq_fence")


def _decode_snapshot(raw: dict[str, object]) -> tuple[MirrorSnapshot, bool]:
    fence = _fence_epoch(raw.pop(FENCE_KEY)) if FENCE_KEY in raw else None
    overlays = _records(raw.pop(OVERLAYS_KEY, {}), tombstones=None)
    tombstones = _records(raw.pop(TOMBSTONES_KEY, {}), tombstones=True)
    owned: Records = {}
    unowned: Records = {}
    for key, record in _records(raw).items():
        (owned if is_owned_record(record) else unowned)[key] = record
    if owned.keys() & tombstones.keys():
        raise CacheLockError("Ключ одновременно активен и удалён")
    migrate_overlap = bool(unowned.keys() & tombstones.keys())
    for key, record in overlays.items():
        if key in owned or key in tombstones:
            raise CacheLockError("Некорректное перекрытие SQ")
        # A legacy writer can remove its quota before this mirror prunes it.
        migrate_overlap |= key not in unowned
        (owned if "expires_at" in record else tombstones)[key] = record
    return MirrorSnapshot(owned, unowned, tombstones, fence), migrate_overlap


def _encode_snapshot(snapshot: MirrorSnapshot) -> dict[str, object]:
    """Keep legacy quotas at their original keys and store SQ overlap separately."""
    data: dict[str, object] = dict(snapshot.unowned)
    tombstones: Records = {}
    overlays: Records = {}
    for key, record in snapshot.owned.items():
        (overlays if key in data else data)[key] = record
    for key, record in snapshot.tombstones.items():
        (overlays if key in snapshot.unowned else tombstones)[key] = record
    data[TOMBSTONES_KEY] = tombstones
    if overlays:
        data[OVERLAYS_KEY] = overlays
    if snapshot.fence_epoch is not None:
        data[FENCE_KEY] = {"epoch": snapshot.fence_epoch}
    return data


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Отклоняет неоднозначный JSON с повторяющимися ключами."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise CacheLockError("Повторяющийся JSON-ключ")
        result[key] = value
    return result


class LockedCacheMirror:
    """Persist SQ ownership and generation fences under a separate file lock."""

    def __init__(
        self,
        cache_path: str | Path,
        max_keys: int = ConfigSnapshot().max_pairs,
        *,
        file_lock_timeout_s: float = ConfigSnapshot().file_lock_timeout_s,
        file_lock_poll_s: float = ConfigSnapshot().file_lock_poll_s,
    ) -> None:
        """Задаёт путь и настраиваемый предел активных ключей вместе с tombstone."""
        if type(max_keys) is not int or max_keys < 1:
            raise ValueError("max_keys должен быть положительным целым")
        self._cache_path = Path(cache_path)
        self.lock_path = Path(f"{self._cache_path}.lock")
        self._thread_lock = _THREAD_LOCK
        self.max_keys = max_keys
        self.file_lock_timeout_s = file_lock_timeout_s
        self.file_lock_poll_s = file_lock_poll_s

    @property
    def cache_path(self) -> Path:
        """Return the explicitly bound cache location."""
        return self._cache_path

    @cache_path.setter
    def cache_path(self, path: str | Path) -> None:
        """Keep the lock beside the cache when the facade rebinds its location."""
        self._cache_path = Path(path)
        self.lock_path = Path(f"{self._cache_path}.lock")

    def _check_path(self, path: Path) -> None:
        """Отклоняет симлинки и любые существующие нерегулярные цели."""
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode):
            raise CacheLockError(f"Небезопасный файл: {path}")
        if path == self.cache_path and os.path.samestat(info, self.lock_path.stat()):
            raise CacheLockError("Кэш и блокировка должны иметь разные inode")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Держит отдельный inode блокировки на протяжении всей транзакции."""
        with self._thread_lock:
            try:
                with file_lock(
                    self.lock_path,
                    file_lock_timeout_s=self.file_lock_timeout_s,
                    file_lock_poll_s=self.file_lock_poll_s,
                ):
                    self._check_path(self.cache_path)
                    yield
            except (OSError, ValueError, OverflowError) as exc:
                raise CacheLockError(str(exc)) from exc

    def _read(self) -> tuple[MirrorSnapshot, bool]:
        """Читает без следования симлинкам; повреждение никогда не затирается."""
        try:
            fd = open_regular(self.cache_path, os.O_RDONLY)
        except FileNotFoundError:
            return MirrorSnapshot({}, {}, {}), False
        with os.fdopen(fd, "r") as stream:
            value: object = json.load(stream, object_pairs_hook=_pairs)
        if not isinstance(value, dict):
            raise CacheLockError("Корень кэша должен быть объектом")
        return _decode_snapshot(cast("dict[str, object]", value))

    def _write(self, snapshot: MirrorSnapshot) -> None:
        """Публикует полностью записанный файл 0600 атомарной заменой inode."""
        data = _encode_snapshot(snapshot)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.cache_path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)
                json.dump(data, stream, allow_nan=False, separators=(",", ":"))
                stream.flush()
            self._check_path(self.cache_path)
            self._check_path(self.lock_path)
            os.replace(temporary, self.cache_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def apply_deltas(
        self, deltas: tuple[CacheProjectionDelta, ...], now_s: float
    ) -> CacheApplyResult:
        """Атомарно читает, проверяет, сравнивает и публикует пакет изменений."""
        if not math.isfinite(now_s):
            raise ValueError("now_s должен быть конечным")
        with self._locked():
            snapshot, migrate_overlap = self._read()
            updated, result = apply_mirror_batch(snapshot, deltas, now_s, self.max_keys)
            legacy_cleanup = migrate_overlap or len(updated.unowned) != len(snapshot.unowned)
            if result.applied or result.pruned or (not deltas and legacy_cleanup):
                self._write(updated)
            return result

    def read_active(self, now_s: float) -> Records:
        """Возвращает только активные пользовательские записи под flock."""
        if not math.isfinite(now_s):
            raise ValueError("now_s должен быть конечным")
        with self._locked():
            snapshot, _ = self._read()
            return active_records(snapshot, now_s)

    def generation_high_water_mark(self) -> int:
        """Return the largest epoch from live records, tombstones and the fence."""
        with self._locked():
            snapshot, _ = self._read()
            return generation_high_water_mark(snapshot)

    def clear_key(self, cache_key: str, stamp: Stamp, now_s: float) -> bool:
        """Возвращает признак принятого удаления, включая создание tombstone."""
        delta = CacheProjectionDelta(cache_key, "clear", 0.0, *stamp)
        return self.apply_deltas((delta,), now_s).applied == 1
