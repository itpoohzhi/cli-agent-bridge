"""Council F-001..F-009 regressions without network or vendor processes."""
from __future__ import annotations

# pyright: strict, reportPrivateUsage=false

import json
import os
import stat
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from core import exec_loop_facade as facade, exec_loop_tools_exec as tools, passthrough_facade
from core.exec_loop_runner import ExecLoopRunner, _CollectorSink
from core.exec_loop_types import (
    ERR_EXEC_LOOP_CANCELLED, ERR_EXEC_LOOP_MAX_TURNS, ERR_EXEC_LOOP_UPSTREAM,
    LoopOutcome, LoopSinkProtocol, ToolCallRequest,
)
from core.exec_profile_sessions import ExecTurnLease
from core.exec_profile_dispatch import apply_exec_plan_to_ctx
from core.exec_profile_types import ExecConfigSnapshot, ExecPlan
from core.http_post_routing import PostRoute
from tests.test_exec_loop_contract import Sink, context
from tests.test_exec_loop_runtime import assert_pid_gone


def call(name: str, **args: object) -> ToolCallRequest:
    return ToolCallRequest("council", name, json.dumps(args))


def snapshot(cap: float) -> ExecConfigSnapshot:
    return ExecConfigSnapshot(True, True, 1, "digest", {}, (), safety_cap_s=cap)


def plan(cwd: str | None) -> ExecPlan:
    return ExecPlan("coder", "coder", "server", cwd, None, "scope", "grant", 1)


class LeaseMock:
    mark_possible_effect: Mock
    mark_completed: Mock
    mark_unknown: Mock

    def __init__(self) -> None:
        self.mark_possible_effect = Mock(return_value=True)
        self.mark_completed = Mock()
        self.mark_unknown = Mock()


def route_fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[PostRoute, LeaseMock, Sink]:
    sink = Sink()
    handler = SimpleNamespace(headers={}, path="/v1/chat/completions", _cancel_event=None)
    host = SimpleNamespace(flag_enabled=Mock(return_value=False),
                           _HandlerSink=Mock(return_value=sink), _trace_headers=Mock(return_value={}))
    route = SimpleNamespace(handler=handler, host=host, model_id="model", request={}, alias_effort="")
    service = Mock()
    service.revalidate_lease = Mock(return_value=True)
    service.load_snapshot = Mock(return_value=snapshot(10.0))
    monkeypatch.setattr(facade, "get_exec_service", Mock(return_value=service))
    monkeypatch.setattr(facade, "is_server_loop_enabled", Mock(return_value=True))
    monkeypatch.setattr(facade, "is_coder_unrestricted_enabled", Mock(return_value=True))
    return cast(PostRoute, cast(object, route)), LeaseMock(), sink


@pytest.mark.parametrize("cwd", ["", "relative"])
def test_f001_invalid_path_cwd(tmp_path: Path, cwd: str) -> None:
    with pytest.raises(ValueError, match="^invalid_cwd$"):
        _ = tools.resolve_confined_path(".", replace(context(tmp_path), canonical_cwd=cwd))


def test_f001_ingress_before_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    route, lease, sink = route_fixture(monkeypatch)
    reject = Mock()
    monkeypatch.setattr(facade, "reject_exec_error", reject)
    facade.serve_passthrough_with_exec(route, Mock(), None, (plan(None), cast(ExecTurnLease, cast(object, lease))))
    reject.assert_called_once_with(cast(object, route.handler), 400, "invalid_exec_cwd", "execution cwd is missing")
    cast(Mock, lease.mark_possible_effect).assert_not_called()
    assert sink.status == 0


def test_f002_timeout_clamped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent"))
    limits = facade.resolve_loop_limits(snapshot(120), environ={
        "BRIDGE_EXEC_LOOP_TOOL_TIMEOUT_S": "9999", "BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "absent")})
    assert limits.tool_timeout_s == 120


def test_f002_inference_keeps_session_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    route, lease, sink = route_fixture(monkeypatch)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent"))
    monkeypatch.setenv("BRIDGE_EXEC_LOOP_TOOL_TIMEOUT_S", "0.25")
    assert facade.resolve_loop_limits(snapshot(10.0)).tool_timeout_s == 0.25
    requests: list[Mapping[str, object]] = []
    def respond(**kwargs: object) -> None:
        requests.append(cast(Mapping[str, object], kwargs["request"]))
        target = cast(LoopSinkProtocol, kwargs["sink"])
        n = len(requests)
        if n == 1:
            time.sleep(0.3)
        name, args = ("list_directory", {}) if n == 1 else ("bash", {"command": "echo council"})
        calls = [] if n == 3 else [{"id": str(n), "function": {"name": name, "arguments": json.dumps(args)}}]
        target.start(200, [("Content-Type", "application/json")])
        target.write(json.dumps({"choices": [{"message": {"content": "done", "tool_calls": calls}}]}).encode())
    adapter = Mock(handle=Mock(side_effect=respond))
    facade.serve_passthrough_with_exec(route, adapter, None, (plan(str(tmp_path)), cast(ExecTurnLease, cast(object, lease))))
    assert len(requests) == 3 and sink.status == 200
    messages = cast(list[dict[str, object]], requests[-1]["messages"])
    result = cast(dict[str, object], json.loads(cast(str, messages[-1]["content"])))
    assert result["ok"] is True and result["output"] == "council\n"
    cast(Mock, lease.mark_completed).assert_called_once()


def test_f002_exhausted_session(tmp_path: Path) -> None:
    runtime = tools.ExecLoopToolRuntime(deadline_s=time.monotonic() - 1)
    try:
        result = runtime.execute(call("bash", command="echo forbidden"),
                                 replace(context(tmp_path), unrestricted_coder=True))
        assert not result.ok and result.error_code == ERR_EXEC_LOOP_CANCELLED
    finally:
        runtime.close()


@pytest.mark.parametrize("code", [ERR_EXEC_LOOP_CANCELLED, ERR_EXEC_LOOP_UPSTREAM, ERR_EXEC_LOOP_MAX_TURNS, None])
def test_f003_lease_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str | None) -> None:
    route, lease, _ = route_fixture(monkeypatch)
    outcome = LoopOutcome(code is None, "", None, {}, 1, 0, code)
    run = Mock(return_value=outcome)
    monkeypatch.setattr(ExecLoopRunner, "run", run)
    facade.serve_passthrough_with_exec(route, Mock(), None, (plan(str(tmp_path)), cast(ExecTurnLease, cast(object, lease))))
    run.assert_called_once()
    if outcome.ok:
        cast(Mock, lease.mark_completed).assert_called_once()
        cast(Mock, lease.mark_unknown).assert_not_called()
    else:
        cast(Mock, lease.mark_unknown).assert_called_once()
        cast(Mock, lease.mark_completed).assert_not_called()


def test_f004_expanded_sensitive_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    sensitive = Path(os.path.expanduser("~/.ssh"))
    sensitive.mkdir()
    ctx = replace(context(tmp_path), sensitive_roots=("~/.ssh",))
    with pytest.raises(ValueError, match="^sensitive_path$"):
        _ = tools.resolve_confined_path(sensitive.relative_to(tmp_path).as_posix(), ctx)


def test_f005_bounded_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "MAX_READ_FILE_BYTES", 128)
    path = tmp_path / "large"
    _ = path.write_bytes(b"x" * 129)
    with pytest.raises(ValueError, match="^file_too_large$"):
        _ = tools._read_regular(path)
    runtime = tools.ExecLoopToolRuntime()
    try:
        result = runtime.execute(call("read_file", path="large"), context(tmp_path))
        assert not result.ok and result.output == "file_too_large"
    finally:
        runtime.close()


def test_f006_background_cleanup(tmp_path: Path) -> None:
    runtime = tools.ExecLoopToolRuntime()
    started = time.monotonic()
    try:
        result = runtime.execute(call("bash", command="sleep 30 >/dev/null 2>&1 & echo $!"),
                                 replace(context(tmp_path), unrestricted_coder=True))
        assert result.ok and result.exit_code == 0
        assert time.monotonic() - started < 1.0
        assert_pid_gone(int(result.output.strip()))
    finally:
        runtime.close()


def test_f006_tool_timeout(tmp_path: Path) -> None:
    ctx = context(tmp_path)
    ctx = replace(ctx, unrestricted_coder=True, limits=replace(ctx.limits, tool_timeout_s=0.05))
    runtime = tools.ExecLoopToolRuntime()
    try:
        result = runtime.execute(call("bash", command="sleep 30"), ctx)
        assert not result.ok and result.error_code == "tool_timeout"
    finally:
        runtime.close()


def test_f007_sse_identity_and_order() -> None:
    sink = _CollectorSink()
    sink.start(200, [("Content-Type", "text/event-stream")])
    seen: set[int] = set()
    for index in (1, 0, 1, 0):
        fragment = {"index": index, "id": f"id{index}", "function": {
            "name": "read_file", "arguments": '{"path":' if index not in seen else '"a"}'}}
        seen.add(index)
        frame = json.dumps({"choices": [{"delta": {"tool_calls": [fragment]}}]}).encode()
        sink.write(b"data: " + frame + b"\n\n")
    assert sink.finalize().tool_calls == tuple(
        ToolCallRequest(f"id{i}", "read_file", '{"path":"a"}') for i in (0, 1))


def test_f008_handler_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    route, lease, _ = route_fixture(monkeypatch)
    monkeypatch.setattr(ExecLoopRunner, "run", Mock(return_value=LoopOutcome(True, "", "stop", {}, 1, 0)))
    facade.dispatch_passthrough_entry(route, Mock(), None, (plan(str(tmp_path)), cast(ExecTurnLease, cast(object, lease))), Mock())
    assert facade.exec_effect_blocks_failover(cast(object, route.handler))
    assert passthrough_facade._replay_gate(route, None, Mock()) is False
    legacy = Mock()
    facade.dispatch_passthrough_entry(route, Mock(), None, (None, None), legacy)
    legacy.assert_called_once()
    assert not facade.exec_effect_blocks_failover(cast(object, route.handler))
    assert passthrough_facade._replay_gate(route, None, Mock()) is True


def test_f009_patch_permissions(tmp_path: Path) -> None:
    path = tmp_path / "script"
    _ = path.write_text("#!/bin/sh\necho old\n")
    path.chmod(0o755)
    runtime = tools.ExecLoopToolRuntime()
    try:
        result = runtime.execute(call("apply_patch", path="script", target="old", replacement="new"), context(tmp_path))
        assert result.ok and path.read_text() == "#!/bin/sh\necho new\n"
        assert stat.S_IMODE(path.stat().st_mode) == 0o755
    finally:
        runtime.close()


@pytest.mark.parametrize("field,missing", [
    ("requested_turn_id", True), ("requested_turn_id", False), ("resume_turn_id", False),
])
def test_native_exec_turn_scope_allowed(field: str, missing: bool) -> None:
    get_turn, send = Mock(), Mock()
    get_turn.side_effect = LookupError("new turn") if missing else None
    get_turn.return_value = SimpleNamespace(exec_authorization_scope="scope")
    host = SimpleNamespace(TURN_MANAGER=SimpleNamespace(get_turn=get_turn), _owner_token_hash=Mock(return_value="owner"))
    handler = SimpleNamespace(_send=send)
    route = cast(PostRoute, cast(object, SimpleNamespace(host=host, handler=handler)))
    ctx: dict[str, object] = {field: "turn-id"}
    assert apply_exec_plan_to_ctx(route, ctx, plan("/project")) is True
    assert ctx["exec_authorization_scope"] == "scope"
    get_turn.assert_called_once_with("turn-id", owner_token_hash="owner")
    send.assert_not_called()


@pytest.mark.parametrize("field,failure,scope", [
    ("resume_turn_id", LookupError, "scope"),
    ("requested_turn_id", PermissionError, "scope"),
    ("resume_turn_id", PermissionError, "scope"),
    ("requested_turn_id", ValueError, "scope"),
    ("resume_turn_id", ValueError, "scope"),
    ("requested_turn_id", None, "foreign-scope"),
    ("requested_turn_id", None, None),
    ("resume_turn_id", None, "foreign-scope"),
    ("resume_turn_id", None, None),
])
def test_native_exec_turn_scope_forbidden(field: str, failure: type[Exception] | None, scope: str | None) -> None:
    get_turn, send = Mock(), Mock()
    get_turn.side_effect = failure
    get_turn.return_value = SimpleNamespace(exec_authorization_scope=scope)
    host = SimpleNamespace(TURN_MANAGER=SimpleNamespace(get_turn=get_turn), _owner_token_hash=Mock(return_value="owner"))
    handler = SimpleNamespace(_send=send)
    route = cast(PostRoute, cast(object, SimpleNamespace(host=host, handler=handler)))
    ctx: dict[str, object] = {field: "turn-id", "authorization_scope": "scope"}
    assert apply_exec_plan_to_ctx(route, ctx, plan("/project")) is False
    assert "exec_authorization_scope" not in ctx
    send.assert_called_once()
    status, error = cast(tuple[int, dict[str, dict[str, object]]], send.call_args.args)
    assert status == 403 and error["error"]["code"] == "exec_profile_forbidden"
