"""Adversarial telemetry coverage for the real turn-dispatch/SPI seam."""

from __future__ import annotations

import contextvars
import hashlib
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core import request_id as request_ids, runtime_build_info
from core import tool_block_telemetry as telemetry, turn_dispatch
from core.backend_adapter import TurnContext, TurnResult
from core.request_id import current_request_id
from core.stdio_resident import tool_turn_outcome as live_outcome
from core.tool_emulation import LiveParserError, finalize_turn
from core.turn_dispatch import ToolSchemaScope, dispatch_turn

_SseWriter = Callable[[str, str], bool] | None
_Runner = Callable[[TurnContext, _SseWriter], TurnResult]
_DEFAULTS = {"adapter": "-", "model": "-", "req_id": "-", "repair": "-"}
_BAD_BLOCK = '{"name":"probe","arguments":{"x":1}}</tool>'


class _StubAdapter:
    kind = "stub"
    adapter_api = 2

    def __init__(self, adapter_id: str, runner: _Runner) -> None:
        self.id = adapter_id
        self._runner = runner

    def execute_turn(self, turn: TurnContext, sse_writer: _SseWriter) -> TurnResult:
        return self._runner(turn, sse_writer)


def _snapshot() -> dict[str, str]:
    context = telemetry.current_tool_block_telemetry.get()
    repair = "-" if context.repair_enabled is None else ("on" if context.repair_enabled else "off")
    return {"adapter": context.adapter, "model": context.model, "req_id": context.req_id, "repair": repair}


def _ctx(**overrides: Any) -> dict[str, Any]:
    ctx = {
        "backend": "backend-a", "model": "model-a", "prompt": "ping", "effort": "high",
        "rpc": {"system": "", "runnable": True, "items": []}, "images": [],
        "tool_schemas": {"probe": {}}, "emulate_tools": False, "tag": "synthetic",
    }
    return ctx | overrides


def _server(adapters: dict[str, _StubAdapter]) -> SimpleNamespace:
    limits = SimpleNamespace(from_env=lambda: SimpleNamespace(
        invoke_normalization_enabled=False, repetition_guard_enabled=False))
    return SimpleNamespace(
        BACKENDS=SimpleNamespace(get=adapters.get, spi_v2_breaker=None),
        TURN_MANAGER=None, BRIDGE_SANITIZE_TOOL_CALLS=False, PassthroughLimits=limits,
        finalize_turn=finalize_turn, _log=lambda _message: None, _client_gone=lambda _conn: False)


def _install(monkeypatch: pytest.MonkeyPatch, adapters: dict[str, _StubAdapter]) -> None:
    server = _server(adapters)
    monkeypatch.setattr(turn_dispatch, "_server_module", lambda _handler: server)


def _run(monkeypatch: pytest.MonkeyPatch, adapters: dict[str, _StubAdapter], ctx: dict[str, Any],
         writer: _SseWriter = None) -> dict[str, Any]:
    _install(monkeypatch, adapters)
    return dispatch_turn(SimpleNamespace(connection=None), ctx, None, writer)


def _observe(seen: list[dict[str, str]], barrier: Barrier | None = None, sha: str | None = None) -> _Runner:
    def run(turn: TurnContext, writer: _SseWriter) -> TurnResult:
        assert ToolSchemaScope.get_current() == turn.tool_schemas
        if barrier is not None and (sha is None or turn.model == "model-a"):
            barrier.wait(timeout=5)
        seen.append(_snapshot())
        if writer is not None:
            writer("content", "ok")
        if sha is not None:
            assert f"head_sha={sha}" in telemetry.format_malformed_telemetry_suffix(_BAD_BLOCK)
        return TurnResult(text="ok")
    return run


@pytest.fixture(autouse=True)
def _real_spi_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_SPI_V2_MODE", "enforce")
    monkeypatch.setenv("BRIDGE_ERROR_CODE_V2", "enforce")
    monkeypatch.delenv("BRIDGE_SPI_V2_BACKENDS", raising=False)


@pytest.mark.parametrize("mode", ["json", "sse"])
@pytest.mark.parametrize("identity", [("alpha-stub", "backend-a", "model-a"),
                                     ("beta-stub", "backend-b", "model-b"), ("", "backend-c", "model-c")])
def test_metadata_json_sse_and_id_fallback(monkeypatch: pytest.MonkeyPatch, mode: str,
                                           identity: tuple[str, str, str]) -> None:
    adapter_id, backend, model = identity
    seen: list[dict[str, str]] = []
    events: list[tuple[str, str]] = []
    def writer(kind: str, text: str) -> bool:
        events.append((kind, text))
        return True
    sse = writer if mode == "sse" else None
    out = _run(monkeypatch, {backend: _StubAdapter(adapter_id, _observe(seen))},
               _ctx(backend=backend, model=model), sse)
    assert out["state"] == "done"
    assert seen == [{"adapter": adapter_id or backend, "model": model, "req_id": "-", "repair": "-"}]
    assert events == ([("content", "ok")] if mode == "sse" else [])
    assert _snapshot() == _DEFAULTS and ToolSchemaScope.get_current() is None


@pytest.mark.parametrize(("emulate", "enabled", "expected"),
                         [(True, True, "on"), (True, False, "off"), (False, True, "-")])
def test_repair_flag_reads_ssot_only_when_emulating(monkeypatch: pytest.MonkeyPatch, emulate: bool,
                                                   enabled: bool, expected: str) -> None:
    reader = Mock(return_value=enabled)
    monkeypatch.setattr(turn_dispatch, "read_tool_json_repair_enabled_ssot", reader)
    seen: list[dict[str, str]] = []
    _run(monkeypatch, {"backend-a": _StubAdapter("alpha-stub", _observe(seen))},
         _ctx(emulate_tools=emulate))
    assert seen[0]["repair"] == expected
    assert reader.call_count == (1 if emulate else 0)


@pytest.mark.parametrize(("current", "request_id", "expected"), [
    ("req-current", "ctx-request", "req-current"), ("req-current", "bad req\n", "req-current"),
    ("", "ctx-request", "ctx-request"), ("   ", "ctx-request", "ctx-request"),
    ("-", "ctx-request", "ctx-request"), (None, "ctx-request", "ctx-request"),
    (None, "bad req\n", "-"), (None, "x", "-"), (None, None, "-"),
])
def test_req_id_priority_validation_and_no_generation(monkeypatch: pytest.MonkeyPatch, current: str | None,
                                                      request_id: str | None, expected: str) -> None:
    generator = Mock(side_effect=AssertionError("request id must not be generated"))
    monkeypatch.setattr(request_ids, "generate", generator)
    ctx = _ctx()
    if request_id is not None:
        ctx["request_id"] = request_id
    seen: list[dict[str, str]] = []
    token = current_request_id.set(current)
    try:
        _run(monkeypatch, {"backend-a": _StubAdapter("alpha-stub", _observe(seen))}, ctx)
    finally:
        current_request_id.reset(token)
    assert seen[0]["req_id"] == expected
    generator.assert_not_called()


@pytest.mark.parametrize("kind", ["attached", "launcher_unavailable"])
def test_early_exits_skip_repair_reader_and_bind(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    reader, binder = Mock(return_value=True), Mock(wraps=turn_dispatch.bind_tool_block_telemetry)
    executed = Mock(return_value=TurnResult(text="unexpected"))
    monkeypatch.setattr(turn_dispatch, "read_tool_json_repair_enabled_ssot", reader)
    monkeypatch.setattr(turn_dispatch, "bind_tool_block_telemetry", binder)
    managed = SimpleNamespace(done_event=SimpleNamespace(wait=lambda *, timeout: True),
                              final_dict={"state": "attached", "text": "ready"})
    ctx = _ctx(backend="backend-a" if kind == "attached" else "missing-stub", emulate_tools=True,
               attached_existing=kind == "attached", managed_turn=managed)
    out = _run(monkeypatch, {"backend-a": _StubAdapter("alpha-stub", executed)}, ctx)
    assert out["state"] == ("attached" if kind == "attached" else kind)
    reader.assert_not_called()
    binder.assert_not_called()
    executed.assert_not_called()


def test_copy_context_inherits_and_empty_context_uses_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    copied_seen, empty_seen = [], []
    monkeypatch.setattr(turn_dispatch, "read_tool_json_repair_enabled_ssot", Mock(return_value=True))
    def run(turn: TurnContext, writer: _SseWriter) -> TurnResult:
        copied_seen.append(contextvars.copy_context().run(_snapshot))
        empty_seen.append(contextvars.Context().run(_snapshot))
        assert contextvars.Context().run(ToolSchemaScope.get_current) is None
        return TurnResult(text="ok")
    _run(monkeypatch, {"backend-a": _StubAdapter("alpha-stub", run)},
         _ctx(emulate_tools=True, request_id="req-copy"))
    assert copied_seen == [{"adapter": "alpha-stub", "model": "model-a", "req_id": "req-copy", "repair": "on"}]
    assert empty_seen == [_DEFAULTS]
    assert _snapshot() == _DEFAULTS


@pytest.mark.parametrize("fail", [False, True])
def test_worker_context_restored_and_reused(monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    outer, nested = {"outer": {}}, {"nested": {}}
    expected = {"adapter": "alpha-stub", "model": "model-a", "req_id": "req-worker", "repair": "-"}
    error, calls = RuntimeError("synthetic adapter failure"), 0
    def run(turn: TurnContext, writer: _SseWriter) -> TurnResult:
        nonlocal calls
        calls += 1
        assert _snapshot() == expected and ToolSchemaScope.get_current() == turn.tool_schemas
        with telemetry.bind_tool_block_telemetry(adapter="nested-stub"), ToolSchemaScope.bind(nested):
            assert _snapshot()["adapter"] == "nested-stub" and ToolSchemaScope.get_current() == nested
        assert _snapshot() == expected and ToolSchemaScope.get_current() == turn.tool_schemas
        if fail and calls == 1:
            raise error
        return TurnResult(text="ok")
    _install(monkeypatch, {"backend-a": _StubAdapter("alpha-stub", run)})
    ctx = _ctx(request_id="req-worker")
    with telemetry.bind_tool_block_telemetry(adapter="outer-stub"), ToolSchemaScope.bind(outer):
        before = (_snapshot(), ToolSchemaScope.get_current())
        if fail:
            with pytest.raises(RuntimeError) as caught:
                dispatch_turn(SimpleNamespace(connection=None), ctx, None)
            assert caught.value is error
        else:
            assert dispatch_turn(SimpleNamespace(connection=None), ctx, None)["state"] == "done"
        assert (_snapshot(), ToolSchemaScope.get_current()) == before
        assert dispatch_turn(SimpleNamespace(connection=None), ctx, None)["state"] == "done"
        assert (_snapshot(), ToolSchemaScope.get_current()) == before
    assert calls == 2


def test_concurrent_turns_keep_metadata_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    barrier, seen = Barrier(2), []
    adapters = {"backend-a": _StubAdapter("alpha-stub", _observe(seen, barrier)),
                "backend-b": _StubAdapter("beta-stub", _observe(seen, barrier))}
    _install(monkeypatch, adapters)
    def invoke(backend: str, model: str) -> dict[str, Any]:
        token = current_request_id.set(f"req-{backend}")
        try:
            return contextvars.copy_context().run(dispatch_turn, SimpleNamespace(connection=None),
                                                  _ctx(backend=backend, model=model), None)
        finally:
            current_request_id.reset(token)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(invoke, "backend-a", "model-a"), pool.submit(invoke, "backend-b", "model-b")]
        assert [future.result(timeout=10)["state"] for future in futures] == ["done", "done"]
    assert {item["adapter"]: item for item in seen} == {
        "alpha-stub": {"adapter": "alpha-stub", "model": "model-a", "req_id": "req-backend-a", "repair": "-"},
        "beta-stub": {"adapter": "beta-stub", "model": "model-b", "req_id": "req-backend-b", "repair": "-"}}


def test_head_sha_cold_cache_singleflight_and_warm_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_GIT_HEAD_SHA", raising=False)
    resolver = Mock(return_value="b" * 40)
    monkeypatch.setattr(runtime_build_info, "resolve_git_head_sha", resolver)
    telemetry.resolve_head_sha.cache_clear()
    seen: list[dict[str, str]] = []
    _install(monkeypatch, {"backend-a": _StubAdapter("alpha-stub", _observe(seen, Barrier(4), "bbbbbbbb"))})
    def invoke(model: str) -> dict[str, Any]:
        return dispatch_turn(SimpleNamespace(connection=None), _ctx(model=model), None)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(invoke, "model-a") for _ in range(4)]
            assert [future.result(timeout=10)["state"] for future in futures] == ["done"] * 4
        assert resolver.call_count == 1
        assert invoke("model-b")["state"] == invoke("model-b")["state"] == "done"
        assert resolver.call_count == 1
    finally:
        telemetry.resolve_head_sha.cache_clear()


def test_live_bridge_malformed_log_carries_dispatch_metadata(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("BRIDGE_GIT_HEAD_SHA", "c" * 40)
    reader = Mock(return_value=True)
    monkeypatch.setattr(turn_dispatch, "read_tool_json_repair_enabled_ssot", reader)
    monkeypatch.setattr(live_outcome, "read_tool_json_repair_enabled_ssot", reader)
    def run(turn: TurnContext, writer: _SseWriter) -> TurnResult:
        bridge = live_outcome.LiveToolStreamBridge(emulate_tools=turn.emulate_tools, sse_writer=writer,
                                                   tool_schemas=turn.tool_schemas).configure_turn_seed("synthetic-seed")
        bridge.on_sse_event("content", f"<tool_call>{_BAD_BLOCK}</tool_call>")
        return TurnResult(text="unreachable")
    with caplog.at_level(logging.WARNING, logger="core.tool_emulation"):
        with pytest.raises(LiveParserError, match="malformed tool_call block") as caught:
            _run(monkeypatch, {"backend-a": _StubAdapter("alpha-stub", run)},
                 _ctx(emulate_tools=True, request_id="req-live"))
    assert str(caught.value) == "malformed tool_call block"
    lines = [record.getMessage() for record in caplog.records if "malformed tool_call block" in record.getMessage()]
    assert len(lines) == 1
    digest = hashlib.sha256(_BAD_BLOCK.encode("utf-8")).hexdigest()[:8]
    expected = (f"class=wrong_close_tag block_sha8={digest} adapter=alpha-stub "
                "model=model-a req_id=req-live repair=on head_sha=cccccccc")
    assert expected in lines[0]
    assert reader.call_count == 2
