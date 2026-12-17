"""Единый потокобезопасный владелец эпох скользящего карантина без ввода-вывода."""

from dataclasses import dataclass
from threading import Lock
from uuid import uuid4

from core.sq_types import ProbeResult


@dataclass(frozen=True, slots=True)
class EpochStamp:
    """Неизменяемый согласованный снимок загрузки и эпохи."""

    boot_id: str
    epoch: int


def _validate_boot_id(value: object) -> str:
    """Проверяет непустой строковый идентификатор без преобразования."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("boot_id: требуется непустая строка")
    return value


class EpochOwner:
    """Единолично изменяет эпоху и идентификатор загрузки под общей блокировкой."""

    def __init__(self, boot_id: str | None = None, initial_epoch: int = 1) -> None:
        """Создаёт владельца с положительной целой эпохой и заданной либо новой загрузкой."""
        if type(initial_epoch) is not int or initial_epoch < 1:
            raise ValueError("initial_epoch: требуется целое число не меньше 1")
        self._boot_id: str = _validate_boot_id(str(uuid4()) if boot_id is None else boot_id)
        self._epoch: int = initial_epoch
        self._lock: Lock = Lock()

    def current(self) -> EpochStamp:
        """Возвращает согласованный снимок без изменения состояния."""
        with self._lock:
            return EpochStamp(self._boot_id, self._epoch)

    @property
    def epoch(self) -> int:
        """Возвращает текущую эпоху под блокировкой."""
        return self.current().epoch

    @property
    def boot_id(self) -> str:
        """Возвращает текущий идентификатор загрузки под блокировкой."""
        return self.current().boot_id

    def bump(self, reason: str = "") -> EpochStamp:
        """Атомарно увеличивает эпоху; причина не сохраняется и не журналируется."""
        with self._lock:
            self._epoch += 1
            return EpochStamp(self._boot_id, self._epoch)

    def restart(self, new_boot_id: str | None = None) -> EpochStamp:
        """Меняет загрузку и увеличивает эпоху; явное повторение загрузки недопустимо."""
        with self._lock:
            candidate = _validate_boot_id(
                str(uuid4()) if new_boot_id is None else new_boot_id
            )
            while new_boot_id is None and candidate == self._boot_id:
                candidate = str(uuid4())
            if candidate == self._boot_id:
                raise ValueError("new_boot_id: требуется другой идентификатор загрузки")
            self._boot_id = candidate
            self._epoch += 1
            return EpochStamp(self._boot_id, self._epoch)

    def sync_epoch(self, epoch: int) -> EpochStamp:
        """Adopt a reconciled epoch without changing boot_id; never decrements."""
        with self._lock:
            if type(epoch) is not int or epoch < self._epoch:
                raise ValueError("epoch: требуется целое число не меньше текущей эпохи")
            self._epoch = epoch
            return EpochStamp(self._boot_id, self._epoch)

    def is_current(self, epoch: int, boot_id: str | None = None) -> bool:
        """Сверяет эпоху и, если передана, загрузку в одной критической секции."""
        with self._lock:
            return epoch == self._epoch and (boot_id is None or boot_id == self._boot_id)

    def accept_probe_result(self, result: ProbeResult, boot_id: str | None = None) -> bool:
        """Допускает результат только для текущей эпохи и указанной загрузки."""
        return self.is_current(result.epoch, boot_id)
