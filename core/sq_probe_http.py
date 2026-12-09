"""Однократные HTTP-пробы с коротким таймаутом и изоляцией сессий."""

from collections.abc import Callable
from math import isfinite
from uuid import uuid4

from core.sq_probe_contract import ProbeBackendAdapter, ProbeTarget
from core.sq_types import Outcome, ProbeResult

ProbeSender = Callable[
    [ProbeTarget, dict[str, object], float], tuple[int, dict[str, str], str]
]


def build_passthrough_probe_request(target: ProbeTarget) -> dict[str, object]:
    """Строит минимальную пробу без инструментов с отдельной временной сессией."""
    return {
        "model": target.pair.model_id,
        "max_tokens": target.max_tokens,
        "messages": [{"role": "user", "content": "OK"}],
        "stream": False,
        "session_affinity": f"sq-probe-{uuid4().hex[:12]}",
    }


def unconfigured_probe_sender(
    target: ProbeTarget, payload: dict[str, object], timeout_s: float
) -> tuple[int, dict[str, str], str]:
    """Отказывает без сетевого вызова, пока отправитель маршрута не настроен."""
    raise OSError("probe_endpoint_not_configured")


def _retry_after_seconds(headers: dict[str, str]) -> float | None:
    """Извлекает конечную неотрицательную задержку независимо от регистра ключа."""
    for name, value in headers.items():
        if name.lower() != "retry-after":
            continue
        try:
            seconds = float(value)
        except ValueError:
            return None
        return seconds if isfinite(seconds) and seconds >= 0 else None
    return None


def _http_outcome(status_code: int) -> Outcome:
    """Классифицирует HTTP-статус без повторов и анализа тела ответа."""
    if 200 <= status_code < 300:
        return Outcome.SUCCESS
    if status_code == 429:
        return Outcome.FAIL_429
    if status_code == 503:
        return Outcome.FAIL_503
    return Outcome.FAIL_TRANSPORT


def execute_probe_request(
    target: ProbeTarget,
    now_s: float,
    payload: dict[str, object],
    sender: ProbeSender,
) -> ProbeResult:
    """Исполняет одну короткую пробу; исключения и тела не раскрывает в результате."""
    status_code: int | None = None
    retry_after_s: float | None = None
    detail = ""
    try:
        status_code, headers, _body = sender(
            target, payload, min(target.deadline_s, 5.0)
        )
        outcome = _http_outcome(status_code)
        if outcome == Outcome.FAIL_429:
            retry_after_s = _retry_after_seconds(headers)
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
        status_code=status_code,
        retry_after_s=retry_after_s,
        detail=detail,
    )


class PassthroughProbeAdapter(ProbeBackendAdapter):
    """Адаптер минимальной HTTP-пробы с явно подключаемым отправителем маршрута."""

    def __init__(self, sender: ProbeSender | None = None) -> None:
        """Сохраняет отправитель, исключая неявное использование рабочих сессий."""
        self._sender: ProbeSender = (
            unconfigured_probe_sender if sender is None else sender
        )

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Выполняет ровно одну попытку с таймаутом не более пяти секунд."""
        return execute_probe_request(
            target, now_s, build_passthrough_probe_request(target), self._sender
        )
