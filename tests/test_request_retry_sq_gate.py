"""L1: SQ-gate отказы нейтральны в dispatch, а upstream-отказы доходят до клиента с effective-заголовками."""
from __future__ import annotations

import importlib
import json
import re
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from core import request_retry_dispatch as dispatch
from core import sq_route_gate
from core.request_retry_orchestrator import RequestRetryOrchestrator
from core.route_attempts import RouteRefusal
from core.routing_contract import RouteSpec

_ROOT = Path(__file__).resolve().parents[1]
_Call = tuple[str, tuple[Any, ...], dict[str, Any]]

# Все способы, которыми ответ может уйти клиенту.
_CLIENT_METHODS = frozenset(
    (
        "start",
        "send_response",
        "send_response_only",
        "send_header",
        "end_headers",
        "flush_headers",
        "_send",
        "_send_json",
        "_reject",
        "_emit",
    )
)
_RATE_LIMIT_BODY = b'{"error":{"code":"rate_limit_exceeded"}}'


def _symbol(name: str) -> Any:
    """Берёт символ из sq_route_gate либо из модуля core, где он определён."""
    if hasattr(sq_route_gate, name):
        return getattr(sq_route_gate, name)
    pattern = re.compile(rf"^(?:class|def)\s+{name}\b|^{name}\s*[:=]", re.MULTILINE)
    for path in sorted((_ROOT / "core").rglob("*.py")):
        if pattern.search(path.read_text(encoding="utf-8")):
            module_name = ".".join(path.relative_to(_ROOT).with_suffix("").parts)
            return getattr(importlib.import_module(module_name), name)
    raise LookupError(name)


SQGateRefusal: Any = _symbol("SQGateRefusal")
build_sq_gate_refusal: Any = _symbol("build_sq_gate_refusal")
encode_sq_gate_refusal_wire: Any = _symbol("encode_sq_gate_refusal_wire")
extract_safe_refusal_code: Any = _symbol("extract_safe_refusal_code")


class _LocalRefusal(RouteRefusal):
    sq_outcome_eligible = False


class _Handler:
    """Пишет клиентские вызовы; неизвестное состояние даёт AttributeError, чтобы работали getattr-умолчания."""

    def __init__(self) -> None:
        self.calls: list[_Call] = []
        self.path = "/v1/chat/completions"
        self.command = "POST"
        self.headers: dict[str, str] = {}
        self.connection: Any = MagicMock()
        self.wfile: Any = MagicMock()
        self.close_connection = False
        self._trace: Any = MagicMock()
        self._exec_plan: Any = None
        self._exec_lease: Any = None
        self._exec_request: Any = None
        self._terminal_pending: Any = None
        self._transport_attempt: Any = None

    def __getattr__(self, name: str) -> Any:
        if name not in _CLIENT_METHODS:
            raise AttributeError(name)

        def record(*args: Any, **kwargs: Any) -> None:
            self.calls.append((name, args, kwargs))

        return record


def _make_route() -> Any:
    route: Any = MagicMock()
    route.model_id = "m"
    route.model = {"backend": "alpha", "params": {}, "routing": {}}
    route.request = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    route.handler = _Handler()
    route.host._client_gone.return_value = False
    for flag in ("started", "headers_sent", "headers_committed", "committed", "closed"):
        setattr(route.sink, flag, False)
    return route


def _client_calls(route: Any) -> list[_Call]:
    mocked = [(str(call[0]), tuple(call[1]), dict(call[2])) for call in route.mock_calls]
    recorded: list[_Call] = [*route.handler.calls, *mocked]
    return [call for call in recorded if call[0].rsplit(".", 1)[-1] in _CLIENT_METHODS]


def _statuses(route: Any) -> list[int]:
    return [
        int(value)
        for _name, args, kwargs in _client_calls(route)
        for value in (*args, *kwargs.values())
        if isinstance(value, int) and 400 <= value < 600
    ]


def _pairs(value: Any) -> Iterator[tuple[str, str]]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key).lower(), str(item)
            yield from _pairs(item)
    elif isinstance(value, (tuple, list)):
        if len(value) == 2 and all(isinstance(item, str) for item in value):
            yield str(value[0]).lower(), str(value[1])
        for item in value:
            yield from _pairs(item)


def _headers(route: Any, *names: str) -> list[tuple[str, str]]:
    return [
        pair
        for _name, args, kwargs in _client_calls(route)
        for pair in (*_pairs(args), *_pairs(kwargs))
        if pair[0] in names
    ]


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, bytes):
        try:
            value = json.loads(value)
        except ValueError:
            value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _texts(item)


def _assert_clean_gate_503(route: Any, retry_after: str) -> None:
    assert _statuses(route) == [503]
    assert _headers(route, "retry-after", "content-type") == [("retry-after", retry_after)]
    texts = [
        text
        for _name, args, kwargs in _client_calls(route)
        for text in (*_texts(args), *_texts(kwargs))
    ]
    assert any("quarantined" in text for text in texts)
    assert not any(text.lstrip().startswith("{") for text in texts)


@dataclass(frozen=True)
class _Harness:
    route: Any
    ports: Any
    guard: Any
    record_final: Any

    def run(self, *backends: str) -> None:
        specs = tuple(RouteSpec(name, name, 100, 0, params={}) for name in backends or ("alpha",))
        dispatch.run_request(self.route, specs, ports=self.ports)

    def assert_neutral(self) -> None:
        self.guard.record_error.assert_not_called()
        self.guard.record_exception.assert_not_called()
        self.ports.note_attempt_error.assert_not_called()
        self.record_final.assert_not_called()


def _make_harness(monkeypatch: pytest.MonkeyPatch, *errors: BaseException, defer: bool = False) -> _Harness:
    guard: Any = MagicMock()
    guard.blocked = False
    guard.record_error.return_value = None
    ports: Any = MagicMock()
    ports._pin_effort.side_effect = lambda route: route
    ports._effort.return_value = "medium"
    ports._credential_scope.return_value = "scope"
    ports.prepare_post_body.return_value = {}
    ports._attempt.side_effect = list(errors)
    record_final: Any = MagicMock(return_value=None)

    # Одна попытка: повторов нет, значит нет и ожидания между ними.
    monkeypatch.setenv("BRIDGE_TRANSPORT_MAX_ATTEMPTS", "1")
    monkeypatch.setattr(dispatch, "get_route_cb", lambda *_a: None)
    monkeypatch.setattr(dispatch, "resolve_provider", lambda *_a: "provider")
    monkeypatch.setattr(dispatch, "acquire_cb_guard", lambda *_a: guard)
    monkeypatch.setattr(dispatch, "make_record_final_failure", lambda *_a: record_final)
    monkeypatch.setattr(dispatch, "finalize_routes_exit", lambda *_a: None)
    monkeypatch.setattr(RequestRetryOrchestrator, "should_defer_failure", lambda *_a, **_k: defer)
    return _Harness(_make_route(), ports, guard, record_final)


def _gate_refusal() -> Any:
    wire = encode_sq_gate_refusal_wire("Model m quarantined")
    return SQGateRefusal(503, {"Retry-After": "45"}, wire, "model_penalized")


def _rate_limit(retry_after: str, body: bytes = _RATE_LIMIT_BODY) -> RouteRefusal:
    return RouteRefusal(429, (("Retry-After", retry_after),), body)


def test_sq_gate_refusal_is_neutral_on_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _make_harness(monkeypatch, _gate_refusal())
    harness.route.handler._terminal_pending = "SENTINEL"
    harness.run()
    harness.assert_neutral()
    assert harness.route.handler._terminal_pending == "SENTINEL"
    _assert_clean_gate_503(harness.route, "45")


def test_custom_non_eligible_route_refusal_is_neutral(monkeypatch: pytest.MonkeyPatch) -> None:
    body = b'{"error":{"code":"local_gate","message":"local gate"}}'
    harness = _make_harness(monkeypatch, _LocalRefusal(503, (), body))
    harness.run()
    harness.assert_neutral()


def test_deferred_upstream_503_preserved_across_neutral_sq_gate_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = RouteRefusal(503, (), b'{"error":{"code":"upstream_unavailable"}}')
    gate = _gate_refusal()
    harness = _make_harness(monkeypatch, upstream, gate, defer=True)
    seen: list[tuple[BaseException, BaseException | None]] = []

    # Сценарный обход двух маршрутов: финал пишется только при identity с deferred_error.
    def scripted_run(self: Any, order: Any, execute: Any) -> None:
        for index, backend in enumerate(order):
            try:
                execute(backend)
            except RouteRefusal as error:
                seen.append((error, self.deferred_error))
                if index == len(order) - 1:
                    if self.deferred_error is error:
                        self.record_final_failure(backend, error)
                    raise

    monkeypatch.setattr(RequestRetryOrchestrator, "run", scripted_run)
    harness.run("alpha", "beta")

    assert [error for error, _deferred in seen] == [upstream, gate]
    assert all(deferred is upstream for _error, deferred in seen)
    harness.record_final.assert_not_called()
    harness.guard.record_error.assert_not_called()
    harness.guard.record_exception.assert_not_called()
    harness.ports.note_attempt_error.assert_called_once()
    assert harness.ports.note_attempt_error.call_args.args[-1] is upstream


def test_immediate_upstream_429_preserves_raised_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _rate_limit("2")
    harness = _make_harness(monkeypatch, raw)
    harness.guard.record_error.return_value = _rate_limit("120", raw.response_body)
    harness.run()
    harness.guard.record_error.assert_called_once()
    harness.record_final.assert_not_called()
    assert _statuses(harness.route) == [429]
    assert _headers(harness.route, "retry-after") == [("retry-after", "120")]
    assert dict(raw.response_headers)["Retry-After"] == "2"


def test_deferred_upstream_429_preserves_raised_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _rate_limit("2")
    harness = _make_harness(monkeypatch, raw, defer=True)
    harness.record_final.return_value = _rate_limit("120", raw.response_body)
    harness.run()
    harness.guard.record_error.assert_not_called()
    harness.record_final.assert_called_once()
    assert _statuses(harness.route) == [429]
    assert _headers(harness.route, "retry-after") == [("retry-after", "120")]
    assert dict(raw.response_headers)["Retry-After"] == "2"


def test_upstream_503_control_records_both_cb_and_sq(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = RouteRefusal(503, (), b'{"error":{"code":"upstream_unavailable"}}')
    harness = _make_harness(monkeypatch, upstream)
    harness.run()
    harness.guard.record_error.assert_called_once()
    harness.ports.note_attempt_error.assert_called_once()
    assert harness.ports.note_attempt_error.call_args.args[-1] is upstream


def test_emit_gated_route_failure_with_active_transport_attempt_emits_once() -> None:
    route = _make_route()
    route.handler._transport_attempt = object()
    refusal = build_sq_gate_refusal(33, "Model m is temporarily quarantined")
    sq_route_gate.emit_gated_route_failure(route, refusal, [], [], None)
    _assert_clean_gate_503(route, "33")
    oversized = build_sq_gate_refusal(33, "x" * 2000)
    assert extract_safe_refusal_code(oversized.response_body) == "model_penalized"


def test_emit_gated_route_failure_preserves_sq_storage_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "handle_sq_http_error"
    _symbol(name)  # гарантирует импорт модуля-владельца до подмены
    handled = MagicMock(return_value=True)
    for module_name, module in list(sys.modules.items()):
        if module_name.startswith("core.") and name in vars(module):
            monkeypatch.setattr(module, name, handled)
    headers = {"Retry-After": "5", "Content-Type": "application/json"}
    refusal = SQGateRefusal(503, headers, _symbol("SQ_STORAGE_BODY"), _symbol("SQ_STORAGE_UNAVAILABLE"))

    sq_route_gate.emit_gated_route_failure(_make_route(), refusal, [], [], None)
    handled.assert_called_once()

    handled.reset_mock()
    route = _make_route()
    quota = _rate_limit("60", b'{"error":{"code":"insufficient_quota","message":"quota exceeded"}}')
    sq_route_gate.emit_gated_route_failure(route, refusal, [("r1", quota, SimpleNamespace(pool_key="", label=""))], [], None)
    handled.assert_not_called()
    assert _statuses(route) == [429]


def test_w04_monolith_loc_bounds() -> None:
    def loc(name: str) -> int:
        return len((_ROOT / "core" / name).read_text(encoding="utf-8").splitlines())

    upper_bounds = {
        "request_retry_dispatch.py": 348,
        "sq_route_gate.py": 300,
        "passthrough_turn_store.py": 333,
        "retry_policy_engine.py": 250,
        "request_retry_orchestrator.py": 300,
        "system_reason_codes.py": 183,
        "refusal_dispatch_policy.py": 150,
    }
    exceeded = {name: loc(name) for name, limit in upper_bounds.items() if loc(name) > limit}
    assert exceeded == {}
    assert loc("passthrough_facade.py") == 360
    assert loc("route_failure_telemetry.py") == 296
