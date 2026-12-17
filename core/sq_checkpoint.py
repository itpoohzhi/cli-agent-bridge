"""Secure atomic SQ checkpoint storage; schema handling lives in the codec."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

from core.sq_checkpoint_codec import (
    CheckpointCorruptError as CheckpointCorruptError,
    CheckpointEntry as CheckpointEntry,
    CheckpointEnvelope as CheckpointEnvelope,
    decode_checkpoint,
    encode_checkpoint,
)
from core.sq_file_lock import file_lock, open_regular
from core.sq_policy import validate_policy_config
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot

def records_to_entries(
    records: tuple[PairHealthRecord, ...],
) -> tuple[CheckpointEntry, ...]:
    """Копирует только долговечные поля, исключая диагностические данные."""
    return tuple(
        CheckpointEntry(
            r.pair,
            r.state,
            r.consecutive_failures,
            r.quarantine_until_s,
            r.last_probe_at_s,
            r.epoch,
            r.version,
            r.samples,
            r.window_incomplete_until_s,
            r.recovery_generation,
            quarantine_started_at_s=r.quarantine_started_at_s,
        )
        for r in records
    )

def entries_to_records(
    entries: tuple[CheckpointEntry, ...],
) -> tuple[PairHealthRecord, ...]:
    """Восстанавливает записи без прошлого исхода и диагностических деталей."""
    return tuple(
        PairHealthRecord(
            pair=e.pair,
            state=e.state,
            consecutive_failures=e.consecutive_failures,
            quarantine_until_s=e.quarantine_until_s,
            last_probe_at_s=e.last_probe_at_s,
            epoch=e.epoch,
            version=e.version,
            samples=e.samples,
            window_incomplete_until_s=e.window_incomplete_until_s,
            recovery_generation=e.recovery_generation,
            quarantine_started_at_s=e.quarantine_started_at_s,
        )
        for e in entries
    )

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
        self,
        path: str | Path,
        *,
        use_flock: bool = True,
        strict: bool = True,
        config: ConfigSnapshot | None = None,
    ) -> None:
        """Настраивает путь, межпроцессную блокировку и поведение чтения при ошибке."""
        self._path = Path(path)
        self._use_flock = use_flock
        self._strict = strict
        self._mutex = RLock()
        self._config = validate_policy_config(
            asdict(config) if config is not None else None
        )

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Держит локальную и необязательную межпроцессную блокировку."""
        with self._mutex:
            if not self._use_flock:
                yield
                return
            with file_lock(
                Path(f"{self._path}.lock"),
                file_lock_timeout_s=self._config.file_lock_timeout_s,
                file_lock_poll_s=self._config.file_lock_poll_s,
            ):
                yield

    def _read(self, now_s: float | None = None) -> CheckpointEnvelope | None:
        """Читает проверенный дескриптор; отсутствие отличается от повреждения."""
        try:
            descriptor = open_regular(self._path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as source:
            if os.fstat(source.fileno()).st_size > self._config.checkpoint_max_bytes:
                raise CheckpointCorruptError("Checkpoint byte capacity exceeded")
            payload = source.read(self._config.checkpoint_max_bytes + 1)
        return decode_checkpoint(
            payload,
            self._config,
            time.time() if now_s is None else now_s,
        )

    def load(self, now_s: float | None = None) -> CheckpointEnvelope | None:
        """Возвращает снимок; нестрогий режим скрывает ошибку как отсутствие."""
        try:
            with self._locked():
                return self._read(now_s)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as error:
            if self._strict:
                raise CheckpointCorruptError("Невозможно прочитать снимок") from error
            return None

    def save(self, envelope: CheckpointEnvelope) -> bool:
        """Атомарно сохраняет валидный снимок, отклоняя устаревшие поколения."""
        try:
            payload = encode_checkpoint(envelope, self._config)
            with self._locked():
                current = self._read()
                if current is not None and _stale(envelope, current):
                    return False
                self._write(payload)
                return True
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as error:
            raise CheckpointCorruptError("Невозможно сохранить снимок") from error

    def save_if_owner(
        self, envelope: CheckpointEnvelope, *, expected_boot_id: str, min_foreign_epoch: int,
    ) -> bool:
        """Check the pre-fence owner and save under the same interprocess lock."""
        try:
            payload = encode_checkpoint(envelope, self._config)
            with self._locked():
                current = self._read()
                if envelope.boot_id != expected_boot_id:
                    return False
                if current is not None and (
                    (current.boot_id != expected_boot_id and current.epoch >= min_foreign_epoch)
                    or _stale(envelope, current)
                ):
                    return False
                self._write(payload)
                return True
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as error:
            raise CheckpointCorruptError("Невозможно сохранить снимок") from error

    def _write(self, payload: bytes) -> None:
        """Синхронизирует временный файл и каталог после атомарной замены."""
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="wb",
                dir=self._path.parent,
                prefix=f".{self._path.name}.",
                delete=False,
            ) as target:
                temporary = Path(target.name)
                os.fchmod(target.fileno(), 0o600)
                target.write(payload)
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
