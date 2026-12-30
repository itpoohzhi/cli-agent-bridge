"""Однократные HTTP-пробы с коротким таймаутом и изоляцией сессий."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from http.client import HTTPException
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
MAX_PROBE_BODY_BYTES = 65536
_MAX_REASONING_NODES = 32


class ProbeResponseError(OSError):
    """Отказ разбора ответа пробы с безопасным кодом причины."""

    def __init__(self, message: str, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code: str = reason_code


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
    except ProbeResponseError as exc:
        outcome, detail = Outcome.FAIL_TRANSPORT, exc.reason_code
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


def probe_failure_reason(exc: Exception) -> str:
    """Отображает исключение пробы в безопасный код без текста ошибки."""
    if isinstance(exc, ProbeResponseError):
        return exc.reason_code
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ProbeUnavailable):
        return "unavailable"
    is_wire_error = isinstance(exc, OSError | HTTPException)
    return "transport_error" if is_wire_error else "probe_error"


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


@dataclass
class _ProbeEvidence:
    """Признаки генерации, накопленные по кадрам ответа."""

    has_choice: bool = False
    finished: bool = False
    has_text: bool = False
    usage: object = None


def _has_text(value: object) -> bool:
    """Проверяет наличие непробельного текста."""
    return isinstance(value, str) and bool(value.strip())


def _has_reasoning_details(value: object) -> bool:
    """Ищет текст не более чем в 32 узлах без обхода вложенности."""
    if not isinstance(value, list):
        return False
    for node in cast(list[object], value)[:_MAX_REASONING_NODES]:
        fields = cast(dict[str, object], node) if isinstance(node, dict) else {}
        if any(_has_text(fields.get(key)) for key in ("text", "summary", "content")):
            return True
    return False


def _provider_refused(base_resp: object) -> bool:
    """Требует строгий int 0, если провайдер передал status_code."""
    if not isinstance(base_resp, dict):
        return False
    resp = cast(dict[str, object], base_resp)
    if "status_code" not in resp:
        return False
    code = resp["status_code"]
    return isinstance(code, bool) or not isinstance(code, int) or code != 0


def _collect_choice(raw_choice: object, evidence: _ProbeEvidence) -> str | None:
    """Дополняет признаки по choice или возвращает код отказа."""
    if not isinstance(raw_choice, dict):
        return "malformed"
    choice = cast(dict[str, object], raw_choice)
    message_value = choice.get("message", choice.get("delta", {}))
    if not isinstance(message_value, dict):
        return "malformed"
    message = cast(dict[str, object], message_value)
    if message.get("tool_calls"):
        return "tool_calls"
    finish_reason = choice.get("finish_reason")
    if finish_reason in ("stop", "length"):
        evidence.finished = True
    elif finish_reason:
        return "bad_finish"
    evidence.has_text |= any(
        _has_text(message.get(key))
        for key in ("content", "reasoning", "reasoning_content")
    ) or _has_reasoning_details(message.get("reasoning_details"))
    return None


def _collect_frame(frame: object, evidence: _ProbeEvidence) -> str | None:
    """Проверяет конверт кадра и дополняет признаки по его choices."""
    if not isinstance(frame, dict):
        return "malformed"
    payload = cast(dict[str, object], frame)
    if payload.get("error") or _provider_refused(payload.get("base_resp")):
        return "provider_error"
    if payload.get("usage") is not None:
        evidence.usage = payload["usage"]
    raw_choices = payload.get("choices")
    if not raw_choices:
        return None
    choices = cast(list[object], raw_choices) if isinstance(raw_choices, list) else []
    if not choices or not isinstance(choices[0], dict):
        return "empty_choices"
    evidence.has_choice = True
    for raw_choice in choices:
        reason = _collect_choice(raw_choice, evidence)
        if reason is not None:
            return reason
    return None


def _generation_reason(evidence: _ProbeEvidence) -> str | None:
    """Подтверждает генерацию счётчиком токенов или видимым текстом."""
    usage = evidence.usage
    fields = cast(dict[str, object], usage) if isinstance(usage, dict) else {}
    if "completion_tokens" not in fields:
        return None if evidence.has_text else "no_generation"
    tokens = fields["completion_tokens"]
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 1:
        return "zero_or_invalid_tokens"
    return None


def probe_completion_reason(body: str) -> str | None:
    """Возвращает безопасный код отказа или None для завершённой генерации."""
    evidence = _ProbeEvidence()
    try:
        if len(body.encode("utf-8", "replace")) > MAX_PROBE_BODY_BYTES:
            return "oversize"
        for frame in _probe_frames(body):
            reason = _collect_frame(frame, evidence)
            if reason is not None:
                return reason
    except (ValueError, TypeError, AttributeError, RecursionError):
        return "malformed"
    if not evidence.has_choice:
        return "empty_choices"
    if not evidence.finished:
        return "bad_finish"
    return _generation_reason(evidence)


def completed_probe_response(body: str) -> bool:
    """Принимает только завершённый ответ модели с подтверждённой генерацией."""
    return probe_completion_reason(body) is None
