"""W17 regressions for AGY flag wiring and post-call recovery on the live path."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest

from adapters.agy_config import AgyConfigResolver
from adapters.agy_live_bridge import (
    build_agy_live_bridge,
    get_default_flag_store,
    reset_default_flag_store,
)
from adapters.agy_runtime import AgyRuntime, _TurnStream
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_resume import ResumeAttempt, ResumeRequest
from core import tool_json_repair_policy
from core.backend_adapter import ToolCall, ToolFunction, TurnContext, TurnResult, Usage
from core.stdio_resident import tool_turn_outcome
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.tool_emulation import LiveParserError
from core.tool_post_call_policy import EchoPolicyMode, PostCallPolicy


_ACTIVE_POLICY = PostCallPolicy(
    json_repair_enabled=True,
    cutoff_enabled=True,
    tail_scan_enabled=True,
    envelope_normalization_enabled=True,
    envelope_conflict_guard_enabled=False,
    echo_dedup_mode=EchoPolicyMode.ACTIVE,
)
_OPPOSITE_POLICY = PostCallPolicy(
    json_repair_enabled=False,
    cutoff_enabled=False,
    tail_scan_enabled=False,
    envelope_normalization_enabled=False,
    envelope_conflict_guard_enabled=True,
    echo_dedup_mode=EchoPolicyMode.SHADOW,
)


@pytest.fixture(autouse=True)
def isolate_default_flag_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    reset_default_flag_store()
    monkeypatch.delenv("AGY_FLAG_CACHE_TTL_S", raising=False)
    monkeypatch.delenv("AGY_DYNAMIC_CONFIG_MAX_BYTES", raising=False)
    monkeypatch.delenv("BRIDGE_AGY_REPEATABLE_TOOL_NAMES", raising=False)
    try:
        yield
    finally:
        reset_default_flag_store()


def _write_config(path: Path, policy: PostCallPolicy, *, cap_cutoff: bool) -> None:
    flags = {
        "BRIDGE_TOOL_JSON_REPAIR_ENABLED": policy.json_repair_enabled,
        "BRIDGE_POST_CALL_CUTOFF_ENABLED": policy.cutoff_enabled,
        "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED": cap_cutoff,
        "BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED": policy.tail_scan_enabled,
        "BRIDGE_AGY_ENVELOPE_NORMALIZATION_ENABLED": policy.envelope_normalization_enabled,
        "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED": policy.envelope_conflict_guard_enabled,
        "BRIDGE_AGY_ECHO_DEDUP_MODE": policy.echo_dedup_mode.value,
    }
    _ = path.write_text(json.dumps(flags), encoding="utf-8")


def _set_config_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    agy: PostCallPolicy,
    hub: PostCallPolicy,
) -> None:
    agy_path, hub_path = tmp_path / "agy.json", tmp_path / "hub.json"
    # Give the call-count cap a different value from the post-call cutoff.
    _write_config(agy_path, agy, cap_cutoff=not agy.cutoff_enabled)
    _write_config(hub_path, hub, cap_cutoff=not hub.cutoff_enabled)
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(agy_path))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(hub_path))


def _turn_stream() -> _TurnStream:
    ctx = TurnContext(model="test-model", effort="", prompt="Use tools", emulate_tools=True)
    return _TurnStream(ctx, writer=None)


def _parser_policy(bridge: LiveToolStreamBridge | None) -> PostCallPolicy:
    assert bridge is not None
    normalizer = bridge._normalizer
    assert normalizer is not None
    return normalizer._post_call_policy


@pytest.mark.parametrize("agy,hub", [
    pytest.param(_ACTIVE_POLICY, _OPPOSITE_POLICY, id="agy-active"),
    pytest.param(_OPPOSITE_POLICY, _ACTIVE_POLICY, id="hub-active"),
])
def test_live_paths_use_agy_policy_without_legacy_repair_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agy: PostCallPolicy, hub: PostCallPolicy,
) -> None:
    _set_config_pair(tmp_path, monkeypatch, agy=agy, hub=hub)
    legacy_reader = Mock(side_effect=AssertionError("AGY live path called the hub repair reader"))
    # The resident bridge binds the function at import time.
    monkeypatch.setattr(tool_json_repair_policy, "read_tool_json_repair_enabled_ssot", legacy_reader)
    monkeypatch.setattr(tool_turn_outcome, "read_tool_json_repair_enabled_ssot", legacy_reader)

    bridge = build_agy_live_bridge(emulate_tools=True, sse_writer=None)
    assert _parser_policy(bridge) == agy
    assert _parser_policy(_turn_stream()._bridge) == agy
    assert get_default_flag_store().current().cap_cutoff_enabled is (not agy.cutoff_enabled)
    legacy_reader.assert_not_called()


def test_reset_default_flag_store_stops_worker_and_loads_fresh_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_config_pair(tmp_path, monkeypatch, agy=_ACTIVE_POLICY, hub=_OPPOSITE_POLICY)
    first_store = get_default_flag_store()
    assert get_default_flag_store() is first_store
    worker = first_store._thread
    assert worker is not None and worker.is_alive()
    assert _parser_policy(build_agy_live_bridge(emulate_tools=True, sse_writer=None)) == _ACTIVE_POLICY

    reset_default_flag_store()
    assert not worker.is_alive()

    _set_config_pair(tmp_path, monkeypatch, agy=_OPPOSITE_POLICY, hub=_ACTIVE_POLICY)
    assert get_default_flag_store() is not first_store
    assert _parser_policy(build_agy_live_bridge(emulate_tools=True, sse_writer=None)) == _OPPOSITE_POLICY


@pytest.mark.parametrize("tail_scan", [False, True], ids=["refuse", "recover"])
def test_turn_stream_second_call_after_orphan_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail_scan: bool,
) -> None:
    agy = replace(_ACTIVE_POLICY, tail_scan_enabled=tail_scan)
    hub = replace(_OPPOSITE_POLICY, tail_scan_enabled=not tail_scan)
    _set_config_pair(tmp_path, monkeypatch, agy=agy, hub=hub)
    stream = _turn_stream()
    first = '<tool_call>{"name":"read_file","arguments":{"path":"a.py"}}</tool_call>'
    second = '<tool_call>{"name":"write_file","arguments":{"path":"b.py"}}</tool_call>'

    stream.delta("content", first)
    stream.delta("content", "ok </tool_call> tail ")
    if not tail_scan:
        with pytest.raises(LiveParserError, match="unexpected service tag: tool_call"):
            stream.delta("content", second)
            _ = stream.result()
        return

    stream.delta("content", second)
    result = stream.result()
    assert result.text == ""
    assert [(call.function.name, json.loads(call.function.arguments)) for call in result.tool_calls] == [
        ("read_file", {"path": "a.py"}),
        ("write_file", {"path": "b.py"}),
    ]


@dataclass(frozen=True)
class _ResumeIdentity:
    scoped_session_id: str
    ephemeral: bool = False


class _FakeProc:
    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0


def _write_resume_config(
    path: Path, *, dedup: str, exact: str, repeatable_tool_names: list[str] | None = None,
) -> None:
    payload: dict[str, object] = {
        "BRIDGE_AGY_CONVERSATION_RESUME_ENABLED": True,
        "BRIDGE_AGY_ECHO_DEDUP_MODE": dedup,
        "BRIDGE_AGY_EXACT_TOOL_RESULT_MODE": exact,
    }
    if repeatable_tool_names is not None:
        payload["BRIDGE_AGY_REPEATABLE_TOOL_NAMES"] = repeatable_tool_names
    _ = path.write_text(json.dumps(payload), encoding="utf-8")


def _resume_ctx(prompt: str, ident: _ResumeIdentity) -> TurnContext:
    return TurnContext(
        model="gemini-test", effort="high", prompt=prompt, emulate_tools=True,
        resident_identity=cast("Any", ident), owner_hash="owner", conversation_ephemeral=False,
    )


def _seed_and_run_resume(
    runtime: AgyRuntime, ident: _ResumeIdentity, *, dup: bool, tail: str,
) -> ResumeAttempt:
    prompt1 = "user start"
    args = json.dumps({"path": "a.py"})
    calls = [ToolCall(index=0, id="tc-1", function=ToolFunction(name="read_file", arguments=args))]
    if dup:
        calls.append(ToolCall(index=1, id="tc-2", function=ToolFunction(name="read_file", arguments=args)))

    def seed(attempt: ResumeAttempt) -> TurnResult:
        lines = (
            '{"type":"assistant","conversation_id":"cid-wiring-01","delta":"ok"}',
            '{"type":"result","conversation_id":"cid-wiring-01"}',
        )
        _ = list(attempt.guard.wrap(iter(lines)))
        result = TurnResult(state="done", rc=0, text="ok", tool_calls=tuple(calls), usage=Usage(input_tokens=10))
        return attempt.settle(cast("Any", _FakeProc()), result)

    _ = runtime._resume.run(ResumeRequest(_resume_ctx(prompt1, ident), prompt1, "repo", False), seed)
    prompt2 = f"{prompt1}\n\n{tail}"
    captured: list[ResumeAttempt] = []

    def follow(attempt: ResumeAttempt) -> TurnResult:
        captured.append(attempt)
        return TurnResult(state="done", rc=0, text="ok2", usage=Usage(input_tokens=20))

    _ = runtime._resume.run(ResumeRequest(_resume_ctx(prompt2, ident), prompt2, "repo", False), follow)
    assert len(captured) == 1
    return captured[0]


def _assert_exact_modes(runtime: AgyRuntime, agy_path: Path, tc1: str) -> None:
    store = get_default_flag_store()
    tail = f"[assistant]\nok\n<tool_call>{tc1}</tool_call>\n\n[user]\nnext"
    for mode, want_resume, want_reason, want_mismatch in (
        ("off", True, "resumed", False),
        ("shadow", True, "resumed", True),
        ("active", False, "echo_mismatch", True),
    ):
        _write_resume_config(agy_path, dedup="off", exact=mode)
        _ = store.refresh()
        attempt = _seed_and_run_resume(runtime, _ResumeIdentity(f"exact-{mode}"), dup=False, tail=tail)
        assert (attempt.is_resume, attempt._reason, attempt._meta.exact_result_mismatch) == (
            want_resume, want_reason, want_mismatch,
        )


def _assert_dedup_modes(runtime: AgyRuntime, agy_path: Path, tc1: str) -> None:
    store = get_default_flag_store()
    tail = f"[assistant]\nok\n<tool_call>{tc1}</tool_call>\n\n[tool result tc-1]\ndone\n\n[user]\nnext"
    for case, mode, names, expected in (
        ("off", "off", ["read_file"], (False, "echo_mismatch", False, 0)),
        ("shadow", "shadow", ["read_file"], (False, "echo_mismatch", True, 1)),
        ("active", "active", ["read_file"], (True, "resumed", True, 1)),
        ("missing", "active", None, (False, "echo_mismatch", False, 0)),
        ("empty", "active", [], (False, "echo_mismatch", False, 0)),
    ):
        _write_resume_config(agy_path, dedup=mode, exact="active", repeatable_tool_names=names)
        _ = store.refresh()
        attempt = _seed_and_run_resume(runtime, _ResumeIdentity(f"dedup-{case}"), dup=True, tail=tail)
        outcome = (attempt.is_resume, attempt._reason, attempt._meta.dedup_candidate, attempt._meta.dropped)
        assert outcome == expected, case


def test_default_agy_runtime_wires_flag_store_and_refreshes_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agy_path = tmp_path / "agy.json"
    _write_resume_config(agy_path, dedup="off", exact="off")
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(agy_path))
    monkeypatch.setenv("AGY_FLAG_CACHE_TTL_S", "60")
    state = AgyAdapterState("w-c2-a", tmp_path / "ns")
    resolver = AgyConfigResolver(tmp_path, env={"AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(agy_path)})
    runtime = AgyRuntime(state, resolver)
    try:
        store = get_default_flag_store()
        assert runtime._resume._flag_store is store
        assert runtime._resume._owns_flag_store is False
        tc1 = json.dumps({"id": "tc-1", "name": "read_file", "arguments": {"path": "a.py"}})
        _assert_exact_modes(runtime, agy_path, tc1)
        _assert_dedup_modes(runtime, agy_path, tc1)
        runtime.shutdown()
        assert store._thread is not None and store._thread.is_alive()
    finally:
        runtime.shutdown()
        reset_default_flag_store()
