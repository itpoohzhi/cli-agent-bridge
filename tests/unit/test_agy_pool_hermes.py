"""Регрессии допуска Hermes и повторного использования процесса AGY."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from email.message import Message
from pathlib import Path
from unittest.mock import Mock

import pytest

from adapters.stdio_drivers import agy_pool_eligibility
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool
from adapters.stdio_drivers.agy_stream_transport import WorkerTransport, classify_eligibility
from core.agy_resident_home import PoolPolicy, ResidentHomeStore
from core.agy_zero_canon import AGY_ZC_AUTH_RELPATHS
from core.backend_adapter import StreamSink, TurnContext, TurnResult
from core.resident_identity import ResidentIdentity


@dataclass
class Handler:
    headers: Message


class Worker:
    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.terminated = 0
        self.pid = self.pgid = 123
        self.parts: tuple[str, ...] = ("ответ",)
        self.status = "ok"

    def rss_mb(self) -> int:
        return 1

    def alive(self) -> bool:
        return not self.terminated

    def write_frame(self, frame: bytes, *, timeout_s: float = 10.0, cancel_fn: Callable[[], bool] | None = None) -> None:
        self.frames.append(frame)

    def iter_chunks(self, timeout_s: float, *, cancel_fn: Callable[[], bool] | None = None) -> Iterator[bytes]:
        for part in self.parts:
            step = {"step_type": "agent_response", "text_delta": part}
            yield (json.dumps({"event": "step_update", "step_update": step}) + "\n").encode()
        result = {"status": self.status, "response": "".join(self.parts), "usage": {"input_tokens": 30, "output_tokens": 12}}
        yield (json.dumps({"event": "result", "result": result}) + "\n").encode()

    def terminate_group(self, timeout_s: float) -> bool:
        self.terminated += 1
        return True

    def close(self) -> None:
        pass


@pytest.fixture
def workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ResidentAgyPool, list[Worker]]]:
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, env: dict(env))
    source = tmp_path / "source"
    auth = source / AGY_ZC_AUTH_RELPATHS[0]
    auth.parent.mkdir(parents=True)
    auth.write_text('{"token":"stub"}', encoding="utf-8")
    created: list[Worker] = []

    def spawn(argv: list[str], env: Mapping[str, str], cwd: str | None) -> WorkerTransport:
        worker = Worker()
        created.append(worker)
        return worker

    deps = PoolDeps(transport_factory=spawn, source_home=source, free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536)
    pool = ResidentAgyPool("fake-agy", ResidentHomeStore(tmp_path / "homes"), deps=deps)
    try:
        yield pool, created
    finally:
        pool.shutdown()


def _ctx(prompt: str = "[user]\nprivate prompt", *, emulate: bool = False) -> TurnContext:
    headers = Message()
    headers["X-DSH-Chat-ID"] = "chat-1"
    identity = ResidentIdentity("owner", "chat-1", False, "", "turn", "agy", "", "hmac-1")
    return TurnContext(
        model="m", effort="high", prompt=prompt, owner_hash="owner", handler=Handler(headers),
        conversation_ephemeral=False, conversation_id="chat-1", resident_identity=identity,
        emulate_tools=emulate,
    )


def _run(pool: ResidentAgyPool, ctx: TurnContext, sink: StreamSink | None = None) -> TurnResult:
    result = pool.execute_if_eligible(ctx, sink)
    assert result is not None and result.state == "done" and result.rc == 0
    return result


def test_affinity_priority_and_external_id() -> None:
    driver, policy = AgyStreamJsonDriver(), PoolPolicy()
    ctx = _ctx(emulate=True)
    scoped = classify_eligibility(ctx, driver, policy)
    assert scoped.eligible and scoped.affinity_src == "scoped" and scoped.key is not None
    assert classify_eligibility(replace(ctx, resident_identity=None), driver, policy).reason == "external_conversation_id"
    assert classify_eligibility(replace(ctx, conversation_id="other"), driver, policy).reason == "external_conversation_id"
    fallback = replace(ctx, resident_identity=None, conversation_id="", conversation_ephemeral=True)
    chat = classify_eligibility(fallback, driver, policy)
    assert chat.eligible and chat.affinity_src == "chat_header"
    unscoped = classify_eligibility(replace(fallback, conversation_ephemeral=False), driver, policy)
    assert not unscoped.eligible and unscoped.reason == "non_ephemeral_conversation"
    plain = classify_eligibility(replace(ctx, emulate_tools=False), driver, policy)
    assert plain.key is not None and scoped.key.profile_tag != plain.key.profile_tag
    headers = Message()
    headers["X-Subagent-Id"] = "same"
    ctx, fallback = replace(ctx, handler=Handler(headers)), replace(fallback, handler=Handler(headers))
    identity = ctx.resident_identity
    assert identity is not None
    affinity_keys: set[str] = set()
    for session in ("first", "second"):
        decision = classify_eligibility(replace(ctx, resident_identity=replace(identity, scoped_session_id=session)), driver, policy)
        assert decision.affinity_src == "subagent" and decision.key is not None
        affinity_keys.add(decision.key.canonical_key())
    for invalid in (replace(identity, ephemeral=True), replace(identity, principal_hash="other")):
        assert classify_eligibility(replace(ctx, resident_identity=invalid), driver, policy).reason == "external_conversation_id"
    bare = classify_eligibility(fallback, driver, policy)
    assert bare.key is not None and bare.key.subagent_id == "same"
    for chat_id in ("first", "second"):
        headers["X-DSH-Chat-ID"] = chat_id
        decision = classify_eligibility(fallback, driver, policy)
        assert decision.affinity_src == "subagent" and decision.key is not None
        affinity_keys.add(decision.key.canonical_key())
        del headers["X-DSH-Chat-ID"]
    affinity_keys.add(bare.key.canonical_key())
    assert len(affinity_keys) == 5
    headers["X-DSH-Chat-ID"], headers["x-dsh-chat-id"] = "a", "b"
    assert classify_eligibility(fallback, driver, policy).key == bare.key
    del headers["X-Subagent-Id"]
    assert classify_eligibility(replace(fallback, handler=Handler(headers)), driver, policy).reason == "missing_affinity_key"


def test_plain_resume_reconcile_and_log(workers: tuple[ResidentAgyPool, list[Worker]], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    pool, created = workers
    caplog.set_level("INFO")
    delivered: list[tuple[str, str]] = []

    def receive(kind: str, text: str) -> bool:
        delivered.append((kind, text))
        return True

    ctx = _ctx()
    first = _run(pool, ctx, receive)
    assert first.text == "ответ" and not first.tool_calls and first.usage.input_tokens == 30
    assert delivered == [("content", "ответ")]
    driver = AgyStreamJsonDriver()
    tail = "\n\n[assistant]\nответ\n\n[user]\nnext"
    _ = _run(pool, replace(ctx, prompt=ctx.prompt + tail))
    assert len(created) == 1 and created[0].frames == [driver.encode_turn(ctx.prompt), driver.encode_turn(tail)]
    _ = _run(pool, replace(ctx, prompt="rewritten"))
    assert len(created) == 2 and created[0].terminated == 1
    assert created[1].frames == [driver.encode_turn("rewritten")]
    assert pool.execute_if_eligible(replace(ctx, owner_hash="unknown", model="m\ninjected=true"), None) is None
    monkeypatch.setattr(agy_pool_eligibility, "_affinity", Mock(side_effect=RuntimeError("private failure")))
    assert pool.execute_if_eligible(ctx, None) is None
    decisions = [r.getMessage() for r in caplog.records if r.getMessage().startswith("agy_resident_pool_decision ")]
    assert [s.split()[1] for s in decisions] == ["action=hit_cold", "action=hit_reuse", "action=retire_respawn", "action=fallback", "action=fallback"]
    assert "reason=prompt_rewritten" in decisions[2] and "affinity_src=scoped" in decisions[1]
    assert "model=invalid" in decisions[3] and "reason=classification_error model=m " in decisions[4]
    assert "injected=true" not in caplog.text and "private failure" not in caplog.text
    assert all(ctx.prompt not in msg and "hmac-1" not in msg and "chat-1" not in msg for msg in decisions)


@pytest.mark.parametrize("change,reason", [("echo", "echo_mismatch"), ("tools", "shape_changed"), ("empty", "empty_delta")])
def test_incompatible_turn_respawns(workers: tuple[ResidentAgyPool, list[Worker]], caplog: pytest.LogCaptureFixture, change: str, reason: str) -> None:
    pool, created = workers
    caplog.set_level("INFO")
    ctx = _ctx()
    _ = _run(pool, ctx)
    tail = "\n\n[assistant]\nответ\n\n[user]\nnext"
    next_ctx = replace(ctx, prompt=ctx.prompt + tail)
    if change == "echo":
        next_ctx = replace(next_ctx, prompt=ctx.prompt + tail.replace("ответ", "wrong"))
    elif change == "tools":
        next_ctx = replace(next_ctx, tool_schemas={"read": {"type": "object"}})
    else:
        next_ctx = ctx
    _ = _run(pool, next_ctx)
    assert len(created) == 2 and created[0].terminated == 1
    assert created[1].frames == [AgyStreamJsonDriver().encode_turn(next_ctx.prompt)]
    assert f"action=retire_respawn reason={reason}" in caplog.text


def test_warm_clamp_applies_to_the_frame(workers: tuple[ResidentAgyPool, list[Worker]], caplog: pytest.LogCaptureFixture) -> None:
    pool, created = workers
    caplog.set_level("INFO")
    ctx = _ctx("x" * (PoolPolicy().frame_clamp_bytes - len(AgyStreamJsonDriver().encode_turn(""))))
    _ = _run(pool, ctx)
    tail = "\n\n[assistant]\nответ\n\n[user]\nnext"
    _ = _run(pool, replace(ctx, prompt=ctx.prompt + tail))
    assert len(created) == 1 and created[0].frames[-1] == AgyStreamJsonDriver().encode_turn(tail)
    full = ctx.prompt + tail + tail + ctx.prompt
    assert pool.execute_if_eligible(replace(ctx, prompt=full), None) is None
    assert created[0].terminated == 1 and len(created[0].frames) == 2
    assert "action=fallback reason=delta_frame_oversize" in caplog.text


def test_tool_echo_reuses_only_tool_mode_worker(workers: tuple[ResidentAgyPool, list[Worker]], monkeypatch: pytest.MonkeyPatch) -> None:
    pool, created = workers
    from adapters import agy_live_bridge
    from core.agy_tool_guard_flags import AgyToolGuardFlags

    @dataclass
    class Flags:
        def current(self) -> AgyToolGuardFlags:
            return AgyToolGuardFlags()

    monkeypatch.setattr(agy_live_bridge, "get_default_flag_store", Flags)
    markup = '<tool_call>{"name":"read","arguments":{"path":"secret-path"}}</tool_call>'
    monkeypatch.setattr(Worker, "iter_chunks", _tool_chunks(markup))
    ctx = _ctx(emulate=True)
    chunks: list[str] = []

    def receive(kind: str, text: str) -> bool:
        if kind == "content":
            chunks.append(text)
        return True

    first = _run(pool, ctx, receive)
    assert first.text == "" and not chunks and len(first.tool_calls) == 1
    call = first.tool_calls[0]
    assert call.function.name == "read" and json.loads(call.function.arguments) == {"path": "secret-path"}
    echo_json = json.dumps({"id": call.id, "name": "read", "arguments": {"path": "secret-path"}})
    tail = f"\n\n[assistant]\n<tool_call>{echo_json}</tool_call>\n\n[tool result {call.id}]\nok"
    _ = _run(pool, replace(ctx, prompt=ctx.prompt + tail), receive)
    assert not chunks and len(created) == 1 and created[0].frames[-1] == AgyStreamJsonDriver().encode_turn(tail)
    plain = _run(pool, replace(ctx, emulate_tools=False))
    assert plain.text == markup and not plain.tool_calls and len(created) == 2


def _tool_chunks(markup: str) -> Callable[[Worker, float], Iterator[bytes]]:
    original = Worker.iter_chunks

    def stream(worker: Worker, timeout_s: float, *, cancel_fn: Callable[[], bool] | None = None) -> Iterator[bytes]:
        worker.parts = (markup[:9], markup[9:])
        return original(worker, timeout_s, cancel_fn=cancel_fn)

    return stream


def test_empty_echo_retires_slot(workers: tuple[ResidentAgyPool, list[Worker]], monkeypatch: pytest.MonkeyPatch) -> None:
    pool, created = workers
    with monkeypatch.context() as patch:
        patch.setattr(Worker, "iter_chunks", _tool_chunks(""))
        assert _run(pool, _ctx()).text == ""
    assert created[0].terminated == 1
    _ = _run(pool, _ctx())
    assert len(created) == 2 and len(created[0].frames) == 1


_BUDGET_REUSE_CASES: tuple[tuple[float, float, str, list[str], list[int], str], ...] = (
    (1200.0, 7200.0, "retire_respawn", ["3600s", "7200s"], [1, 1], "print_timeout_insufficient"),
    (1200.0, 3600.0, "hit_reuse", ["3600s"], [2], "resumed"),
    (7200.0, 1200.0, "hit_reuse", ["7200s"], [2], "resumed"),
    (3600.0, 3600.1, "retire_respawn", ["3600s", "3601s"], [1, 1], "print_timeout_insufficient"),
    (3600.1, 3600.9, "hit_reuse", ["3601s"], [2], "resumed"),
)


def _budget_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    policy: PoolPolicy | None = None,
) -> tuple[ResidentAgyPool, list[Worker], list[str]]:
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda self, env, turn_sandbox=None: dict(env))
    source = tmp_path / "source"
    auth = source / AGY_ZC_AUTH_RELPATHS[0]
    auth.parent.mkdir(parents=True)
    auth.write_text('{"token":"stub"}', encoding="utf-8")
    created: list[Worker] = []
    argvs: list[str] = []

    def spawn(argv: list[str], env: Mapping[str, str], cwd: str | None) -> WorkerTransport:
        _ = env, cwd
        assert argv.count("--print-timeout") == 1
        argvs.append(argv[argv.index("--print-timeout") + 1])
        worker = Worker()
        created.append(worker)
        return worker

    deps = PoolDeps(transport_factory=spawn, source_home=source, free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536)
    pool = ResidentAgyPool("fake-agy", ResidentHomeStore(tmp_path / "homes"), policy=policy or PoolPolicy(), deps=deps)
    return pool, created, argvs


@pytest.mark.parametrize(("cap1", "cap2", "action", "expected_argvs", "expected_frames", "reason"), _BUDGET_REUSE_CASES)
def test_print_timeout_reuse_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cap1: float,
    cap2: float,
    action: str,
    expected_argvs: list[str],
    expected_frames: list[int],
    reason: str,
) -> None:
    caplog.set_level("INFO")
    pool, created, argvs = _budget_pool(tmp_path, monkeypatch)
    driver = AgyStreamJsonDriver()
    tail = "\n\n[assistant]\nответ\n\n[user]\nnext"
    ctx = replace(_ctx(), safety_cap_s=cap1)
    next_ctx = replace(ctx, prompt=ctx.prompt + tail, safety_cap_s=cap2)
    try:
        first = _run(pool, ctx)
        second = _run(pool, next_ctx)
        assert first.text == "ответ" and second.text == "ответ"
        assert argvs == expected_argvs
        assert [len(w.frames) for w in created] == expected_frames
        assert created[0].frames[0] == driver.encode_turn(ctx.prompt)
        if action == "retire_respawn":
            assert created[0].terminated == 1
            assert created[1].frames == [driver.encode_turn(next_ctx.prompt)]
        else:
            assert created[0].terminated == 0
            assert created[0].frames[1] == driver.encode_turn(tail)
        assert f"action={action} reason={reason}" in caplog.text
    finally:
        pool.shutdown()


def test_insufficient_timeout_unconfirmed_reap_blocks_second_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    pool, created, argvs = _budget_pool(tmp_path, monkeypatch, policy=PoolPolicy(reap_timeout_s=0.05))
    tail = "\n\n[assistant]\nответ\n\n[user]\nnext"
    ctx = replace(_ctx(), safety_cap_s=1200.0)
    next_ctx = replace(ctx, prompt=ctx.prompt + tail, safety_cap_s=7200.0)
    try:
        _ = _run(pool, ctx)
        assert argvs == ["3600s"] and len(created) == 1
        monkeypatch.setattr(created[0], "terminate_group", lambda timeout_s: False)
        assert pool.execute_if_eligible(next_ctx, None) is None
        assert len(created) == 1 and len(created[0].frames) == 1
        assert "action=fallback reason=slot_reap_unconfirmed" in caplog.text
    finally:
        pool.shutdown()
