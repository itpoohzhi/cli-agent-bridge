"""Изолированные однократные stdio-пробы без неявного запуска процессов."""

from collections.abc import Callable
from uuid import uuid4

from core.sq_probe_contract import ProbeBackendAdapter, ProbeTarget
from core.sq_types import Outcome, ProbeResult

ProbeRunner = Callable[[ProbeTarget, dict[str, object], float], tuple[int, str]]


def build_stdio_probe_request(target: ProbeTarget) -> dict[str, object]:
    """Строит временный ход без инструментов с явным коротким таймаутом."""
    return {
        "prompt": "Reply OK",
        "effort": "off",
        "emulate_tools": False,
        "tools": None,
        "ephemeral": True,
        "chat_key": f"sq-probe-{uuid4().hex[:12]}",
        "trusted_owner_hash": "internal-quarantine-probe",
        "timeout_s": min(target.deadline_s, 5.0),
    }


def _unconfigured_runner(
    target: ProbeTarget, options: dict[str, object], timeout_s: float
) -> tuple[int, str]:
    """Отказывает без запуска процесса, пока исполнитель явно не подключён."""
    raise OSError("probe_runner_not_configured")


def _stdio_outcome(code: int) -> Outcome:
    """Различает успешный выход, HTTP-статусы и ошибки транспорта."""
    if code in (0, 200):
        return Outcome.SUCCESS
    if code == 429:
        return Outcome.FAIL_429
    if code == 503:
        return Outcome.FAIL_503
    return Outcome.FAIL_TRANSPORT


class StdioProbeAdapter(ProbeBackendAdapter):
    """Передаёт одну изолированную пробу явно подключённому исполнителю."""

    def __init__(self, runner: ProbeRunner | None = None) -> None:
        """Использует безопасный отказ при отсутствии исполнителя."""
        self._runner: ProbeRunner = (
            _unconfigured_runner if runner is None else runner
        )

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Выполняет одну попытку, не раскрывая вывод процесса и тексты ошибок."""
        code: int | None = None
        detail = ""
        try:
            code, _output = self._runner(
                target, build_stdio_probe_request(target), min(target.deadline_s, 5.0)
            )
            outcome = _stdio_outcome(code)
        except TimeoutError:
            outcome = Outcome.FAIL_TIMEOUT
            detail = "probe_timeout"
        except OSError:
            outcome = Outcome.FAIL_TRANSPORT
            detail = "probe_transport_error"
        return ProbeResult(
            pair=target.pair,
            epoch=target.epoch,
            outcome=outcome,
            at_s=now_s,
            status_code=code,
            detail=detail,
        )
