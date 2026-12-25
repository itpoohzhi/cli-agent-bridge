from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.agy_adapter import AgyBackendAdapter
from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_resume_guard import ResumeCidMismatch
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_resume import AgyTurnResume, ResumeAttempt, ResumeRequest
from core.agy_conversation_store import AgyConversationStore
from core.backend_adapter import TurnContext, TurnResult, Usage
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES, LosslessLimits
from core.resident_identity import ResidentRequestError


@dataclass(frozen=True)
class _Identity:
    scoped_session_id: str
    ephemeral: bool = False


class _FakeProc:
    def __init__(self, code: int = 0, raises: Exception | None = None) -> None:
        self.code = code
        self.raises = raises
        self.wait_calls: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        if self.raises is not None:
            raise self.raises
        return self.code


@dataclass
class _Guard:
    cid: str = "cid-1"
    ended_on_result: bool = True
    tainted: bool = False


def _fake_ctx(prompt: str, *, identity: _Identity | None = None, **options: Any) -> TurnContext:
    return TurnContext(
        model="m",
        effort="e",
        prompt=prompt,
        images=cast("Any", options.pop("images", ())),
        emulate_tools=options.pop("emulate", True),
        resident_identity=cast("Any", identity),
        owner_hash="owner",
        conversation_id=options.pop("raw_cid", ""),
        conversation_ephemeral=options.pop("ephemeral", False),
        **options,
    )


def _fake_result(*, state: str = "done", rc: int = 0, err: str = "", input_tokens: int = 10, text: str = "echo") -> TurnResult:
    return TurnResult(state=state, rc=rc, text=text, usage=Usage(input_tokens=input_tokens), err=err)


def _req(ctx: TurnContext, prompt: str, *, zero: bool = False) -> ResumeRequest:
    return ResumeRequest(ctx=ctx, prompt=prompt, cwd="repo", is_zero_canon=zero)


def _arm(attempt: ResumeAttempt, cid: str) -> None:
    object.__setattr__(attempt, "guard", _Guard(cid=cid))


def _settle(attempt: ResumeAttempt, *, cid: str = "cid-1", proc: _FakeProc | None = None, result: TurnResult | None = None) -> TurnResult:
    _arm(attempt, cid)
    actual_proc = proc if proc is not None else _FakeProc()
    actual_result = result if result is not None else _fake_result()
    return attempt.settle(cast("Any", actual_proc), actual_result)


def _recording_execute(seen: list[tuple[bool, str, str]], *, cid: str = "cid-1", input_tokens: int = 10, proc: _FakeProc | None = None, result: TurnResult | None = None) -> Callable[[ResumeAttempt], TurnResult]:
    def execute(attempt: ResumeAttempt) -> TurnResult:
        seen.append((attempt.is_resume, attempt.ctx.conversation_id, attempt.prompt))
        actual = result if result is not None else _fake_result(input_tokens=input_tokens)
        return _settle(attempt, cid=cid, proc=proc, result=actual)
    return execute


def _make_adapter() -> AgyBackendAdapter:
    return AgyBackendAdapter()


def _failure_io(case: str) -> tuple[_FakeProc, TurnResult]:
    results = {"err": _fake_result(err="boom"), "rc": _fake_result(rc=1), "tool_calls": _fake_result(state="tool_calls"), "live_invalidated": _fake_result(state="live_invalidated"), "context_shrunk": _fake_result(input_tokens=50)}
    proc = _FakeProc()
    if case == "exit1":
        proc = _FakeProc(code=1)
    if case == "timeout":
        proc = _FakeProc(raises=subprocess.TimeoutExpired("agy", 2.0))
    return proc, results.get(case, _fake_result())


def test_coordinator_four_turns_resume_delta() -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    ident = _Identity("owner-1")
    seen: list[tuple[bool, str, str]] = []
    prompts = ["u0", "u0\n\n[assistant]\ne0\n\n[user]\nu1", "u0\n\n[assistant]\ne0\n\n[user]\nu1\n\n[assistant]\ne1\n\n[user]\nu2", "u0\n\n[assistant]\ne0\n\n[user]\nu1\n\n[assistant]\ne1\n\n[user]\nu2\n\n[assistant]\ne2\n\n[user]\nu3"]
    for i, prompt in enumerate(prompts):
        ctx = _fake_ctx(prompt, identity=ident)
        result = _fake_result(input_tokens=10 + i * 5, text=f"e{i}")
        resume.run(_req(ctx, prompt), _recording_execute(seen, result=result))
    assert [x[:2] for x in seen] == [(False, ""), (True, "cid-1"), (True, "cid-1"), (True, "cid-1")]
    assert [x[2] for x in seen] == ["u0", "\n\n[assistant]\ne0\n\n[user]\nu1", "\n\n[assistant]\ne1\n\n[user]\nu2", "\n\n[assistant]\ne2\n\n[user]\nu3"]


def test_identity_raw_cid_never_leaks_and_owners_isolated() -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    a, b = _Identity("scoped-a"), _Identity("scoped-b")
    seen: list[tuple[bool, str, str]] = []
    for ident, cid in ((a, "cid-a"), (b, "cid-b")):
        resume.run(_req(_fake_ctx("hello", identity=ident, raw_cid="raw-chat-id"), "hello"), _recording_execute(seen, cid=cid))
    for ident, cid in ((a, "cid-a"), (b, "cid-b")):
        resume.run(_req(_fake_ctx("hello\n\n[assistant]\necho\n\n[user]\nmore", identity=ident, raw_cid="raw-chat-id"), "hello\n\n[assistant]\necho\n\n[user]\nmore"), _recording_execute(seen, cid=cid))
    assert [x[:2] for x in seen] == [(False, ""), (False, ""), (True, "cid-a"), (True, "cid-b")]
    assert all("raw-chat-id" not in x[1] for x in seen) and store.size() == 2
    e_seen: list[tuple[bool, str, str]] = []
    ctx_e = _fake_ctx("hello more", identity=a, raw_cid="raw-chat-id", ephemeral=True)
    resume.run(_req(ctx_e, "hello more"), _recording_execute(e_seen, cid="cid-e"))
    e_ident = _Identity("scoped-a", ephemeral=True)
    ctx_e2 = _fake_ctx("hello more", identity=e_ident, raw_cid="raw-chat-id")
    resume.run(_req(ctx_e2, "hello more"), _recording_execute(e_seen, cid="cid-e"))
    assert [(x[0], x[1]) for x in e_seen] == [(False, ""), (False, "")]
    assert store.size() == 2
    adapter = _make_adapter()
    try:
        secret, mode, ephemeral = adapter.resident_identity_config()
        assert len(secret) == 32 and mode == "agy-stream-json" and ephemeral is False
    finally:
        adapter.shutdown()


def test_identity_flag_toggle_on_off_on_clears_and_rejects_stale_commit() -> None:
    store, on = AgyConversationStore(), {"v": True}
    resume = AgyTurnResume(store, enabled=lambda: on["v"])
    ident = _Identity("scoped-a")
    seen: list[tuple[bool, str, str]] = []
    resume.run(_req(_fake_ctx("hello", identity=ident), "hello"), _recording_execute(seen, cid="cid-1"))
    assert store.size() == 1
    def outer(attempt: ResumeAttempt) -> TurnResult:
        seen.append((attempt.is_resume, attempt.ctx.conversation_id, attempt.prompt))
        on["v"] = False
        resume.run(_req(_fake_ctx("hello", identity=ident), "hello"), _recording_execute([], cid="cid-off"))
        on["v"] = True
        return _settle(attempt, cid="cid-2")
    resume.run(_req(_fake_ctx("hello\n\n[assistant]\necho\n\n[user]\nworld", identity=ident), "hello\n\n[assistant]\necho\n\n[user]\nworld"), outer)
    assert store.size() == 0
    resume.run(_req(_fake_ctx("hello\n\n[assistant]\necho\n\n[user]\nworld", identity=ident), "hello\n\n[assistant]\necho\n\n[user]\nworld"), _recording_execute(seen, cid="cid-3"))
    assert [x[0] for x in seen] == [False, True, False]


def test_parallel_turns_get_distinct_cids() -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    ident = _Identity("scoped-a")
    seen: list[tuple[bool, str, str]] = []
    nested: list[tuple[bool, str, str]] = []
    resume.run(_req(_fake_ctx("hello", identity=ident), "hello"), _recording_execute(seen, cid="cid-1"))
    def outer(attempt: ResumeAttempt) -> TurnResult:
        seen.append((attempt.is_resume, attempt.ctx.conversation_id, attempt.prompt))
        resume.run(_req(_fake_ctx("hello\n\n[assistant]\necho\n\n[user]\nworld", identity=ident), "hello\n\n[assistant]\necho\n\n[user]\nworld"), _recording_execute(nested, cid="cid-2"))
        return _settle(attempt, cid="cid-1", result=_fake_result(rc=1))
    resume.run(_req(_fake_ctx("hello\n\n[assistant]\necho\n\n[user]\nworld", identity=ident), "hello\n\n[assistant]\necho\n\n[user]\nworld"), outer)
    assert [x[0] for x in seen] == [False, True] and [x[0] for x in nested] == [False]
    assert seen[1][1] == "cid-1" and nested[0][1] == ""


@pytest.mark.parametrize("case", ["err", "rc", "tool_calls", "live_invalidated", "exit1", "timeout", "context_shrunk", "enabled_off"])
def test_commit_rejected_on_failures(case: str) -> None:
    store, on = AgyConversationStore(), {"v": True}
    resume = AgyTurnResume(store, enabled=lambda: on["v"])
    ident = _Identity("scoped-a")
    if case == "context_shrunk":
        resume.run(_req(_fake_ctx("hello", identity=ident), "hello"), _recording_execute([], cid="cid-1", input_tokens=100))
        assert store.size() == 1
    proc, result = _failure_io(case)
    prompt = "hello\n\n[assistant]\necho\n\n[user]\nworld" if case == "context_shrunk" else "hello"
    def execute(attempt: ResumeAttempt) -> TurnResult:
        if case == "enabled_off":
            on["v"] = False
        return _settle(attempt, cid="cid-1", proc=proc, result=result)
    resume.run(_req(_fake_ctx(prompt, identity=ident), prompt), execute)
    assert store.size() == 0


@pytest.mark.parametrize("kind", ["zero", "emulate", "images"])
def test_bypass_zero_canon_and_emulate_tools_false_and_images(kind: str) -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    ident = _Identity("scoped-a")
    resume.run(_req(_fake_ctx("hello", identity=ident), "hello"), _recording_execute([], cid="cid-1"))
    assert store.size() == 1
    prompt = "hello echo world"
    zero = kind == "zero"
    ctx = _fake_ctx(prompt, identity=ident, emulate=kind != "emulate", images=("img",) if kind == "images" else ())
    seen: list[tuple[bool, str, str]] = []
    proc = _FakeProc()
    def execute(attempt: ResumeAttempt) -> TurnResult:
        seen.append((attempt.is_resume, attempt.ctx.conversation_id, attempt.prompt))
        return _settle(attempt, cid="cid-1", proc=proc)
    resume.run(_req(ctx, prompt, zero=zero), execute)
    assert seen == [(False, "", prompt)] and proc.wait_calls == [] and store.size() == 1


def test_cid_mismatch_triggers_single_replay() -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    ident = _Identity("scoped-a")
    resume.run(_req(_fake_ctx("hello", identity=ident), "hello"), _recording_execute([], cid="cid-1"))
    seen: list[tuple[bool, str, str]] = []
    calls = {"n": 0}
    def execute(attempt: ResumeAttempt) -> TurnResult:
        seen.append((attempt.is_resume, attempt.ctx.conversation_id, attempt.prompt))
        calls["n"] += 1
        if calls["n"] == 1:
            raise ResumeCidMismatch("mismatch")
        return _settle(attempt, cid="cid-2")
    resume.run(_req(_fake_ctx("hello\n\n[assistant]\necho\n\n[user]\nworld", identity=ident), "hello\n\n[assistant]\necho\n\n[user]\nworld"), execute)
    assert calls["n"] == 2 and [x[0] for x in seen] == [True, False]
    assert seen[1][1] == "" and seen[1][2] == "hello\n\n[assistant]\necho\n\n[user]\nworld"


def test_flag_off_preserves_immediate_sigterm_without_exit_grace() -> None:
    resume = AgyTurnResume(AgyConversationStore(), enabled=lambda: False, exit_grace_s=2.0)
    ident = _Identity("scoped-a")
    proc = _FakeProc()
    seen: list[tuple[bool, str, str]] = []
    def execute(attempt: ResumeAttempt) -> TurnResult:
        seen.append((attempt.is_resume, attempt.ctx.conversation_id, attempt.prompt))
        return _settle(attempt, cid="cid-1", proc=proc)
    resume.run(_req(_fake_ctx("hello", identity=ident), "hello"), execute)
    assert seen == [(False, "", "hello")] and proc.wait_calls == []


def test_runtime_flag_off_blocks_raw_cid_and_keeps_413(tmp_path: Path) -> None:
    seen: list[Any] = []

    def fake_spawn(argv: Any, **_: Any) -> Any:
        seen.append(argv)
        raise RuntimeError("spawned")

    snap = AgyConfigSnapshot(
        revision=1,
        dynamic_config_path=tmp_path / "d.json",
        p12_flags_path=None,
        chunk_framing_enabled=False,
        lossless=LosslessLimits(max_chunks=1),
    )
    resolver = SimpleNamespace(snapshot=lambda: snap, scrubbed_child_env=lambda env: dict(env))
    state = AgyAdapterState("ns-test", tmp_path)
    try:
        resume = AgyTurnResume(AgyConversationStore(), enabled=lambda: False)
        runtime = AgyRuntime(state, cast("Any", resolver), spawn_fn=fake_spawn, resume=resume)
        try:
            runtime.execute_turn(_fake_ctx("hello", raw_cid="raw-chat-id"), None)
        except RuntimeError:
            pass
        assert len(seen) == 1 and "--conversation" not in seen[0]
        with pytest.raises(ResidentRequestError) as exc:
            runtime.execute_turn(_fake_ctx("x" * (HARD_FRAME_CLAMP_BYTES + 1)), None)
        assert exc.value.http_status == 413 and len(seen) == 1
    finally:
        state.close()
