from __future__ import annotations

import inspect
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, Iterator, cast

import pytest

from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_resume_guard import ResumeCidMismatch
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_resume import AgyTurnResume, ResumeRequest
from core.agy_conversation_store import AgyConversationStore
from core.agy_resume_json import (
    RESUME_JSON_MAX_DEPTH,
    exceeds_json_text_depth,
    exceeds_object_depth,
    safe_canonical_digest,
    safe_dumps_json,
    safe_loads_dict,
)
from core.agy_resume_plan import (
    MAX_ECHO_CHARS,
    TurnShape,
    build_echo,
    make_checkpoint,
    select_delta,
    shape_fingerprint,
)
from core.backend_adapter import BackendUnavailable, TurnContext, TurnResult, Usage
from core.lossless_contracts import LosslessLimits
from core.prompt_rendering import _render_assistant


# Only supplied constructor parameters are forwarded; optional API defaults stay intact.
def _construct(cls: Any, **values: Any) -> Any:
    parameters = inspect.signature(cls).parameters
    missing = [
        name for name, parameter in parameters.items()
        if parameter.default is inspect.Parameter.empty
        and parameter.kind not in (
            inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD,
        ) and name not in values
    ]
    assert not missing, f"Missing real {cls.__name__} constructor fields: {missing}"
    return cls(**{name: value for name, value in values.items() if name in parameters})


def _ctx(prompt: str, cwd: Path) -> Any:
    return TurnContext(
        model="test-model", effort="high", prompt=prompt, images=(),
        emulate_tools=True,
        resident_identity=cast("Any", SimpleNamespace(scoped_session_id="s1", ephemeral=False)),
        owner_hash="owner", conversation_id="test-conversation",
        conversation_ephemeral=False, cwd=str(cwd),
    )


def _shape() -> Any:
    return TurnShape(
        model="test-model", effort="high", cwd="/test", emulate_tools=True, tools=(),
    )


class _FakeStdin:
    def __init__(self, write_hook: Any = None) -> None:
        self.write_hook = write_hook
        self.closed = False

    def write(self, data: bytes) -> int:
        if self.write_hook is not None:
            self.write_hook()
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _Process:
    pid = 424242
    stderr = None
    returncode = 0

    def __init__(self, write_hook: Any = None) -> None:
        read_fd, write_fd = os.pipe()
        try:
            self.stdout = os.fdopen(read_fd, "rb")
        except BaseException:
            os.close(read_fd)
            os.close(write_fd)
            raise
        try:
            payload = (
                b'{"type":"result","event":"result","result":'
                b'{"conversation_id":"cid-1","response":"ok"}}\n'
            )
            assert os.write(write_fd, payload) == len(payload)
        except BaseException:
            self.stdout.close()
            raise
        finally:
            os.close(write_fd)
        self.stdin = _FakeStdin(write_hook)

    def wait(self, *args: Any, **kwargs: Any) -> int:
        return 0

    def poll(self) -> int:
        return 0

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


@contextmanager
def _runtime(tmp_path: Path, monkeypatch: Any, flag_on: bool = True) -> Iterator[Any]:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: flag_on)
    snap = AgyConfigSnapshot(
        revision=1, dynamic_config_path=tmp_path / "dynamic.json",
        p12_flags_path=None, chunk_framing_enabled=False,
        lossless=LosslessLimits(max_chunks=1), keepalive_s=0.1,
        zero_canon_enabled=False,
    )
    processes: list[_Process] = []
    hook: list[Any] = [None]

    def spawn(*args: Any, **kwargs: Any) -> Any:
        process = _Process(hook[0])
        processes.append(process)
        return process

    resolver = SimpleNamespace(snapshot=lambda: snap, scrubbed_child_env=lambda env: dict(env))
    monkeypatch.setattr(os, "killpg", lambda *_: None)
    runtime = AgyRuntime(
        AgyAdapterState("ns-test", tmp_path), resolver,
        launcher_path="/test/agy", spawn_fn=spawn, resume=resume,
    )
    try:
        yield SimpleNamespace(runtime=runtime, resume=resume, store=store, spawns=processes, hook=hook)
    finally:
        runtime.shutdown()
        for process in processes:
            process.stdout.close()
            process.stdin.close()


@pytest.mark.parametrize("flag_on", [False, True])
def test_begin_drain_allows_admitted_first_spawn(tmp_path: Path, monkeypatch: Any, flag_on: bool) -> None:
    entered, release = Event(), Event()
    with _runtime(tmp_path, monkeypatch, flag_on) as rig:
        runtime = rig.runtime
        orig = runtime._build_delivery_plan

        def blocked(prompt: Any, ctx: Any, snap: Any) -> Any:
            plan = orig(prompt, ctx, snap)
            entered.set()
            assert release.wait(2.0), "first turn was never released"
            return plan

        monkeypatch.setattr(runtime, "_build_delivery_plan", blocked)
        ctx = _ctx("hello", tmp_path)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(runtime.execute_turn, ctx, None)
            try:
                assert entered.wait(2.0), "first turn never reached delivery planning"
                runtime.begin_drain()
                with pytest.raises(BackendUnavailable, match="^agy_draining_or_overloaded$"):
                    runtime.execute_turn(ctx, None)
            finally:
                release.set()
            result = future.result(timeout=2.0)
        assert len(rig.spawns) == 1
        assert result.state == "done"


def _seed(rig: Any, tmp_path: Path) -> None:
    result = rig.runtime.execute_turn(_ctx("hello", tmp_path), None)
    assert result.state == "done"
    assert result.text == "ok"
    assert rig.store.size() == 1
    rig.spawns.clear()


@pytest.mark.parametrize("failure", ["broken_pipe", "cid_mismatch"])
def test_begin_drain_blocks_replay_after_broken_pipe_and_mismatch(
    tmp_path: Path, monkeypatch: Any, failure: str,
) -> None:
    entered, drained = Event(), Event()
    with _runtime(tmp_path, monkeypatch) as rig:
        _seed(rig, tmp_path)
        prompt = "hello\n\n[assistant]\nok\n\n[user]\nnext"

        def fail_write() -> None:
            entered.set()
            assert drained.wait(2.0), "drain was never signalled"
            raise BrokenPipeError("drain")

        def execute(attempt: Any) -> Any:
            rig.resume.run_spawn(lambda: _counted_process(rig), lambda process: None)
            entered.set()
            assert drained.wait(2.0), "drain was never signalled"
            raise ResumeCidMismatch("cid_mismatch")

        rig.hook[0] = fail_write
        request = ResumeRequest(_ctx(prompt, tmp_path), prompt, str(tmp_path), False)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = (
                pool.submit(rig.runtime.execute_turn, request.ctx, None)
                if failure == "broken_pipe" else pool.submit(rig.resume.run, request, execute)
            )
            try:
                assert entered.wait(2.0), "resume execution was never entered"
                rig.runtime.begin_drain()
            finally:
                drained.set()
            with pytest.raises(BackendUnavailable, match="^agy_draining_or_overloaded$"):
                future.result(timeout=2.0)
        assert len(rig.spawns) == 1


def _counted_process(rig: Any) -> Any:
    process = _Process()
    rig.spawns.append(process)
    return process


def test_drain_blocks_replay_atomically_between_check_and_spawn() -> None:
    resume = AgyTurnResume(enabled=lambda: True)
    spawned: list[object] = []
    registered: list[int] = []
    process = SimpleNamespace(pid=424242)

    def spawn() -> Any:
        spawned.append(process)
        return process

    def register(pid: int) -> None:
        registered.append(pid)

    resume.begin_drain()
    with pytest.raises(BackendUnavailable, match="^agy_draining_or_overloaded$"):
        resume.run_spawn(spawn, register, is_replay=True)
    assert spawned == registered == []
    assert resume.run_spawn(spawn, register, is_replay=False) is process
    assert spawned == [process]
    assert registered == [424242]
    resume.close()


@pytest.mark.parametrize("is_replay", [False, True])
def test_shutdown_blocks_primary_and_replay_spawn(tmp_path: Path, monkeypatch: Any, is_replay: bool) -> None:
    with _runtime(tmp_path, monkeypatch) as rig:
        calls: list[str] = []
        rig.runtime.shutdown()
        with pytest.raises(BackendUnavailable, match="^agy_draining_or_overloaded$"):
            rig.resume.run_spawn(
                lambda: calls.append("spawn"), lambda process: calls.append("register"),
                is_replay=is_replay,
            )
        assert calls == []


def _call(arguments: Any) -> dict[str, Any]:
    return {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": arguments}}


def _deep_dict() -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(2000):
        value = {"x": value}
    return value


def test_deeply_nested_json_string_arguments_returns_empty_echo() -> None:
    arguments = '{"x":' * 2000 + '0' + '}' * 2000
    assert len(arguments) == 12001 < MAX_ECHO_CHARS
    assert build_echo("ok", tool_calls=[_call(arguments)]) == ()


def test_deeply_nested_dict_arguments_returns_empty_echo() -> None:
    assert build_echo("ok", tool_calls=[_call(_deep_dict())]) == ()


def test_settle_preserves_success_result_on_deep_tool_calls(tmp_path: Path) -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    request = ResumeRequest(_ctx("hello", tmp_path), "hello", str(tmp_path), False)
    result = TurnResult(state="done", rc=0, text="ok", tool_calls=[_call(_deep_dict())], usage=Usage(input_tokens=50))
    process = _Process()
    try:
        settled = resume.run(request, lambda attempt: attempt.settle(process, result))
        assert settled is result
        assert settled.state == "done" and settled.rc == 0
        assert store.size() == 0
    finally:
        resume.close()
        process.stdout.close()
        process.stdin.close()


def test_select_delta_rejects_deeply_nested_tool_call_in_tail() -> None:
    fp = shape_fingerprint(_shape())
    assert fp
    checkpoint = make_checkpoint("hello", fp, build_echo("ok", tool_calls=[_call({})]))
    arguments = '{"x":' * 400 + '0' + '}' * 400
    tail = '<tool_call>{"id":"c1","name":"read_file","arguments":' + arguments + '}</tool_call>'
    prompt = "hello\n\n[assistant]\nok\n" + tail + "\n\n[user]\nnext"
    assert select_delta(prompt, fp, checkpoint).reason == "echo_mismatch"


def _raise_rec(*args: Any, **kwargs: Any) -> Any:
    raise RecursionError("simulated JSON recursion boundary")


def test_simulated_recursion_error_on_json_and_digest_boundaries(monkeypatch: Any) -> None:
    shape = _shape()
    fp = shape_fingerprint(shape)
    assert fp
    checkpoint = make_checkpoint("hello", fp, build_echo("ok"))
    prompt = "hello\n\n[assistant]\nok\n\n[user]\nnext"
    assert select_delta(prompt, fp, checkpoint).reason == "resumed"
    with monkeypatch.context() as patch:
        patch.setattr("core.agy_resume_json.json.loads", _raise_rec)
        assert safe_loads_dict('{"a":1}') is None
        assert build_echo("ok", tool_calls=[_call('{"a":1}')]) == ()
    with monkeypatch.context() as patch:
        patch.setattr("core.agy_resume_json.json.dumps", _raise_rec)
        assert safe_dumps_json({"a": 1}) is None
        assert shape_fingerprint(shape) == ""
        assert build_echo("ok", tool_calls=[_call({"a": 1})]) == ()
    with monkeypatch.context() as patch:
        patch.setattr("core.agy_resume_json.canonical_digest", _raise_rec)
        assert safe_canonical_digest({"a": 1}) is None
        assert shape_fingerprint(shape) == ""
        assert select_delta(prompt, fp, checkpoint).reason == "prompt_rewritten"


def test_depth_check_ignores_braces_inside_strings() -> None:
    text = '{"value":"' + '[{}]' * (RESUME_JSON_MAX_DEPTH + 1) + '\\"quoted\\""}'
    assert not exceeds_json_text_depth(text)
    assert safe_loads_dict(text) is not None
    assert exceeds_json_text_depth("[" * (RESUME_JSON_MAX_DEPTH + 1) + "0" + "]" * (RESUME_JSON_MAX_DEPTH + 1))


def test_depth_check_handles_cyclic_dict() -> None:
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    try:
        assert exceeds_object_depth(cyclic)
        assert build_echo("ok", tool_calls=[_call(cyclic)]) == ()
    finally:
        cyclic.clear()


@pytest.mark.parametrize(
    ("text", "arguments"),
    [("ok", '{"path":"README.md"}'), ("", '{"path":"README.md"}'), ("ok", '{}')],
    ids=["text-and-tools", "tools-only", "empty-arguments"],
)
def test_roundtrip_with_real_prompt_renderer(text: str, arguments: str) -> None:
    tool_calls = [_call(arguments)]
    message: dict[str, Any] = {"role": "assistant", "content": text, "tool_calls": tool_calls}
    rendered = _render_assistant(message, text)
    echo = build_echo(text, tool_calls=tool_calls)
    assert rendered and echo
    prefix = "hello"
    fp = shape_fingerprint(_shape())
    assert fp
    checkpoint = make_checkpoint(prefix, fp, echo)
    prompt = prefix + "\n\n" + rendered + "\n\n[user]\nnext"
    assert select_delta(prompt, fp, checkpoint).reason == "resumed"
