"""Атомарные версионированные снимки здоровья с закрытым отказом."""

import json
import math
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import cast

import fcntl

from core.sq_transition import PairHealthRecord
from core.sq_types import HealthState, PairKey


class CheckpointCorruptError(ValueError):
    """Снимок повреждён либо его путь небезопасен."""


@dataclass(frozen=True, slots=True)
class CheckpointEntry:
    """Долговечные поля здоровья одной пары."""

    pair: PairKey
    state: HealthState
    consecutive_failures: int
    quarantine_until_s: float
    last_probe_at_s: float
    epoch: int
    version: int


@dataclass(frozen=True, slots=True)
class CheckpointEnvelope:
    """Снимок одной загрузки; версия схемы задаётся именованным аргументом."""

    boot_id: str
    epoch: int
    saved_at_s: float
    records: tuple[CheckpointEntry, ...]
    schema_version: int = field(default=1, kw_only=True)


def records_to_entries(records: tuple[PairHealthRecord, ...]) -> tuple[CheckpointEntry, ...]:
    """Копирует только долговечные поля, исключая диагностические данные."""
    return tuple(CheckpointEntry(
        r.pair, r.state, r.consecutive_failures, r.quarantine_until_s,
        r.last_probe_at_s, r.epoch, r.version,
    ) for r in records)


def entries_to_records(entries: tuple[CheckpointEntry, ...]) -> tuple[PairHealthRecord, ...]:
    """Восстанавливает записи без прошлого исхода и диагностических деталей."""
    return tuple(PairHealthRecord(
        pair=e.pair, state=e.state, consecutive_failures=e.consecutive_failures,
        quarantine_until_s=e.quarantine_until_s, last_probe_at_s=e.last_probe_at_s,
        epoch=e.epoch, version=e.version,
    ) for e in entries)


def _mapping(value: object, fields: set[str]) -> dict[str, object]:
    """Принимает только объект с точным набором полей схемы."""
    if not isinstance(value, dict) or set(value) != fields:
        raise CheckpointCorruptError("Неверные поля снимка")
    return cast(dict[str, object], value)


def _integer(value: object) -> int:
    """Проверяет неотрицательное целое без преобразования булевых значений."""
    if type(value) is not int or value < 0:
        raise CheckpointCorruptError("Требуется неотрицательное целое")
    return value


def _number(value: object) -> float:
    """Проверяет конечное неотрицательное время."""
    if type(value) not in (int, float):
        raise CheckpointCorruptError("Требуется числовое время")
    result = float(cast(float, value))
    if not math.isfinite(result) or result < 0:
        raise CheckpointCorruptError("Недопустимое время")
    return result


def _string(value: object) -> str:
    """Проверяет непустой идентификатор."""
    if not isinstance(value, str) or not value.strip():
        raise CheckpointCorruptError("Требуется непустая строка")
    return value


def _entry(value: object) -> CheckpointEntry:
    """Проверяет и разбирает запись строгой схемы."""
    data = _mapping(value, set(CheckpointEntry.__dataclass_fields__))
    pair = _mapping(data["pair"], {"model_id", "transport_id"})
    return CheckpointEntry(
        pair=PairKey(_string(pair["model_id"]), _string(pair["transport_id"])),
        state=HealthState(_string(data["state"])),
        consecutive_failures=_integer(data["consecutive_failures"]),
        quarantine_until_s=_number(data["quarantine_until_s"]),
        last_probe_at_s=_number(data["last_probe_at_s"]),
        epoch=_integer(data["epoch"]), version=_integer(data["version"]),
    )


def _envelope(value: object) -> CheckpointEnvelope:
    """Отклоняет неизвестную схему, дубли пар и несогласованные эпохи."""
    data = _mapping(value, set(CheckpointEnvelope.__dataclass_fields__))
    if _integer(data["schema_version"]) != 1:
        raise CheckpointCorruptError("Неизвестная версия схемы")
    raw = data["records"]
    if not isinstance(raw, (list, tuple)) or len(raw) > 128:
        raise CheckpointCorruptError("Недопустимый список записей")
    records = tuple(_entry(item) for item in raw)
    epoch = _integer(data["epoch"])
    if len({r.pair for r in records}) != len(records):
        raise CheckpointCorruptError("Повтор пары")
    if any(r.epoch != epoch for r in records):
        raise CheckpointCorruptError("Несогласованные эпохи записей")
    return CheckpointEnvelope(
        boot_id=_string(data["boot_id"]), epoch=epoch,
        saved_at_s=_number(data["saved_at_s"]), records=records,
    )


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    """Отклоняет повторяющиеся ключи JSON вместо молчаливой подмены."""
    result = dict(items)
    if len(result) != len(items):
        raise CheckpointCorruptError("Повтор ключа JSON")
    return result


def _open_regular(path: Path, flags: int) -> int:
    """Открывает обычный файл без следования конечному симлинку."""
    descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise CheckpointCorruptError("Путь снимка не является обычным файлом")
    return descriptor


def _stale(candidate: CheckpointEnvelope, current: CheckpointEnvelope) -> bool:
    """Сравнивает эпохи, а внутри загрузки проверяет версии каждой общей пары."""
    if candidate.epoch != current.epoch:
        return candidate.epoch < current.epoch
    if candidate.boot_id != current.boot_id:
        return True
    versions = {r.pair: r.version for r in current.records}
    return any(r.version < versions.get(r.pair, -1) for r in candidate.records)


class HealthCheckpointStore:
    """Сериализует читателей и писателей; повреждённый файл не перезаписывается."""

    def __init__(
        self, path: str | Path, *, use_flock: bool = True, strict: bool = True,
    ) -> None:
        """Настраивает путь, межпроцессную блокировку и поведение чтения при ошибке."""
        self._path = Path(path)
        self._use_flock = use_flock
        self._strict = strict
        self._mutex = RLock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Держит локальную и необязательную межпроцессную блокировку."""
        with self._mutex:
            if not self._use_flock:
                yield
                return
            descriptor = _open_regular(Path(f"{self._path}.lock"), os.O_CREAT | os.O_RDWR)
            try:
                os.fchmod(descriptor, 0o600)
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                os.close(descriptor)

    def _read(self) -> CheckpointEnvelope | None:
        """Читает проверенный дескриптор; отсутствие отличается от повреждения."""
        try:
            descriptor = _open_regular(self._path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, encoding="utf-8") as source:
            return _envelope(json.load(source, object_pairs_hook=_unique_object))

    def load(self) -> CheckpointEnvelope | None:
        """Возвращает снимок; нестрогий режим скрывает ошибку как отсутствие."""
        try:
            with self._locked():
                return self._read()
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, OverflowError) as error:
            if self._strict:
                raise CheckpointCorruptError("Невозможно прочитать снимок") from error
            return None

    def save(self, envelope: CheckpointEnvelope) -> bool:
        """Атомарно сохраняет валидный снимок, отклоняя устаревшие поколения."""
        try:
            validated = _envelope(asdict(envelope))
            with self._locked():
                current = self._read()
                if current is not None and _stale(validated, current):
                    return False
                self._write(validated)
                return True
        except (OSError, ValueError, TypeError, OverflowError) as error:
            raise CheckpointCorruptError("Невозможно сохранить снимок") from error

    def _write(self, envelope: CheckpointEnvelope) -> None:
        """Синхронизирует временный файл и каталог после атомарной замены."""
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent,
                prefix=f".{self._path.name}.", delete=False,
            ) as target:
                temporary = Path(target.name)
                os.fchmod(target.fileno(), 0o600)
                json.dump(asdict(envelope), target, ensure_ascii=False, allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            if self._path.is_symlink():
                raise CheckpointCorruptError("Симлинк вместо снимка")
            os.replace(temporary, self._path)
            descriptor = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
