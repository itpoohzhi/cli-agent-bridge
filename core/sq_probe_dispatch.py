"""Маршрутизация проб без повторов с изоляцией ошибок транспорта."""

from core.sq_probe_contract import (
    ProbeBackendAdapter,
    ProbeTarget,
    is_probe_eligible,
)
from core.sq_types import Outcome, ProbeResult


class ProbeDispatcher:
    """Хранит закрытый реестр адаптеров, подключаемых по виду бэкенда."""

    def __init__(self) -> None:
        """Создаёт собственный реестр для последующей регистрации адаптеров."""
        self._adapters: dict[str, ProbeBackendAdapter] = {}

    def register(self, kind: str, adapter: ProbeBackendAdapter) -> None:
        """Регистрирует или заменяет адаптер указанного вида транспорта."""
        self._adapters[kind] = adapter

    def dispatch(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Вызывает адаптер один раз, преобразуя исключения в результат пробы."""
        if not is_probe_eligible(target):
            return ProbeResult(
                pair=target.pair,
                epoch=target.epoch,
                outcome=Outcome.FAIL_OTHER,
                at_s=now_s,
                detail="probe_skipped_disabled",
            )
        adapter = self._adapters.get(target.backend_kind)
        if adapter is None:
            return ProbeResult(
                pair=target.pair,
                epoch=target.epoch,
                outcome=Outcome.FAIL_OTHER,
                at_s=now_s,
                detail=f"unsupported_backend:{target.backend_kind}",
            )
        try:
            return adapter.probe(target, now_s)
        except Exception as exc:
            return ProbeResult(
                pair=target.pair,
                epoch=target.epoch,
                outcome=Outcome.FAIL_TRANSPORT,
                at_s=now_s,
                detail=f"probe_exception:{type(exc).__name__}",
            )
