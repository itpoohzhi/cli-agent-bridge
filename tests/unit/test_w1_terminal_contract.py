"""Terminal wire errors remain distinct from socket failures."""

# Legacy bridge fixtures expose dynamic handlers; private seams are intentional test targets.
# pyright: reportAny=false, reportPrivateUsage=false
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import final, cast

import pytest

from core.sse_terminal_contract import (
    TerminalErrorRecord,
    TerminalReasonCode,
    format_terminal_error_sse,
    format_terminal_log_fields,
    terminal_contract_enabled,
    terminal_record_from_context,
)
from core.stream_resilience_runtime import (
    EarlyCommitSinkCoordinator,
    StreamResilienceConfig,
)


def always(*_args: object) -> bool:
    return True


def discard(_value: object) -> None:
    return None


@final
class Sink:
    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.fail = False

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        assert status == 200
        assert headers

    def write(self, data: bytes) -> bool:
        if self.fail:
            raise BrokenPipeError
        self.frames.append(data)
        return True


def test_limit_is_not_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    sink = Sink()
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())
    assert not coordinator.emit_chunk(b"data: " + b"x" * 17000 + b"\n\n")
    assert coordinator.wire_limit_exceeded
    assert not coordinator.cancelled
    record = TerminalErrorRecord(
        reason_code=TerminalReasonCode.SSE_LIMIT_EXCEEDED, req_id="r"
    )
    assert coordinator.emit_terminal_frame(format_terminal_error_sse(record).encode())
    assert not coordinator.emit_terminal_frame(
        format_terminal_error_sse(record).encode()
    )
    wire = b"".join(sink.frames).decode()
    assert wire.count("[DONE]") == 1
    payload = cast(
        dict[str, dict[str, object]], json.loads(wire.split("data: ")[1].split("\n")[0])
    )
    error = payload["error"]
    assert error["reason_code"] == "SSE_LIMIT_EXCEEDED"
    assert error["terminal"] is True and error["retryable"] is False
    assert error["req_id"] == "r"


def test_socket_failure() -> None:
    sink = Sink()
    sink.fail = True
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())
    assert not coordinator.emit_chunk(b"data: {}\n\n")
    assert coordinator.cancelled


def test_dynamic_kill_switch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    assert terminal_contract_enabled()
    _ = path.write_text('{"BRIDGE_TERMINAL_CONTRACT":false}')
    assert not terminal_contract_enabled()
    _ = path.write_text("{broken")
    assert not terminal_contract_enabled()


def test_formatting_budget() -> None:
    record = TerminalErrorRecord(reason_code=TerminalReasonCode.UPSTREAM_EOF)
    started = time.perf_counter()
    for _ in range(1000):
        assert format_terminal_log_fields(record)["reason_code"] == "UPSTREAM_EOF"
        assert "[DONE]" in format_terminal_error_sse(record)
    assert (time.perf_counter() - started) / 1000 < 0.001


def test_legacy_limit_still_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "0")
    coordinator = EarlyCommitSinkCoordinator(Sink(), StreamResilienceConfig())
    assert not coordinator.emit_chunk(b"data: " + b"x" * 17000 + b"\n\n")
    assert coordinator.cancelled


def test_precommit_limit_does_not_report_client_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.passthrough_precommit import PrecommitSink

    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    sink = PrecommitSink(Sink(), True, lambda *_: "", BrokenPipeError)
    assert sink.coordinator.start_headers()
    assert sink.write(b"data: " + b"x" * 17000 + b"\n\n") is False
    assert not sink.client_gone()


def test_agy_terminal_replaces_client_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import test_agy_progressive_commit as fixtures
    from agy_runtime import sse_body_runner as runner

    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    observed: list[dict[str, object]] = []

    def capture(_self: object, out: dict[str, object]) -> None:
        observed.append(out)

    monkeypatch.setattr(runner._SseBodyRunner, "_log_final", capture)

    def once(
        _ctx: object, text: Callable[[str], bool], *_args: object
    ) -> dict[str, object]:
        assert not text("x" * 17000)
        return {"state": "client_gone", "rc": 1}

    wire, logs, _ctx = fixtures._serve(once)
    assert observed[-1]["state"] == "sse_limit_exceeded"
    assert "".join(wire).count("[DONE]") == 1
    assert "event: error" in "".join(wire)
    assert not any("client gone mid-stream" in line for line in logs)
    records = [json.loads(line) for line in logs if line.startswith("{")]
    assert any(item.get("reason_code") == "SSE_LIMIT_EXCEEDED" for item in records)


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("failure", ["refused", "broken_pipe", "os_error"])
def test_agy_real_disconnect(monkeypatch: pytest.MonkeyPatch, failure: str, committed: bool) -> None:
    from tests import test_agy_progressive_commit as fixtures
    from agy_runtime.sse_stream_helpers import SseStreamSession

    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    wire: list[str] = []
    logs: list[str] = []
    handler = fixtures._handler(wire, None)
    session = SseStreamSession(handler, {"model": "m", "tag": "r"}, (always, logs.append))

    if committed:
        assert session.commit()
        wire.clear()

    def refuse(_data: str) -> bool:
        wire.append("attempt")
        if failure != "refused":
            raise BrokenPipeError() if failure == "broken_pipe" else OSError("closed")
        return False

    handler._emit = refuse
    assert not session.on_text("hello")
    assert session.disconnected
    assert session.coordinator.cancelled
    assert session.terminal_reason == TerminalReasonCode.CLIENT_DISCONNECTED
    assert not session.on_text("again")
    assert not session.keepalive()
    assert wire == ["attempt"]
    records = [json.loads(line) for line in logs if line.startswith("{")]
    assert len(records) == 1
    assert records[0]["reason_code"] == "CLIENT_DISCONNECTED"
    assert records[0]["req_id"] == "r"
    assert {"wall_ts", "bytes_emitted", "emission_state", "commit_state"} <= records[0].keys()


@pytest.mark.parametrize(
    "code,reason",
    [
        ("upstream_response_too_large", "SSE_LIMIT_EXCEEDED"),
        ("tool_call_parse_error", "TOOL_PARSE_ERROR"),
        ("upstream_incomplete_stream", "MISSING_FINISH_REASON"),
        ("upstream_stream_error", "UPSTREAM_EOF"),
    ],
)
def test_passthrough_terminal_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
    reason: str,
) -> None:
    from adapters.passthrough_adapter import _error_frame

    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    wire = _error_frame({"id": "r"}, code, "Bearer secret-token").decode()
    error = cast(
        dict[str, dict[str, object]], json.loads(wire.split("data: ")[1].split("\n")[0])
    )["error"]
    assert error["reason_code"] == reason
    assert error["req_id"] == "r"
    assert error["terminal"] is True and error["retryable"] is False
    assert "secret-token" not in wire + caplog.text
    assert wire.count("[DONE]") == 1
    assert reason in caplog.text


@pytest.mark.parametrize(
    "io_error,prefix", [(False, "chatcmpl-passthrough"), (True, "chatcmpl-err-")]
)
def test_legacy_error_ids_preserved(io_error: bool, prefix: str) -> None:
    from core.sse_terminal_contract import format_compatible_error_sse

    context: dict[str, object] = {"choice_indices": [0]} if io_error else {}
    wire = format_compatible_error_sse(
        context, "upstream_stream_error", "failed", None, None
    )
    payload = cast(
        dict[str, object], json.loads(wire.split("data: ")[1].split("\n")[0])
    )
    assert str(payload["id"]).startswith(prefix)


def test_runner_client_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import test_agy_progressive_commit as fixtures

    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    def once(*_args: object) -> dict[str, object]:
        return {"state": "client_gone", "rc": 1}
    wire, logs, _ctx = fixtures._serve(once)
    records = [json.loads(line) for line in logs if line.startswith("{")]
    assert [r["reason_code"] for r in records if "reason_code" in r] == ["CLIENT_DISCONNECTED"]
    assert not any("event: error" in frame or "[DONE]" in frame for frame in wire)


def test_runner_preserves_non_wire_terminal_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import test_agy_progressive_commit as fixtures
    from agy_runtime.sse_body_runner import _SseBodyRunner
    from agy_runtime.sse_stream_helpers import SseStreamSession

    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    session = SseStreamSession(
        fixtures._handler([], None), {"model": "m"}, (always, discard)
    )
    session.terminal_reason = TerminalReasonCode.SSE_LIMIT_EXCEEDED
    assert not session.coordinator.wire_limit_exceeded
    disconnected_calls: list[bool] = []
    monkeypatch.setattr(session, "mark_client_disconnected", lambda: disconnected_calls.append(True))

    outcome = _SseBodyRunner(session)._outcome({"state": "client_gone", "rc": 1})

    assert outcome["state"] == "sse_limit_exceeded"
    assert outcome["rc"] == 1
    assert outcome["err"] == "SSE_LIMIT_EXCEEDED"
    assert session.disconnected is False
    assert disconnected_calls == []


def test_terminal_record_accepts_none_bytes_emitted() -> None:
    record = terminal_record_from_context(
        {"bytes_emitted": None}, "upstream_response_too_large"
    )
    assert record.bytes_emitted == 0
    assert record.reason_code == TerminalReasonCode.SSE_LIMIT_EXCEEDED
