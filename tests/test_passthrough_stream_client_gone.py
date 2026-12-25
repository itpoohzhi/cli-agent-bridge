from __future__ import annotations

# pyright: reportPrivateUsage=false
import ast
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any, cast

import pytest

from core import passthrough_client_gone as cg, request_retry_dispatch as dispatch
from core.passthrough_abort_fsm import PassthroughAbortFSM
from core.passthrough_adapter_runtime import _RequestRuntime
from core.passthrough_turn_store import _LedgerPublicationSink, _RecordingSink, record_outcome, turn_outcome
from core.refusal_policy import UpstreamStreamRefusal
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.request_retry_sink import RequestAttemptSink
from core.runtime_env import _SNAPSHOTS
from core.sse_terminal_contract import TerminalErrorRecord, TerminalReasonCode, format_terminal_error_sse

_SSE = [("Content-Type", "text/event-stream")]
_ROOT = Path(__file__).resolve().parents[1]


class _Bottom:
    def __init__(self, gone: bool = True) -> None:
        self._handler: Any = NS()
        self._client_gone_flag = False
        self.accepts_presend_errors = False
        self.gone, self.gone_calls, self.status = gone, 0, 200
        self.wire = bytearray()

    def client_gone(self) -> bool:
        self.gone_calls += 1
        return self.gone

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status = status

    def write(self, data: bytes) -> None:
        self.wire.extend(data)

    def error_type(self) -> str:
        return ""


def _chain(bottom: _Bottom) -> RequestAttemptSink:
    reservation = NS(active=False, before_publish=lambda: None, after_publish=lambda: None)
    inner = _RecordingSink(_LedgerPublicationSink(cast(Any, bottom), reservation))
    scope = RequestRetryScope(RequestRetryFlags(empty_result_detection_enabled=True), "/v1/chat/completions", "m1", "high")
    return RequestAttemptSink(inner, scope)


@pytest.fixture
def flag_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    path = tmp_path / "dynamic.json"
    path.write_text('{"passthrough_client_gone_terminal_enabled": true}', encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    _SNAPSHOTS.clear()
    yield
    _SNAPSHOTS.clear()


@pytest.fixture
def flag_off(flag_on: None, tmp_path: Path) -> None:
    (tmp_path / "dynamic.json").write_text(
        '{"passthrough_client_gone_terminal_enabled": false}', encoding="utf-8")
    _SNAPSHOTS.clear()


def _watch(top: RequestAttemptSink) -> Any:
    runtime: Any = object.__new__(_RequestRuntime)
    runtime.__dict__.update(exchange=NS(sink=top), adapter=NS(limits=NS(poll_interval_s=0.01)),
                            slide=NS(deadline_s=time.monotonic() + 2.0), _socket=None,
                            _stop=threading.Event(), _aborted=threading.Event(), _transport_lock=threading.Lock())
    runtime._fsm = PassthroughAbortFSM(runtime._abort_io)
    try:
        runtime._watch()
    finally:
        runtime._stop.set()
    assert runtime._aborted.is_set()
    return runtime


@pytest.mark.usefixtures("flag_on")
@pytest.mark.parametrize("fsm", ["0", "1"])
def test_watcher_latches_client_gone_when_uncommitted_flag_on(monkeypatch: pytest.MonkeyPatch, fsm: str) -> None:
    monkeypatch.setenv("BRIDGE_PASSTHROUGH_ABORT_FSM", fsm)
    bottom = _Bottom()
    top = _chain(bottom)
    assert top.scope.content_committed is False
    runtime = _watch(top)
    if fsm == "1":
        assert runtime._fsm.is_client_cancelled() is True
    assert bottom._client_gone_flag is True
    assert cg.is_handler_client_gone_latched(bottom._handler) is True


@pytest.mark.usefixtures("flag_on")
def test_watcher_does_not_latch_when_content_committed() -> None:
    bottom = _Bottom()
    top = _chain(bottom)
    top.scope.commit()
    _watch(top)
    assert bottom._client_gone_flag is False
    assert cg.is_handler_client_gone_latched(bottom._handler) is False


@pytest.mark.usefixtures("flag_off")
def test_watcher_does_not_latch_when_flag_off() -> None:
    bottom = _Bottom()
    _watch(_chain(bottom))
    assert bottom._client_gone_flag is False
    assert cg.is_handler_client_gone_latched(bottom._handler) is False


def _error_frame() -> bytes:
    frame = format_terminal_error_sse(TerminalErrorRecord(reason_code=TerminalReasonCode.UPSTREAM_EOF)).encode("utf-8")
    payload = json.loads(frame.split(b"data: ", 1)[1].split(b"\n", 1)[0])
    assert "code" not in payload["error"]
    return frame


def _record(bottom: _Bottom, top: RequestAttemptSink) -> list[str]:
    calls: list[str] = []
    lease = NS(record_success=lambda: calls.append("success"), record_failure=lambda: calls.append("failure"),
               record_discard=lambda reason: calls.append(f"discard:{reason}"))
    tracker = NS(release_probe=lambda *_: calls.append("release_probe"),
                 record_start_success=lambda *_: calls.append("tracker_ok"), record_start_failure=lambda *_: calls.append("tracker_fail"))
    bottom._handler._current_lease = lambda: lease
    bottom._handler._transport_attempt, bottom._handler._trace = None, NS(request_id="r1")
    host = NS(_passthrough_discard_reason=lambda *_: "", _PENALTY_TRACKER=tracker, FLEET={"models": {}})
    record_outcome(bottom._handler, host, top, "m1", ("b1", None))
    return calls


def _attempt_error(bottom: _Bottom) -> list[str]:
    calls: list[str] = []
    guard = NS(record_error=lambda *_: calls.append("record_error"), record_exception=lambda *_: calls.append("record_exception"))
    runtime = NS(should_defer_failure=lambda _: False)
    ports = NS(note_attempt_error=lambda *_: calls.append("note_attempt_error"), _route_failover=lambda *_: None)
    ctx = dispatch._AttemptContext(NS(handler=bottom._handler, host=NS()), NS(backend="b1"), {}, cast(Any, runtime), None, ports, 1)
    dispatch._record_attempt_error(ctx, cast(Any, guard), UpstreamStreamRefusal(502, (), b"{}"))
    return calls


@pytest.mark.usefixtures("flag_on")
def test_stream_error_frame_without_code_suppressed_when_client_gone_flag_on() -> None:
    bottom = _Bottom()
    top = _chain(bottom)
    top.start(200, _SSE)
    top.write(_error_frame())
    assert bottom.wire == b""
    assert bottom._client_gone_flag is True
    assert cg.is_handler_client_gone_latched(bottom._handler) is True
    top.finish()
    assert _record(bottom, top) == ["discard:client_disconnected", "release_probe"]
    assert turn_outcome(top) == "client_gone"
    assert _attempt_error(bottom) == []


def _assert_refusal(gone: bool) -> None:
    bottom = _Bottom(gone)
    top = _chain(bottom)
    top.start(200, _SSE)
    with pytest.raises(UpstreamStreamRefusal, match="route_refused") as caught:
        top.write(_error_frame())
    assert caught.value.status_code == 502
    assert bottom._client_gone_flag is False


@pytest.mark.usefixtures("flag_on")
def test_stream_error_frame_raises_502_when_client_alive_control() -> None:
    _assert_refusal(False)


@pytest.mark.usefixtures("flag_off")
def test_stream_error_frame_raises_502_when_client_gone_flag_off_control() -> None:
    _assert_refusal(True)


@pytest.mark.usefixtures("flag_on")
def test_healthy_stream_frame_does_not_probe_client_gone() -> None:
    bottom = _Bottom()
    top = _chain(bottom)
    top.start(200, _SSE)
    top.write(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
    assert bottom.gone_calls == 0


def _complexity(function: ast.AST) -> int:
    nodes = list(ast.walk(function))
    branches = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith)
    score = 1 + sum(isinstance(n, branches) for n in nodes)
    score += sum(len(n.values) - 1 for n in nodes if isinstance(n, ast.BoolOp))
    score += sum(1 + len(n.ifs) for n in nodes if isinstance(n, ast.comprehension))
    return score + sum(len(n.cases) for n in nodes if isinstance(n, ast.Match))


def test_mmod_bounds_runtime_and_sink() -> None:
    source = (_ROOT / "core/request_retry_sink.py").read_text("utf-8")
    assert len(source.splitlines()) <= 300
    assert len((_ROOT / "core/passthrough_adapter_runtime.py").read_text("utf-8").splitlines()) <= 414
    function = next(n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == "_raise_on_stream_error")
    assert (function.end_lineno or function.lineno) - function.lineno + 1 < 40
    assert _complexity(function) <= 10
