"""Однократные HTTP-пробы с коротким таймаутом и изоляцией сессий."""

from __future__ import annotations

import json
from collections.abc import Callable
from math import isfinite
from uuid import uuid4

from core.sq_outcome_classify import classify_http_outcome, terminal_reason_tag
from core.sq_probe_contract import ProbeBackendAdapter, ProbeTarget, ProbeUnavailable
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

class _UnavailableSender:
    """The default sender has no credentials, endpoint, or physical attempt."""

    def ready(self, target: ProbeTarget) -> bool:
        return False

    def __call__(
        self, target: ProbeTarget, payload: dict[str, object], timeout_s: float
    ) -> tuple[int, dict[str, str], str]:
        raise ProbeUnavailable("probe_endpoint_not_configured")

unconfigured_probe_sender = _UnavailableSender()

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

def _http_outcome(status_code: int, body: str = "") -> Outcome:
    """Классифицирует HTTP-ответ пробы по статусу и телу без повторов."""
    return classify_http_outcome(status_code, body)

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
        target.check_cancelled()
        status_code, headers, body = sender(target, payload, target.deadline_s)
        outcome = _http_outcome(status_code, body)
        if outcome is Outcome.FAIL_TERMINAL:
            detail = terminal_reason_tag(status_code, body)
        elif outcome is Outcome.FAIL_429:
            retry_after_s = _retry_after_seconds(headers)
    except TimeoutError:
        outcome = Outcome.FAIL_TIMEOUT
        detail = "probe_timeout"
    except OSError:
        outcome = Outcome.FAIL_TRANSPORT
        detail = "probe_transport_error"
    target.check_cancelled()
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

    def ready(self, target: ProbeTarget) -> bool:
        """No endpoint means no lease or health observation."""
        return self._sender is not unconfigured_probe_sender and super().ready(target)

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Выполняет ровно одну попытку с таймаутом из настроек."""
        return execute_probe_request(
            target, now_s, build_passthrough_probe_request(target), self._sender
        )

def completed_probe_response(body: str) -> bool:
    """Accept only a completed model response with useful generated output."""
    try:
        frames = (
            [json.loads(body)]
            if not body.lstrip().startswith("data:")
            else [
                json.loads(line[5:].strip())
                for line in body.splitlines()
                if line.startswith("data:") and line[5:].strip() != "[DONE]"
            ]
        )
        text, finished = False, False
        for frame in frames:
            if not isinstance(frame, dict) or frame.get("error"):
                return False
            for choice in frame.get("choices", []):
                message = choice.get("message", choice.get("delta", {}))
                if message.get("tool_calls"):
                    return False
                text |= any(
                    isinstance(message.get(k), str) and bool(message[k].strip())
                    for k in ("content", "reasoning_content")
                )
                finished |= choice.get("finish_reason") in ("stop", "length")
        return text and finished
    except (ValueError, TypeError, AttributeError):
        return False
