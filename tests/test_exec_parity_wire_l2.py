"""L2 wire-тесты паритета CLI server-loop (agy/msp-v1/opencode-acp/qoder-acp) и native."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.agy_adapter import AgyBackendAdapter
from core.backend_routing_models import ToolCall, ToolFunction, TurnResult, Usage
from core.exec_loop_facade import dispatch_bound_route
from core.exec_loop_transport import (
    CliServerLoopTransport,
    CliSlotGate,
    CliTransportPolicy,
    CliTurnMeta,
    enforce_suppressed_cli_request,
    invoke_cli_backend_adapter,
)
from core.exec_profile_capabilities import resolve_execution_owner, resolve_route_capabilities
from core.exec_profile_types import (
    ALLOWED_EXEC_PROFILES,
    ExecConfigSnapshot,
    ExecGrant,
    ExecPlan,
)


class _FakeSink:
    def __init__(self, handler: Any = None, extra_headers: Any = None) -> None:
        del handler, extra_headers
        self.status: int = 0
        self.headers: list[tuple[str, str]] = []
        self.chunks: list[bytes] = []

    def client_gone(self) -> bool:
        return False

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status = status
        self.headers = list(headers)

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    def body_json(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(b"".join(self.chunks).decode("utf-8")))


class _FakeLease:
    def __init__(self, lease_id: str) -> None:
        self.lease_id = lease_id
        self.states: list[str] = []

    def mark_possible_effect(self) -> bool:
        self.states.append("POSSIBLE_EFFECT")
        return True

    def mark_completed(self) -> None:
        self.states.append("COMPLETED")

    def mark_unknown(self) -> None:
        self.states.append("UNKNOWN")


@dataclass
class _FakeService:
    snap: ExecConfigSnapshot
    enabled: bool = True

    def is_enabled(self) -> bool:
        return self.enabled

    def revalidate_lease(self, lease: object) -> bool:
        del lease
        return True

    def load_snapshot(self) -> ExecConfigSnapshot:
        return self.snap


def test_agy_adapter_exports_real_protocol() -> None:
    """AgyBackendAdapter экспортирует _protocol='agy-stream-json' для точного lookup."""
    assert AgyBackendAdapter.kind == "agy"
    assert getattr(AgyBackendAdapter, "_protocol") == "agy-stream-json"


@pytest.mark.parametrize(
    "kind,protocol",
    [
        ("agy", "agy-stream-json"),
        ("stdio_resident", "agy-stream-json"),
        ("stdio_resident", "msp-v1"),
        ("stdio_resident", "opencode-acp"),
        ("stdio_resident", "qoder-acp"),
    ],
)
def test_cli_protocols_default_off_and_enable_declaratively(kind: str, protocol: str) -> None:
    """CLI server-loop выключен по умолчанию и включается только по белому списку."""
    off_caps = resolve_route_capabilities(kind, protocol)
    assert off_caps is not None
    assert not off_caps.supports_server_native
    assert resolve_execution_owner(off_caps) == "LEGACY"

    on_caps = resolve_route_capabilities(
        kind,
        protocol,
        cli_server_loop_enabled=True,
        cli_server_loop_transports=(protocol,),
    )
    assert on_caps is not None
    assert on_caps.supports_server_native
    assert on_caps.translator_id == "exec-server-loop"
    assert "coder" in on_caps.supported_profiles
    assert resolve_execution_owner(on_caps) == "SERVER_LOOP"


@pytest.mark.parametrize("protocol", ["codex-app-server-v2", "claude-stream-json"])
def test_native_protocols_stay_existing_native(protocol: str) -> None:
    """Codex v2 и Claude native сохраняют EXISTING_NATIVE независимо от CLI флага."""
    caps = resolve_route_capabilities(
        "stdio_resident",
        protocol,
        cli_server_loop_enabled=True,
        cli_server_loop_transports=("agy-stream-json", "msp-v1", "opencode-acp", "qoder-acp"),
    )
    assert caps is not None
    assert caps.translator_id == protocol
    assert resolve_execution_owner(caps) == "EXISTING_NATIVE"


def test_cli_server_loop_full_rw_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Полный маршрут dispatch_bound_route -> CliServerLoopTransport -> execute_turn R/W."""
    monkeypatch.setenv("BRIDGE_EXEC_SERVER_LOOP_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_EXEC_CODER_UNRESTRICTED_ENABLED", "1")
    target = tmp_path / "hello.txt"
    seen_contexts: list[Any] = []

    class _FakeAgyAdapter:
        kind = "agy"
        _protocol = "agy-stream-json"

        def execute_turn(self, ctx: Any, sse_writer: object) -> TurnResult:
            del sse_writer
            seen_contexts.append(ctx)
            step = len(seen_contexts)
            if step == 1:
                call = ToolCall(
                    index=0,
                    id="call-w1",
                    function=ToolFunction(
                        name="write_file",
                        arguments=json.dumps({"path": "hello.txt", "content": "parity-ok\n"}),
                    ),
                )
                return TurnResult(state="tool_calls", text="", tool_calls=(call,), usage=Usage(10, 5, 15))
            if step == 2:
                call = ToolCall(
                    index=0,
                    id="call-r1",
                    function=ToolFunction(
                        name="read_file",
                        arguments=json.dumps({"path": "hello.txt"}),
                    ),
                )
                return TurnResult(state="tool_calls", text="", tool_calls=(call,), usage=Usage(12, 4, 16))
            assert "parity-ok" in ctx.prompt
            return TurnResult(state="done", text="done-ok", usage=Usage(20, 6, 26))

    caps = resolve_route_capabilities(
        "agy", "agy-stream-json",
        cli_server_loop_enabled=True, cli_server_loop_transports=("agy-stream-json",),
    )
    assert caps is not None
    snap = ExecConfigSnapshot(
        enabled=True, valid=True, generation=1, content_sha256="a" * 64,
        grants={"g": ExecGrant("g1", ALLOWED_EXEC_PROFILES, (str(tmp_path),))},
        sensitive_roots=(), default_cwd=str(tmp_path),
        cli_server_loop_enabled=True, cli_server_loop_transports=("agy-stream-json",),
    )
    service = _FakeService(snap)
    monkeypatch.setattr("core.exec_loop_facade.get_exec_service", lambda _: service)
    sink = _FakeSink()
    handler = SimpleNamespace(
        headers={}, path="/v1/chat/completions", _cancel_event=None,
        _request_id="rid-l2", _exec_possible_effect=False,
        _send=lambda status, payload, extra_headers=None: sink.start(status, []),
    )
    host = SimpleNamespace(
        PassthroughAdapter=type("PA", (), {}),
        flag_enabled=lambda _: False,
        _HandlerSink=lambda h, extra_headers=None: sink,
        _trace_headers=lambda _: {},
    )
    route = SimpleNamespace(
        handler=handler, host=host, model={"backend": "agy", "model": "gemini-helium"},
        model_id="gemini-helium-high", alias_effort="high",
        request={"model": "gemini-helium-high", "messages": [{"role": "user", "content": "write and read"}]},
    )
    plan = ExecPlan(
        requested_profile="coder", effective_profile="coder", execution_mode="server",
        canonical_cwd=str(tmp_path), capabilities=caps, authorization_scope="scope-1",
        grant_id="g1", config_generation=1, requires_cwd_lock=True,
        execution_owner="SERVER_LOOP", exec_protocol="agy-stream-json",
    )
    lease = _FakeLease("lease-l2")
    handled = dispatch_bound_route(
        cast(Any, route), _FakeAgyAdapter(), None, cast(Any, (plan, lease)), lambda *_: None,
    )
    assert handled is True
    assert target.read_text(encoding="utf-8") == "parity-ok\n"
    assert len(seen_contexts) == 3
    for ctx in seen_contexts:
        assert ctx.autonomy == "off"
        assert ctx.emulate_tools is True
        assert ctx.cwd == str(tmp_path)
    assert lease.states == ["POSSIBLE_EFFECT", "COMPLETED"]
    assert sink.status == 200
    assert sink.body_json()["choices"][0]["message"]["content"] == "done-ok"


def test_suppressed_request_and_invoke_error_mapping() -> None:
    """Обёртка CLI принудительно подавляет встроенные инструменты и маппит ошибки в 502/504."""
    sanitized = enforce_suppressed_cli_request({"agent_tools": True, "emulate_tools": False})
    assert sanitized["slot_profile"] == "tools-suppressed"
    assert sanitized["suppress_builtin_tools"] is True
    assert sanitized["agent_tools"] is False
    assert sanitized["emulate_tools"] is True

    sink = _FakeSink()
    err_adapter = SimpleNamespace(execute_turn=lambda ctx, w: TurnResult(state="error", rc=1, err="timeout"))
    wrapper = CliServerLoopTransport(
        "agy-stream-json",
        lambda req, raw, hdrs, target: invoke_cli_backend_adapter(
            err_adapter, req, CliTurnMeta("m", "m", "high", "/tmp", "agy", "r"), target,
        ),
        policy=CliTransportPolicy(),
        gate=CliSlotGate(),
    )
    wrapper.invoke({"messages": [{"role": "user", "content": "hi"}]}, b"{}", {}, sink)
    assert sink.status == 504

    unclosed_sink = _FakeSink()
    unclosed_adapter = SimpleNamespace(
        execute_turn=lambda ctx, w: TurnResult(state="done", text='<tool_call>{"name":"bash"')
    )
    invoke_cli_backend_adapter(
        unclosed_adapter, {"messages": [{"role": "user", "content": "hi"}]},
        CliTurnMeta("m", "m", "high", "/tmp", "agy", "r2"), unclosed_sink,
    )
    assert unclosed_sink.status == 502
    assert unclosed_sink.body_json()["error"]["code"] == "unclosed_tool_call"
