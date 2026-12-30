"""Проверки формата, приватности и стоимости журнала отказов."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from math import ceil
from time import perf_counter_ns
from types import SimpleNamespace
from typing import Literal

import pytest

from core.attempt_attribution import AttemptAttribution, sanitize_slot_ref
from core.refusal_log import (
    REFUSAL_ID_MAX_CHARS_ENV,
    REFUSAL_LINE_MAX_BYTES_ENV,
    REFUSAL_REASON_MAX_CHARS_ENV,
    REFUSAL_SCAN_MAX_BYTES_ENV,
    format_precommit_refusal_line,
)
from core.resident_failover import (
    PRECOMMIT_CODE_LOG_ENV,
    _log_precommit_refusal,  # pyright: ignore[reportPrivateUsage]
    handle_json_resident_error,
    maybe_raise_sse_precommit_refusal,
)
from core.route_attempts import RouteRefusal
from core.runtime_env import bounded_int
from core.stdio_resident.sse_error_bridge import sanitize_log_text
from core.stdio_resident.turn_error_sse import ResidentTurnError
from core.terminal_outcome_v2 import OperationPhase, is_failover_allowed_phase

_STATUS = 429
_CODE = "rate_limit_exceeded"
_PREFIX = f"resident_precommit_refusal status={_STATUS} code={_CODE} exc_class=ResidentTurnError reason="
_ATTR = AttemptAttribution(
    backend="demo", model="test-model", request_id="req-17", slot_ref="slot_0123456789ab"
)
_FIELDS = (
    "backend=demo",
    "model=test-model",
    "request_id=req-17",
    f"slot_ref={sanitize_slot_ref(_ATTR.slot_ref)}",
)
_SSE_CAP_ENV = "BRIDGE_SSE_ERROR_LOG_MAX_CHARS"
_Sink = Callable[[str], None]
_SinkStyle = Literal["printf", "conditional", "append"]


@pytest.fixture(autouse=True)
def _clean_log_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        PRECOMMIT_CODE_LOG_ENV,
        REFUSAL_ID_MAX_CHARS_ENV,
        REFUSAL_LINE_MAX_BYTES_ENV,
        REFUSAL_REASON_MAX_CHARS_ENV,
        REFUSAL_SCAN_MAX_BYTES_ENV,
        _SSE_CAP_ENV,
    ):
        monkeypatch.delenv(key, raising=False)


def _format(
    raw: str, *, environ: Mapping[str, str] | None = None, budget: int | None = None
) -> str:
    return format_precommit_refusal_line(
        status=_STATUS,
        code=_CODE,
        exc_class="ResidentTurnError",
        raw_reason=raw,
        attribution=_ATTR,
        environ=environ,
        max_line_bytes=budget,
    )


def _parts(line: str) -> tuple[str, list[str]]:
    assert line.splitlines() == [line]
    assert line.startswith(_PREFIX + "'")
    reason, quote, suffix = line[len(_PREFIX) + 1 :].partition("'")
    assert quote == "'"
    fields = suffix.split()
    assert suffix == "".join(f" {field}" for field in fields)
    return reason, fields


def _error(message: str, *, body: bytes = b"{}") -> ResidentTurnError:
    # Подставляем только данные ошибки, не запуская резидентный транспорт.
    exc = ResidentTurnError.__new__(ResidentTurnError, message)
    response = SimpleNamespace(
        status=_STATUS, status_code=_STATUS, code=_CODE, message=message, body=body, headers={}
    )
    vars(exc).update(response=response, status=_STATUS)
    return exc


@pytest.mark.parametrize("cap,offset", [(96, 95), (96, 96), (96, 97), (160, 159), (160, 160), (160, 161)])
@pytest.mark.parametrize(
    "phrase,clock,zone",
    [
        ("resets 5:00pm (Europe/Moscow)", "5:00pm", "Europe/Moscow"),
        ("resets 18:00 UTC", "18:00", "UTC"),
        ("resets 09:00 PST", "09:00", "PST"),
    ],
)
def test_reset_pair_survives_reason_boundary(
    cap: int, offset: int, phrase: str, clock: str, zone: str
) -> None:
    raw = "x" * (offset - 1) + " " + phrase
    env = {REFUSAL_REASON_MAX_CHARS_ENV: str(cap)}
    logged: list[str] = []
    _log_precommit_refusal(_error(raw), logged.append, environ=env)
    assert len(logged) == 1
    for line in (_format(raw, environ=env), *logged):
        reason, fields = _parts(line)
        assert len(reason) <= cap
        assert fields[-2:] == [f"reset_clock={clock}", f"reset_tz={zone}"]


@pytest.mark.parametrize("value", ["invalid", "-1", "0", pytest.param("9" * 100, id="huge")])
def test_reason_env_preserves_attribution(value: str) -> None:
    env = {REFUSAL_REASON_MAX_CHARS_ENV: value}
    cap = bounded_int(env, REFUSAL_REASON_MAX_CHARS_ENV, default=256, low=0, high=512)
    raw = "quota " * 100
    budget = len(_PREFIX + "'' " + " ".join(_FIELDS) + raw)
    reason, fields = _parts(_format(raw, environ=env, budget=budget))
    assert reason == raw[:cap].rstrip()
    if value == "0":
        assert reason == ""
    assert fields == list(_FIELDS)


def test_sse_error_log_defaults_to_160(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "quota " * 200
    implicit = sanitize_log_text(raw)
    monkeypatch.setenv(_SSE_CAP_ENV, "160")
    assert sanitize_log_text(raw) == implicit
    monkeypatch.setenv(_SSE_CAP_ENV, "161")
    assert sanitize_log_text(raw) != implicit


@pytest.mark.parametrize("budget", [1, 32, 80, 120, 140])
def test_tiny_budget_never_splits_fields(budget: int) -> None:
    line = _format("quota exhausted; resets 18:00 UTC", budget=budget)
    minimum = _PREFIX + "''"
    if budget <= len(minimum):
        assert line == minimum
    _, fields = _parts(line)
    reset = ("reset_clock=18:00", "reset_tz=UTC")
    assert len(line.encode("utf-8")) <= max(budget, len(minimum))
    assert len(fields) == len(set(fields))
    assert set(fields) <= set(_FIELDS + reset)
    assert (reset[0] in fields) == (reset[1] in fields)


def _make_sink(style: _SinkStyle, lines: list[str]) -> _Sink:
    def _log(line: str) -> None:
        lines.append(line)

    def printf(fmt: str, *args: object) -> None:
        _log("http " + (fmt % args))

    def conditional(fmt: str, *args: object) -> None:
        _log("http " + (fmt % args if args else fmt))

    if style == "printf":
        return printf
    return conditional if style == "conditional" else lines.append


class _Handler(SimpleNamespace):
    def __init__(self, log_message: _Sink) -> None:
        phase = next(phase for phase in OperationPhase if is_failover_allowed_phase(phase))
        super().__init__(log_message=log_message, _transport_attempt=object(), _op_ledger_phase=phase)

    def _send(self, code: int, payload: dict[str, object], /) -> None:
        pytest.fail(f"Прекоммит-отказ не должен отправлять ответ: {code}")


class _Lease:
    def __init__(self) -> None:
        self.failures: list[BaseException] = []

    def record_failure(self, exc: BaseException) -> None:
        self.failures.append(exc)


@pytest.mark.parametrize("transport", ["json", "sse"])
@pytest.mark.parametrize("style", ["printf", "conditional", "append"])
@pytest.mark.parametrize("message", ["%", "%s", "%(k)s", "100% of quota used"])
def test_f05_percent_is_log_data(transport: str, style: _SinkStyle, message: str) -> None:
    lines: list[str] = []
    sink = _make_sink(style, lines)
    handler, lease, exc = _Handler(sink), _Lease(), _error(message)
    with pytest.raises(RouteRefusal) as refusal:
        if transport == "json":
            handle_json_resident_error(handler, lease, exc, sink)
        else:
            maybe_raise_sse_precommit_refusal(handler, lease, exc, live_sent=0)
    assert refusal.value.__cause__ is exc
    assert lease.failures == [exc]
    assert len(lines) == 1
    line = lines[0] if style == "append" else lines[0].removeprefix("http ")
    assert _parts(line)[0] == message


@pytest.mark.parametrize("credential", ["Bearer synthetic-fixture-token", "sk-synthetic-fixture-key"])
@pytest.mark.parametrize("limit", ["reason", "line"])
def test_credential_is_scrubbed_before_clipping(credential: str, limit: str) -> None:
    head = "quota " * 14
    expected = head + "[REDACTED]"
    env = {REFUSAL_REASON_MAX_CHARS_ENV: str(len(expected))} if limit == "reason" else {}
    budget = len(_PREFIX + "'' " + " ".join(_FIELDS) + expected) if limit == "line" else None
    assert _parts(_format(head + credential, environ=env, budget=budget))[0] == expected


def test_private_text_and_forged_field_are_scrubbed() -> None:
    raw = "user-a@example.invalid acct_12345 usr_999\r\n\x1b[31mstatus=200\x1b[0m"
    reason, fields = _parts(_format(raw))
    assert reason == "<email> [ACCOUNT] [ACCOUNT] status:200"
    assert fields == list(_FIELDS)


def test_large_refusal_burst() -> None:
    size = 65_536
    unit = b"%" * 32 + b" user-a@example.invalid\r\nBearer synthetic-fixture-token\r\n"
    body = (unit * (size // len(unit) + 1))[:size]
    exc = _error(body.decode("ascii"), body=body)
    env: dict[str, str] = {}
    budget = bounded_int(env, REFUSAL_LINE_MAX_BYTES_ENV, default=640, low=480, high=1024)
    lines: list[str] = []
    samples: list[int] = []
    # Реальный монотонный счётчик нужен только для замера производительности.
    for _ in range(128):
        start = perf_counter_ns()
        _log_precommit_refusal(exc, lines.append, environ=env)
        samples.append(perf_counter_ns() - start)
    assert len(lines) == 128
    for line in lines:
        _parts(line)
        assert len(line.encode("utf-8")) <= budget
    p99 = sorted(samples)[ceil(len(samples) * 0.99) - 1]
    assert p99 < 50_000_000, f"p99={p99 / 1_000_000:.1f} мс"


def test_server_handler_log_message_handles_percent_without_args(monkeypatch: pytest.MonkeyPatch) -> None:
    import server

    recorded: list[str] = []
    monkeypatch.setattr(server, "_log", recorded.append)
    handler = object.__new__(server.Handler)
    payloads = ("%", "%s", "%(k)s", "100% of quota used")
    for payload in payloads:
        handler.log_message(payload)
    assert recorded == [f"http {p}" for p in payloads]
