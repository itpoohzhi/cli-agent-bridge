"""Тесты на устранение 503 route_unavailable для multimodal и настройку канала маркеров инструментов."""

import os
import sys
from pathlib import Path
root = str(Path(__file__).resolve().parents[1])
if root not in sys.path:
    sys.path.insert(0, root)
agy_path = str(Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge")
if agy_path not in sys.path:
    sys.path.insert(0, agy_path)

import pytest
from core.model_modalities import MULTIMODAL_MODELS, supports_images, model_modalities
from core.route_eligibility import EligibilityFacts, EligibilityRequest, RouteSpec, route_eligible
from agy_runtime.sse_stream_helpers import SseStreamSession


def test_multimodal_models_contains_gemini_3_8_flash():
    assert "gemini-3.8-flash" in MULTIMODAL_MODELS
    assert supports_images(model_id="gemini-3.8-flash") is True
    assert supports_images(model_id="gemini-3.8-flash-agy") is True
    assert supports_images(model_id="gemini-4-carbon") is True
    assert supports_images(model_id="gemini-4-carbon-agy") is True
    assert supports_images(model_id="gpt-6.1-sol") is True
    assert supports_images(model_entry={"input": ["text", "image"]}, model_id="custom-model") is True
    assert supports_images(model_entry={"input": ["text", "tools"]}, model_id="unknown-text-model") is False
    assert model_modalities(model_id="gemini-3.8-flash") == ["text", "image"]
    assert model_modalities(model_id="unknown-text-model") == ["text"]


def test_multimodal_route_eligibility_with_images():
    route = RouteSpec("route-1", "agy", 100, 1)
    facts = EligibilityFacts(
        ready=True,
        circuit_open=False,
        blocked_models=(),
        probe_age_s=0.0,
        max_stale_age_s=0.0,
        env_drift_keys=(),
        supports_images=supports_images(model_id="gemini-3.8-flash"),
        backend_kind="agy",
    )
    req_with_images = EligibilityRequest(
        model_id="gemini-3.8-flash",
        effort=None,
        role_ids=(),
        excluded=frozenset(),
        requires_images=True,
    )
    assert route_eligible(route, facts, req_with_images) is True

    facts_no_images = EligibilityFacts(
        ready=True,
        circuit_open=False,
        blocked_models=(),
        probe_age_s=0.0,
        max_stale_age_s=0.0,
        env_drift_keys=(),
        supports_images=False,
        backend_kind="agy",
    )
    assert route_eligible(route, facts_no_images, req_with_images) is False


def test_tool_trace_channel_configuration(monkeypatch):
    import io

    class DummyHandler:
        def __init__(self):
            self.emitted = []
            self.wfile = io.BytesIO()
        def _emit(self, text):
            self.emitted.append(text)
            return True

    handler = DummyHandler()
    ctx = {
        "turn_id": "t1",
        "conversation_id": "c1",
        "model": "test-model",
    }
    hooks = (lambda name, default=True: True, None, None, None)
    monkeypatch.setenv("AGY_BRIDGE_TOOL_TRACE_CHANNEL", "content")
    session = SseStreamSession(handler=handler, ctx=ctx, hooks=hooks)

    emitted_texts = []
    emitted_reasonings = []
    session.on_text = lambda text: emitted_texts.append(text) or True
    session.on_reasoning = lambda text: emitted_reasonings.append(text) or True

    event = {"event": "tool_finish", "tool_name": "run_command", "status": "done"}
    ok = session.on_tool_trace(event)
    assert ok is True
    assert len(emitted_texts) == 1
    assert len(emitted_reasonings) == 0
    assert emitted_texts[0].startswith("\n\n[🔧 tool:")
    assert emitted_texts[0].endswith("]\n\n")

    # Now test default channel (reasoning)
    ctx_default = {
        "turn_id": "t1",
        "conversation_id": "c1",
        "model": "test-model",
    }
    monkeypatch.delenv("AGY_BRIDGE_TOOL_TRACE_CHANNEL", raising=False)
    session_default = SseStreamSession(handler=handler, ctx=ctx_default, hooks=hooks)
    emitted_texts.clear()
    emitted_reasonings.clear()
    session_default.on_text = lambda text: emitted_texts.append(text) or True
    session_default.on_reasoning = lambda text: emitted_reasonings.append(text) or True

    ok2 = session_default.on_tool_trace(event)
    assert ok2 is True
    assert len(emitted_texts) == 0
    assert len(emitted_reasonings) == 1
    assert "🔧 tool:" in emitted_reasonings[0]


def _bridge_modules(monkeypatch):
    import importlib
    import importlib.util
    import sys
    from pathlib import Path

    bridge_dir = Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge"
    monkeypatch.syspath_prepend(str(bridge_dir))
    server = sys.modules.get("agy_bridge_server_mod")
    if server is None:
        spec = importlib.util.spec_from_file_location(
            "agy_bridge_server_mod", bridge_dir / "server.py"
        )
        server = importlib.util.module_from_spec(spec)
        sys.modules["agy_bridge_server_mod"] = server
        spec.loader.exec_module(server)
    return (
        server,
        importlib.import_module("agy_runtime.midstream_resilience"),
        importlib.import_module("agy_runtime.sse_stream_helpers"),
        importlib.import_module("agy_runtime.tool_progress"),
    )


def _make_session(sh, flags, channel_fn=None):
    from unittest.mock import MagicMock

    ctx = {"turn_id": "t1", "conversation_id": "c1", "model": "test-model"}
    if channel_fn is not None:
        ctx["tool_trace_channel_fn"] = channel_fn
    hooks = (
        lambda name, default=False: flags.get(name, default),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )
    session = sh.SseStreamSession(handler=MagicMock(), ctx=ctx, hooks=hooks)
    out = {"content": [], "reasoning": []}
    session.on_text = lambda text: out["content"].append(text) or True
    session.on_reasoning = lambda text: out["reasoning"].append(text) or True
    return session, out


def _pump_events(mr, steps, emit_start):
    from queue import Queue
    from types import SimpleNamespace

    run = SimpleNamespace(q=Queue())
    state = mr.PumpToolState(lambda v: v if isinstance(v, int) else None)
    for step in steps:
        mr.capture_pump_tool_step(run, step, state, emit_start=emit_start)
    events = []
    while not run.q.empty():
        events.append(run.q.get_nowait())
    return state, events


def _assert_both_channels(sh, start_ev, done_ev):
    flags = {"emit_tool_trace": True, "emit_tool_start_trace": True}
    for channel, other in (("content", "reasoning"), ("reasoning", "content")):
        session, out = _make_session(sh, flags, lambda c=channel: c)
        assert session.on_tool_trace(start_ev) is True
        assert session.on_tool_trace(done_ev) is True
        text = "".join(out[channel])
        assert "tool: schedule — start]" in text
        assert "tool: schedule — done]" in text
        assert out[other] == []
    session, out = _make_session(sh, {"emit_tool_trace": True})
    assert session.on_tool_trace(start_ev) is True
    assert out["content"] == [] and out["reasoning"] == []


def test_dynamic_config_tool_trace_channel_and_env_priority(tmp_path, monkeypatch):
    import json

    server, _mr, sh, _tp = _bridge_modules(monkeypatch)
    parse = server._parse_runtime_flags
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(json.dumps({"tool_trace_channel": "content"}), encoding="utf-8")
    flags = parse(cfg.read_text(encoding="utf-8"))

    def channel(value):
        return parse(json.dumps({"tool_trace_channel": value})).tool_trace_channel

    assert flags.tool_trace_channel == "content"
    assert parse(json.dumps({})).tool_trace_channel == "reasoning"
    assert channel(5) == "reasoning"
    assert channel("bogus") == "reasoning"
    assert channel(" CONTENT ") == "content"
    monkeypatch.delenv("AGY_BRIDGE_TOOL_TRACE_CHANNEL", raising=False)
    monkeypatch.setattr(server, "_runtime_snapshot", lambda: flags)
    assert server._tool_trace_channel() == "content"
    monkeypatch.setenv("AGY_BRIDGE_TOOL_TRACE_CHANNEL", "reasoning")
    assert server._tool_trace_channel() == "reasoning"
    monkeypatch.setenv("AGY_BRIDGE_TOOL_TRACE_CHANNEL", "bogus")
    assert server._tool_trace_channel() == "content"
    monkeypatch.setattr(server, "_runtime_snapshot", lambda: parse(json.dumps({})))
    assert server._tool_trace_channel() == "reasoning"
    monkeypatch.delenv("AGY_BRIDGE_TOOL_TRACE_CHANNEL", raising=False)
    monkeypatch.setattr(server, "_runtime_snapshot", lambda: flags)
    session, out = _make_session(
        sh, {"emit_tool_trace": True}, server._tool_trace_channel
    )
    assert session.on_tool_trace({"name": "schedule", "step_index": 1}) is True
    assert len(out["content"]) == 1 and out["reasoning"] == []


def test_emit_tool_start_trace_default_off_and_opt_in_dedup(monkeypatch):
    import json
    from types import SimpleNamespace

    server, mr, sh, tp = _bridge_modules(monkeypatch)
    assert server._parse_runtime_flags(json.dumps({})).emit_tool_start_trace is False
    fake = SimpleNamespace(on_record=lambda *a, **k: None)
    monkeypatch.setattr(mr, "_collector", lambda run: fake)
    running = {
        "step_type": "tool",
        "state": "RUNNING",
        "tool_name": "schedule",
        "step_index": 7,
    }
    done = dict(running, state="DONE")
    _, off_events = _pump_events(mr, [running, running, done], False)
    assert off_events == []
    state, events = _pump_events(mr, [running, running, done], True)
    assert len(events) == 1 and events[0][0] == "tool_trace"
    start_ev, done_ev = events[0][1], state.trace(done)
    assert start_ev["phase"] == "start" and "phase" not in done_ev
    progress = tp._ToolProgress("t1", "c1")
    assert progress.marker(start_ev) == "\n[🔧 tool: schedule — start]\n"
    assert progress.marker(start_ev) is None
    assert progress.marker(done_ev) == "\n[🔧 tool: schedule — done]\n"
    _assert_both_channels(sh, start_ev, done_ev)


def test_parse_runtime_flags_rejects_non_bool_emit_tool_start_trace(monkeypatch):
    import json

    server, *_ = _bridge_modules(monkeypatch)
    with pytest.raises(ValueError):
        server._parse_runtime_flags(json.dumps({"emit_tool_start_trace": "yes"}))
    ok = server._parse_runtime_flags(json.dumps({"emit_tool_start_trace": True}))
    assert ok.emit_tool_start_trace is True


def _trace_sent_channels(monkeypatch, env, attr=None, cfg=None, fn=None):
    _server, _mr, sh, _tp = _bridge_modules(monkeypatch)
    if env is None:
        monkeypatch.delenv("AGY_BRIDGE_TOOL_TRACE_CHANNEL", raising=False)
    else:
        monkeypatch.setenv("AGY_BRIDGE_TOOL_TRACE_CHANNEL", env)
    session, out = _make_session(
        sh,
        {"emit_tool_trace": True},
        channel_fn=(lambda: fn) if fn else None,
    )
    if attr is not None:
        session.tool_trace_channel = attr
    if cfg is not None:
        session.config = {"tool_trace_channel": cfg}
    assert session.on_tool_trace({"name": "schedule", "step_index": 1}) is True
    return ["content" for _ in out["content"]] + ["reasoning" for _ in out["reasoning"]]


@pytest.mark.parametrize(
    ("env", "stale", "expected"),
    [
        ("content", "reasoning", "content"),
        ("reasoning", "content", "reasoning"),
        (" CONTENT ", "reasoning", "content"),
    ],
)
def test_tool_trace_env_channel_has_priority_over_session_and_config(
    monkeypatch, env, stale, expected
):
    sent = _trace_sent_channels(monkeypatch, env, attr=stale, cfg=stale, fn=stale)
    assert sent == [expected]


@pytest.mark.parametrize("env", ["bogus", ""])
def test_tool_trace_invalid_env_does_not_override_fallback(monkeypatch, env):
    assert _trace_sent_channels(monkeypatch, env, attr="content", cfg="reasoning") == ["content"]
    assert _trace_sent_channels(monkeypatch, env, cfg="content", fn="reasoning") == ["content"]
    assert _trace_sent_channels(monkeypatch, env) == ["reasoning"]


def test_tool_trace_fallback_order_without_env(monkeypatch):
    assert _trace_sent_channels(
        monkeypatch, None, attr="content", cfg="reasoning", fn="reasoning"
    ) == ["content"]
    assert _trace_sent_channels(
        monkeypatch, None, cfg="content", fn="reasoning"
    ) == ["content"]
    assert _trace_sent_channels(monkeypatch, None, fn="content") == ["content"]
    assert _trace_sent_channels(monkeypatch, None) == ["reasoning"]
