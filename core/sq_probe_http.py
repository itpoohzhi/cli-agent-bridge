"""Однократные HTTP-пробы с коротким таймаутом и изоляцией сессий."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import replace
from math import isfinite
from typing import cast, override
from uuid import uuid4

from core.quota_classifier import QuotaRules, classify_429
from core.sq_outcome_classify import classify_http_outcome, terminal_reason_tag
from core.sq_probe_contract import ProbeBackendAdapter, ProbeTarget, ProbeUnavailable
from core.sq_types import Outcome, ProbeResult

ProbeSender = Callable[
    [ProbeTarget, dict[str, object], float], tuple[int, dict[str, str], str]
]


def build_probe_session_id() -> str:
    """Создаёт уникальный идентификатор временной сессии HTTP-пробы."""
    return f"sq-probe-{uuid4().hex[:12]}"


def build_passthrough_probe_request(target: ProbeTarget) -> dict[str, object]:
    """Строит минимальную пробу без инструментов с отдельной временной сессией."""
    return {
        "model": target.pair.model_id,
        "max_tokens": target.max_tokens,
        "messages": [{"role": "user", "content": "OK"}],
        "stream": False,
    }


class _UnavailableSender:
    """The default sender has no credentials, endpoint, or physical attempt."""

    def ready(self, target: ProbeTarget) -> bool:
        del target
        return False

    def __call__(
        self, target: ProbeTarget, payload: dict[str, object], timeout_s: float
    ) -> tuple[int, dict[str, str], str]:
        raise ProbeUnavailable("probe_endpoint_not_configured")


unconfigured_probe_sender = _UnavailableSender()


def _retry_after_seconds(
    headers: dict[str, str], body: str = "", now_s: float | None = None
) -> float | None:
    """Приоритизирует Retry-After (число/HTTP-date), иначе сброс квоты из тела."""
    rules = QuotaRules.from_config()
    for name, value in headers.items():
        if name.lower() != "retry-after":
            continue
        try:
            seconds = float(value)
            if isfinite(seconds) and seconds >= 0:
                return seconds
        except ValueError:
            parsed = classify_429({"retry-after": value}, b"", rules, now_s=now_s).retry_after_s
            if parsed is not None:
                return parsed
    fallback = {k: v for k, v in headers.items() if k.lower() != "retry-after"}
    raw = body.encode("utf-8", "replace")
    cls = classify_429(fallback, raw, rules, now_s=now_s)
    cap = min(rules.cooldown_max_s, rules.cooldown_default_s)
    if cls.is_quota or cls.reset_s != cap:
        return cls.reset_s
    alt = 0.0 if cap != 0.0 else 1.0
    if alt > rules.cooldown_max_s:
        return None
    alt_cls = classify_429(fallback, raw, replace(rules, cooldown_default_s=alt), now_s=now_s)
    return cls.reset_s if alt_cls.reset_s != alt else None


def _http_outcome(status_code: int, body: str = "") -> Outcome:
    """Классифицирует HTTP-ответ пробы по статусу и телу без повторов."""
    return classify_http_outcome(status_code, body)


def execute_probe_request(
    target: ProbeTarget, now_s: float, payload: dict[str, object], sender: ProbeSender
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
            retry_after_s = _retry_after_seconds(headers, body, now_s)
    except TimeoutError:
        outcome, detail = Outcome.FAIL_TIMEOUT, "probe_timeout"
    except OSError:
        outcome, detail = Outcome.FAIL_TRANSPORT, "probe_transport_error"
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

    @override
    def ready(self, target: ProbeTarget) -> bool:
        """No endpoint means no lease or health observation."""
        return self._sender is not unconfigured_probe_sender and super().ready(target)

    @override
    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Выполняет ровно одну попытку с таймаутом из настроек."""
        return execute_probe_request(
            target, now_s, build_passthrough_probe_request(target), self._sender
        )


def _probe_frames(body: str) -> list[object]:
    if not body.lstrip().startswith("data:"):
        decoded: object = cast(object, json.loads(body))
        return [decoded]
    frames: list[object] = []
    for line in body.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            continue
        decoded = cast(object, json.loads(data))
        frames.append(decoded)
    return frames


def _inspect_probe_choice(raw_choice: object) -> tuple[bool, bool] | None:
    """Проверяет choice и возвращает наличие текста и признак завершения."""
    if not isinstance(raw_choice, dict):
        return None
    choice = cast(dict[str, object], raw_choice)
    message_value: object
    if "message" in choice:
        message_value = choice["message"]
    elif "delta" in choice:
        message_value = choice["delta"]
    else:
        message_value = {}
    if not isinstance(message_value, dict):
        return None
    message = cast(dict[str, object], message_value)
    if message.get("tool_calls"):
        return None
    has_text = any(
        isinstance(value, str) and bool(value.strip())
        for value in (message.get("content"), message.get("reasoning_content"))
    )
    is_finished = choice.get("finish_reason") in ("stop", "length")
    return has_text, is_finished


def _inspect_probe_frame(frame: object) -> tuple[bool, bool] | None:
    """Проверяет кадр и агрегирует признаки его choices."""
    if not isinstance(frame, dict):
        return None
    frame_obj = cast(dict[str, object], frame)
    if frame_obj.get("error"):
        return None
    choices = cast(Iterable[object], frame_obj.get("choices", ()))
    text = False
    finished = False
    for raw_choice in choices:
        inspected = _inspect_probe_choice(raw_choice)
        if inspected is None:
            return None
        has_text, is_finished = inspected
        text |= has_text
        finished |= is_finished
    return text, finished


def completed_probe_response(body: str) -> bool:
    """Accept only a completed model response with useful generated output."""
    try:
        text = False
        finished = False
        for frame in _probe_frames(body):
            inspected = _inspect_probe_frame(frame)
            if inspected is None:
                return False
            frame_text, frame_finished = inspected
            text |= frame_text
            finished |= frame_finished
        return text and finished
    except (ValueError, TypeError, AttributeError):
        return False
