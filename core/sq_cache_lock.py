"""Атомарное зеркало карантина с отдельным flock и долговечными поколениями."""

import json
import math
import os
import stat
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import cast

from core.sq_cache_projection import CacheProjectionDelta
from core.sq_file_lock import file_lock, open_regular
from core.sq_types import ConfigSnapshot


class CacheLockError(OSError):
    """Безопасный отказ при повреждении, переполнении или небезопасном пути."""


@dataclass(frozen=True, slots=True)
class CacheApplyResult:
    """Количество принятых, отклонённых и просроченных записей пакета."""

    applied: int
    rejected: int
    pruned: int


Record = dict[str, object]
Records = dict[str, Record]
Stamp = tuple[str, int, int]
_STAMP_FIELDS = ("mirror_boot_id", "mirror_epoch", "mirror_version")
_THREAD_LOCK = RLock()
_SQ_REASONS = ("sliding_quarantine", "quarantine_v2")


def _stamp(record: Mapping[str, object]) -> Stamp | None:
    """Проверяет полное поколение; старый формат без поколения допустим."""
    if "mirror_boot_id" not in record and "mirror_epoch" not in record:
        return None
    boot, epoch, version = (record.get(field) for field in _STAMP_FIELDS)
    if not isinstance(boot, str) or not boot.strip():
        raise CacheLockError("Некорректный mirror_boot_id")
    if type(epoch) is not int or type(version) is not int:
        raise CacheLockError("Некорректное поколение")
    if epoch < 0 or version < 0:
        raise CacheLockError("Отрицательное поколение")
    return boot, epoch, version


def _owned(record: Mapping[str, object]) -> bool:
    """Recognize SQ generations and the migrated legacy quarantine projection."""
    return _stamp(record) is not None or record.get("reason") in _SQ_REASONS


def is_owned_record(record: Mapping[str, object]) -> bool:
    """Expose the single SQ ownership predicate to runtime confirmation checks."""
    return _owned(record)


def _expiry(record: Record) -> float:
    """Проверяет конечное время истечения записи."""
    value = record.get("expires_at")
    if type(value) not in (int, float):
        raise CacheLockError("Некорректный expires_at")
    result = float(cast("int | float", value))
    if not math.isfinite(result) or result < 0:
        raise CacheLockError("Некорректный expires_at")
    return result


def _records(value: object, tombstones: bool = False) -> Records:
    """Проверяет структуру записей перед любым изменением файла."""
    if not isinstance(value, dict):
        raise CacheLockError("Ожидался JSON-объект")
    records = cast(Records, value)
    for key, record in records.items():
        if not isinstance(key, str) or not key.strip() or key == "_tombstones":
            raise CacheLockError("Некорректный ключ")
        if not isinstance(record, dict):
            raise CacheLockError("Некорректная запись")
        stamp = _stamp(record)
        if tombstones:
            if stamp is None:
                raise CacheLockError("Tombstone без поколения")
        else:
            _ = _expiry(record)
            if not isinstance(record.get("reason"), str):
                raise CacheLockError("Некорректный reason")
    return records


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Отклоняет неоднозначный JSON с повторяющимися ключами."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise CacheLockError("Повторяющийся JSON-ключ")
        result[key] = value
    return result


def _allowed(delta: CacheProjectionDelta, previous: Record | None) -> bool:
    """Сравнивает эпохи; разные загрузки одной эпохи несравнимы и отклоняются."""
    old = _stamp(previous) if previous is not None else None
    if old is None:
        return True
    if delta.epoch != old[1]:
        return delta.epoch > old[1]
    if delta.boot_id != old[0]:
        return False
    return delta.pair_version > old[2] or (
        delta.action == "clear" and delta.pair_version == old[2]
    )


class LockedCacheMirror:
    """Зеркало с ограниченным числом ключей без вытеснения защиты от воскресания.

    Эпоха монотонна между загрузками. Tombstone хранится бессрочно: TTL не
    гарантирует защиту от произвольно задержанного сообщения. При заполнении
    max_keys новая запись отклоняется целиком, существующие ключи обслуживаются.
    Каталог принадлежит вызывающему и не должен заменяться сторонними писателями.
    """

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

    def _read(self) -> tuple[Records, Records]:
        """Читает без следования симлинкам; повреждение никогда не затирается."""
        try:
            fd = open_regular(self.cache_path, os.O_RDONLY)
        except FileNotFoundError:
            return {}, {}
        with os.fdopen(fd, "r") as stream:
            value: object = json.load(stream, object_pairs_hook=_pairs)
        if not isinstance(value, dict):
            raise CacheLockError("Корень кэша должен быть объектом")
        raw = cast("dict[str, object]", value)
        tombstones = _records(raw.pop("_tombstones", {}), tombstones=True)
        entries = _records(raw)
        if any(_owned(entries[k]) for k in entries.keys() & tombstones.keys()):
            raise CacheLockError("Ключ одновременно активен и удалён")
        return entries, tombstones

    def _write(self, entries: Records, tombstones: Records) -> None:
        """Публикует полностью записанный файл 0600 атомарной заменой inode."""
        data: dict[str, object] = dict(entries)
        data["_tombstones"] = tombstones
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

    @staticmethod
    def _prune(entries: Records, tombstones: Records, now_s: float) -> int:
        """Удаляет просроченные значения, сохраняя известные поколения."""
        expired = [key for key, record in entries.items() if _owned(record) and _expiry(record) <= now_s]
        for key in expired:
            record = entries.pop(key)
            if _stamp(record) is not None:
                tombstones[key] = {field: record[field] for field in _STAMP_FIELDS}
        return len(expired)

    def _apply(
        self,
        delta: CacheProjectionDelta,
        state: tuple[Records, Records, set[str]],
        now_s: float,
    ) -> bool:
        """Применяет одно допущенное намерение в памяти под общей блокировкой."""
        entries, tombstones, owned_keys = state
        if delta.cache_key == "_tombstones":
            raise CacheLockError("Зарезервированный ключ")
        if not isinstance(delta.reason, str):
            raise CacheLockError("Некорректный reason")
        previous = entries.get(delta.cache_key, tombstones.get(delta.cache_key))
        if delta.cache_key in entries and not _owned(entries[delta.cache_key]):
            return False
        if not _allowed(delta, previous):
            return False
        if previous is None and len(owned_keys) >= self.max_keys:
            raise CacheLockError("Превышен max_keys; защита не вытесняется")
        record: Record = dict(zip(_STAMP_FIELDS, (delta.boot_id, delta.epoch, delta.pair_version)))
        owned_keys.add(delta.cache_key)
        entries.pop(delta.cache_key, None)
        tombstones.pop(delta.cache_key, None)
        if delta.action == "set" and delta.expires_at_s > now_s:
            record.update(expires_at=delta.expires_at_s, reason=delta.reason)
            entries[delta.cache_key] = record
        else:
            tombstones[delta.cache_key] = record
        return True

    def apply_deltas(
        self, deltas: tuple[CacheProjectionDelta, ...], now_s: float
    ) -> CacheApplyResult:
        """Атомарно читает, проверяет, сравнивает и публикует пакет изменений."""
        if not math.isfinite(now_s):
            raise ValueError("now_s должен быть конечным")
        with self._locked():
            entries, tombstones = self._read()
            pruned = self._prune(entries, tombstones, now_s)
            cleaned = [k for k in entries.keys() & tombstones.keys() if not _owned(entries[k])]
            for key in cleaned:
                (entries if _expiry(entries[key]) <= now_s else tombstones).pop(key, None)
            owned_keys = set(tombstones)
            owned_keys.update(key for key, record in entries.items() if _owned(record))
            state = (entries, tombstones, owned_keys)
            applied = sum(self._apply(delta, state, now_s) for delta in deltas)
            if applied or pruned or cleaned:
                self._write(entries, tombstones)
            return CacheApplyResult(applied, len(deltas) - applied, pruned)

    def read_active(self, now_s: float) -> dict[str, dict[str, object]]:
        """Возвращает только активные пользовательские записи под flock."""
        if not math.isfinite(now_s):
            raise ValueError("now_s должен быть конечным")
        with self._locked():
            entries, _ = self._read()
            return {k: v for k, v in entries.items() if _expiry(v) > now_s}

    def generation_high_water_mark(self) -> int:
        """Read the persisted epoch fence, including expired entries and tombstones."""
        with self._locked():
            entries, tombstones = self._read()
            stamps = (_stamp(record) for record in (*entries.values(), *tombstones.values()))
            return max((stamp[1] for stamp in stamps if stamp is not None), default=0)

    def clear_key(self, cache_key: str, stamp: Stamp, now_s: float) -> bool:
        """Возвращает признак принятого удаления, включая создание tombstone."""
        delta = CacheProjectionDelta(cache_key, "clear", 0.0, *stamp)
        return self.apply_deltas((delta,), now_s).applied == 1
