"""RATCHET-CLIENT-GONE-001: терминал «клиент отключился» на реальных модулях core."""
# pyright: reportPrivateUsage=false
from __future__ import annotations

import ast
import json
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any, cast

import pytest

from core import passthrough_client_gone as cg, passthrough_precommit, request_retry_dispatch as dispatch
from core.backend_adapter import PreSendTransientError as AdapterPreSendError
from core.log_redaction import redact_log_text
from core.passthrough_abort_fsm import PassthroughAbortFSM
from core.passthrough_adapter_runtime import PassthroughRequest, _handle_request, _RequestRuntime
from core.passthrough_turn_store import _LedgerPublicationSink, _RecordingSink, record_outcome, turn_outcome
from core.passthrough_types import ClientGone
from core.request_retry_orchestrator import RetryFailure
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.request_retry_sink import RequestAttemptSink
from core.route_failure_telemetry import ALLOWED_REFUSAL_STATUSES, extract_safe_refusal_code
from core.routing_contract import PreSendTransientError
from core.runtime_env import _SNAPSHOTS
from core.system_reason_codes import REFUSAL_TELEMETRY_EXTRA_SAFE_CODES, REFUSAL_TELEMETRY_SAFE_CODES, SYSTEM_REASON_CODES
from core.v2_attempt import DeliveryState

_ROOT = Path(__file__).resolve().parents[1]
_ON, _OFF = ('{"passthrough_client_gone_terminal_enabled": %s}' % value for value in ("true", "false"))
_SSE = [("Content-Type", "text/event-stream")]
_DELIVERED = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
_EMPTY = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

class _HandlerSinkLike:
    """Нижнее звено цепочки: HTTP-sink хаба живёт вне core."""
    def __init__(self, *, gone: bool = False, handler: object | None = None) -> None:
        self._handler: Any = NS() if handler is None else handler
        self._client_gone_flag, self.accepts_presend_errors = False, False
        self.gone, self.broken = gone, False
        self.gone_calls, self.status, self.wire = 0, 200, bytearray()
        self.write = self.wire.extend
        self.error_type = lambda: "" if self.status < 400 else "bad_gateway"
    def client_gone(self) -> bool:
        self.gone_calls += 1
        return self.gone
    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        if self.broken:
            self._client_gone_flag = True
            raise BrokenPipeError(len(headers))
        self.status = status

class _SlottedWrap:
    __slots__ = ("_inner",)
    def __init__(self, inner: object) -> None:
        self._inner = inner
    def __getattr__(self, n: str) -> object:
        return getattr(self._inner, n)

_SlotsOnlyHandler = type("_SlotsOnlyHandler", (), {"__slots__": ()})
_ProxyOnly = type("_ProxyOnly", (), {"__getattr__": lambda _, n: {"client_gone": lambda: True}.get(n)})

def _config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str) -> None:
    path = tmp_path / "dynamic.json"
    _ = path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    _SNAPSHOTS.clear()

@pytest.fixture
def flag_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _config(monkeypatch, tmp_path, _ON)
    yield
    _SNAPSHOTS.clear()

def _scope(*, detect_empty: bool = True) -> RequestRetryScope:
    return RequestRetryScope(RequestRetryFlags(empty_result_detection_enabled=detect_empty), "/v1/chat/completions", "m1", "high")

def _chain(bottom: _HandlerSinkLike, *, detect_empty: bool = True) -> RequestAttemptSink:
    reservation: Any = NS(active=False, before_publish=lambda: None, after_publish=lambda: None)
    return RequestAttemptSink(_RecordingSink(_LedgerPublicationSink(cast(Any, bottom), reservation)), _scope(detect_empty=detect_empty))

def _record(bottom: _HandlerSinkLike, sink: object) -> list[str]:
    calls: list[str] = []
    lease = NS(record_success=lambda: calls.append("success"), record_failure=lambda: calls.append("failure"),
               record_discard=lambda reason: calls.append(f"discard:{reason}"))
    tracker = NS(release_probe=lambda *_: calls.append("release_probe"),
                 record_start_success=lambda *_: calls.append("tracker_ok"), record_start_failure=lambda *_: calls.append("tracker_fail"))
    handler = bottom._handler
    handler._current_lease, handler._transport_attempt, handler._trace = lambda: lease, None, NS(request_id="r1")
    host = NS(_passthrough_discard_reason=lambda *_: "", _PENALTY_TRACKER=tracker, FLEET={"models": {}})
    record_outcome(handler, host, sink, "m1", ("b1", None))
    return calls

def _attempt_env(monkeypatch: pytest.MonkeyPatch, handler: object, attempt: Callable[..., object]) -> tuple[Any, Any, list[str]]:
    calls: list[str] = []
    guard = NS(blocked=False, succeed=lambda _: calls.append("succeed"), release=lambda: calls.append("release"),
               record_error=lambda *_: calls.append("err"), record_exception=lambda _: calls.append("exc"))
    monkeypatch.setattr(dispatch, "acquire_cb_guard", lambda *_: guard)
    monkeypatch.setattr(dispatch, "get_route_cb", lambda *_: None)
    runtime = NS(attempt_timeout_s=5.0, deadline=time.monotonic() + 10.0, tools_safe=True, scope=_scope(),
                 should_defer_failure=lambda _: False, note_telemetry=lambda _: None)
    ports = NS(_credential_scope=lambda *_: "c", _effort=lambda _: "high", _RUNTIME=NS(), _attempt=attempt,
               note_attempt_error=lambda *_: calls.append("note_err"), _route_failover=lambda *_: None)
    ctx = dispatch._AttemptContext(NS(handler=handler, host=NS(), model_id="m1", request={}), NS(backend="b1"), {}, cast(Any, runtime), None, ports, 1)
    return ctx, guard, calls

def _run_turn(monkeypatch: pytest.MonkeyPatch, bottom: _HandlerSinkLike, payload: bytes) -> tuple[Any, Any, Any, list[str]]:
    top = _chain(bottom)
    def attempt(*_: object) -> None:
        top.start(200, _SSE)
        if payload:
            top.write(payload)
        bottom.gone = True
        top.finish()
    ctx, guard, calls = _attempt_env(monkeypatch, bottom._handler, attempt)
    dispatch._execute_attempt(ctx)
    return top, ctx, guard, calls

def test_flag_lifecycle_declared_default_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    declared = json.loads((_ROOT / "deploy" / "request-retry.dynamic_config.json").read_text("utf-8"))
    assert declared[cg.FLAG_PASSTHROUGH_CLIENT_GONE_TERMINAL] is False
    monkeypatch.delenv(cg.FLAG_PASSTHROUGH_CLIENT_GONE_TERMINAL, raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    _SNAPSHOTS.clear()
    assert cg.client_gone_terminal_enabled() is False

@pytest.mark.usefixtures("flag_on")
def test_domain_sink_chain_ledger_and_slots() -> None:
    bottom = _HandlerSinkLike(gone=True)
    top = _chain(bottom)
    chain = cg.unwrap_sink_chain(top)
    assert [type(x) for x in chain] == [RequestAttemptSink, _RecordingSink, _LedgerPublicationSink, _HandlerSinkLike]
    assert cg.is_latched_client_gone(top) is False and bottom.gone_calls == 0 and cg.probe_sink_client_gone(top) is True and bottom.gone_calls == 1
    assert cg.latch_client_gone(top) is True and bottom._client_gone_flag is True and "_client_gone_flag" not in vars(chain[2])
    assert cg.is_latched_client_gone(top) and cg.probe_sink_client_gone(top) and bottom.gone_calls == 1
    assert cg.is_handler_client_gone_latched(bottom._handler) is True
    cg.clear_handler_client_gone_latched(bottom._handler)
    assert cg.is_handler_client_gone_latched(bottom._handler) is False
    slots = _HandlerSinkLike(gone=True, handler=_SlotsOnlyHandler())
    assert cg.latch_client_gone(_chain(slots)) is True
    cg.clear_handler_client_gone_latched(slots._handler)
    assert cg.is_handler_client_gone_latched(slots._handler) is False

@pytest.mark.usefixtures("flag_on")
def test_domain_foreign_wrappers_probe_and_delivery_guard() -> None:
    leaf = _HandlerSinkLike()
    wrap = _SlottedWrap(leaf)
    assert cg.unwrap_sink_chain(wrap) == (wrap, leaf) and cg.is_latched_client_gone(wrap) is False and cg.latch_client_gone(wrap) is True and cg.is_latched_client_gone(wrap) is True
    assert leaf in cg.unwrap_sink_chain(NS(inner=None, boundary=NS(sink=leaf))) and cg.probe_sink_client_gone(NS(client_gone=lambda: True)) is True and cg.probe_sink_client_gone(NS(client_gone="not_callable")) is False
    assert cg.probe_sink_client_gone(_SlottedWrap(_ProxyOnly())) is True and cg.probe_sink_client_gone(NS(inner=_ProxyOnly(), client_gone=lambda: False)) is False
    assert cg.should_suppress_empty_result(NS(content_committed=True, client_gone=lambda: True), enabled=True) is False

@pytest.mark.usefixtures("flag_on")
def test_delivered_response_eof_preserves_success(monkeypatch: pytest.MonkeyPatch) -> None:
    bottom = _HandlerSinkLike()
    top, _, _, calls = _run_turn(monkeypatch, bottom, _DELIVERED)
    assert top.scope.content_committed is True and b"[DONE]" in bottom.wire and calls == ["succeed", "release"]
    outcome = _record(bottom, top)
    assert outcome[0] == "success" and not any(x.startswith("discard") for x in outcome) and turn_outcome(top) == "completed"
    assert bottom.gone_calls == 0 and bottom._client_gone_flag is False

@pytest.mark.usefixtures("flag_on")
def test_domain_ttfb_client_gone_suppresses_502_and_penalty(monkeypatch: pytest.MonkeyPatch) -> None:
    bottom = _HandlerSinkLike(gone=True)
    top, ctx, guard, calls = _run_turn(monkeypatch, bottom, b"")
    assert calls == ["release"] and not bottom.wire and bottom._client_gone_flag and cg.is_handler_client_gone_latched(bottom._handler)
    assert _record(bottom, top) == ["discard:client_disconnected", "release_probe"] and turn_outcome(top) == "client_gone"
    calls.clear()
    errors = (RetryFailure("bad_gateway"), OSError("broken"))
    for error in errors:
        dispatch._record_attempt_error(ctx, guard, error)
    assert calls == []
    cg.clear_handler_client_gone_latched(bottom._handler)
    for error in errors:
        dispatch._record_attempt_error(ctx, guard, error)
    assert calls == ["err", "note_err", "exc", "note_err"]

@pytest.mark.usefixtures("flag_on")
def test_domain_ttfb_client_gone_suppresses_502_and_penalty_slot_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    waiting = _HandlerSinkLike(gone=True)
    exchange = PassthroughRequest(path="/v1", raw_body=b"{}", request={}, headers={}, sink=_chain(waiting))
    adapter = NS(config={}, host=NS(), _slots=threading.Semaphore(1))
    _handle_request(adapter, exchange, runtime_factory=lambda *_: NS(open_deadline=time.monotonic() + 5.0))
    assert waiting._client_gone_flag and cg.is_handler_client_gone_latched(waiting._handler)
    bottom = _HandlerSinkLike()
    bottom._handler._passthrough_client_gone_latched = True
    ctx, _, calls = _attempt_env(monkeypatch, bottom._handler, lambda *_: None)
    dispatch._execute_attempt(ctx)
    assert calls == ["succeed", "release"]
    bottom.broken = True
    top = _chain(bottom, detect_empty=False)
    top.start(200, _SSE)
    with pytest.raises(BrokenPipeError):
        top.finish()
    assert cg.is_handler_client_gone_latched(bottom._handler) is True

def _opening_runtime(monkeypatch: pytest.MonkeyPatch, bottom: _HandlerSinkLike, error: Exception, gone: bool) -> tuple[Any, list[bool]]:
    failures: list[bool] = []
    def fail_open(*_: object) -> None:
        bottom.gone = gone
        raise error
    monkeypatch.setattr(passthrough_precommit, "open_response", fail_open)
    runtime: Any = object.__new__(_RequestRuntime)
    sink: Any = _chain(bottom).inner
    deadline = time.monotonic() + 5.0
    adapter = NS(_client_gone_exc=ClientGone, host=None, _fail_io=lambda *_, **__: failures.append(True))
    runtime.__dict__.update(
        exchange=PassthroughRequest(path="/v1", raw_body=b"{}", request={}, headers={}, sink=sink), adapter=adapter,
        delivery=DeliveryState.NOT_SENT, attempt_index=0, internal=False, computed_upstream_headers={},
        open_deadline=deadline, slide=NS(deadline_s=deadline), _aborted=threading.Event(), _fsm=PassthroughAbortFSM(lambda: None),
    )
    return runtime, failures

@pytest.mark.usefixtures("flag_on")
@pytest.mark.parametrize("fsm", ["0", "1"])
@pytest.mark.parametrize("kind", [OSError, PreSendTransientError, AdapterPreSendError])
def test_domain_open_response_fsm_off_and_presend_client_gone(monkeypatch: pytest.MonkeyPatch, fsm: str, kind: type[Exception]) -> None:
    monkeypatch.setenv("BRIDGE_PASSTHROUGH_ABORT_FSM", fsm)
    bottom = _HandlerSinkLike()
    runtime, failures = _opening_runtime(monkeypatch, bottom, kind("boom"), True)
    with pytest.raises(ClientGone):
        runtime.open_response()
    assert bottom._client_gone_flag is True and not failures
    live = _HandlerSinkLike()
    runtime, failures = _opening_runtime(monkeypatch, live, kind("boom"), False)
    assert runtime.open_response() is False and failures == [True] and live._client_gone_flag is False

def test_flag_lifecycle_off_on_off_and_corrupt_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    deep = NS(inner=NS(_client_gone_flag=True))
    for text, expected in ((_OFF, False), (_ON, True), (_OFF, False), (_ON, True), ("{bad", False)):
        _config(monkeypatch, tmp_path, text)
        assert cg.client_gone_terminal_enabled() is expected
        assert cg.classify_passthrough_client_gone(deep).is_gone is expected
    _config(monkeypatch, tmp_path, _OFF)
    bottom = _HandlerSinkLike(gone=True)
    top = _chain(bottom)
    assert cg.latch_client_gone(top) is False and cg.check_open_client_gone(top) is False and cg.should_suppress_empty_result(top) is False
    with pytest.raises(RetryFailure):
        top.finish()
    assert bottom.gone_calls == 0 and bottom._client_gone_flag is False and cg.classify_passthrough_client_gone(top).is_gone is False
    bottom._client_gone_flag = True
    assert cg.classify_passthrough_client_gone(top) == cg.ClientGoneTerminal(True, cg.CLIENT_DISCONNECTED_REASON, True)

@pytest.mark.usefixtures("flag_on")
def test_control_preserved_empty_200_and_upstream_502_and_taxonomy() -> None:
    top = _chain(_HandlerSinkLike())
    top.start(200, _SSE)
    top.write(_EMPTY)
    with pytest.raises(RetryFailure) as caught:
        top.finish()
    assert caught.value.kind == "empty_result"
    bottom = _HandlerSinkLike()
    failed = _chain(bottom)
    failed.start(502, [("Content-Type", "application/json")])
    failed.write(RetryFailure("bad_gateway").response_body or b"")
    failed.finish()
    assert extract_safe_refusal_code(bytes(bottom.wire)) == "bad_gateway" and _record(bottom, failed)[0] == "failure" and turn_outcome(failed) == "error"
    for code in ("empty_result", "bad_gateway", "client_disconnected", "upstream_http_502"):
        assert extract_safe_refusal_code(json.dumps({"error": {"code": code}})) == code
    assert extract_safe_refusal_code(b'{"error":{"code":"totally_made_up"}}') == "unknown" and extract_safe_refusal_code(json.dumps({"pad": "x" * 600, "code": "empty_result"})) is None
    assert REFUSAL_TELEMETRY_EXTRA_SAFE_CODES <= SYSTEM_REASON_CODES
    for code in REFUSAL_TELEMETRY_SAFE_CODES:
        assert code in redact_log_text(f"route refused: {code}")
    assert ALLOWED_REFUSAL_STATUSES == {402, 408, 429, 502, 503, 504}

def _complexity(function: ast.AST) -> int:
    nodes = list(ast.walk(function))
    score = 1 + sum(isinstance(n, (ast.If, ast.For, ast.While, ast.IfExp, ast.ExceptHandler, ast.Assert)) for n in nodes)
    score += sum(len(n.values) - 1 for n in nodes if isinstance(n, ast.BoolOp))
    return score + sum(1 + len(n.ifs) for n in nodes if isinstance(n, ast.comprehension))

def _imports(tree: ast.Module) -> Iterator[str]:
    for node in (n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))):
        prefix = f"{node.module}." if isinstance(node, ast.ImportFrom) else ""
        yield from (prefix + alias.name for alias in node.names)

def _check_functions(tree: ast.Module) -> None:
    for node in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg]
        assert len([a for a in args if a is not None and a.arg not in ("self", "cls")]) <= 5, node.name
        assert (node.end_lineno or 0) - node.lineno < 40 and _complexity(node) <= 10, node.name

def _check_ceilings(lines: dict[str, int]) -> None:
    ceilings = {"request_retry_sink": 300, "request_retry_dispatch": 305, "route_failure_telemetry": 300,
                "passthrough_adapter_runtime": 414, "passthrough_turn_store": 333}
    assert not {name: lines[name] for name, limit in ceilings.items() if lines[name] > limit}
    assert [lines[n] for n in ("codex_zero_canon_policy", "passthrough_facade", "request_retry_scope")] == [305, 360, 309]

def test_mmod_or_monolith_invariants() -> None:
    lines = {p.stem: len(p.read_text("utf-8").splitlines()) for p in (_ROOT / "core").glob("*.py")}
    tree = ast.parse((_ROOT / "core" / "passthrough_client_gone.py").read_text("utf-8"))
    assert lines["passthrough_client_gone"] <= 300
    _check_functions(tree)
    banned = ("adapters", "bridges", "server", "core.passthrough_facade", "core.tool_emulation")
    assert not [m for m in _imports(tree) if any(m == b or m.startswith(f"{b}.") for b in banned)]
    assert not [k for k, v in vars(cg).items() if not k.startswith("__") and isinstance(v, (dict, list, set))]
    _check_ceilings(lines)
