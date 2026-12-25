"""Cycle 2 regressions: F-001, F-002, F-003, F-004, F-019."""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import adapters.agy_turn_resume as turn_resume_mod
from adapters.agy_resume_guard import (
    RESUME_PENDING_MAX_BYTES_ENV,
    ResumeCidMismatch,
    ResumeLineGuard,
    ResumeStreamTainted,
)
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_resume import AgyTurnResume, ResumeRequest

_ROOT = Path(__file__).resolve().parents[1]
_PROMPT1 = "hello"
_PROMPT2 = "hello\n\n[assistant]\necho\n\n[user]\nnext"
_NOT_ZERO_CANON = False


def _sym(name: str, near: str = "") -> Any:
    """Find a symbol in the project modules loaded by the imports above."""
    modules = [sys.modules[near]] if near else []
    for module in [*modules, *list(sys.modules.values())]:
        origin = getattr(module, "__file__", None)
        if not origin or not Path(origin).resolve().is_relative_to(_ROOT):
            continue
        parts = Path(origin).resolve().relative_to(_ROOT).parts
        if "tests" not in parts and "site-packages" not in parts and hasattr(module, name):
            return getattr(module, name)
    msg = f"symbol {name} not found in loaded project modules"
    raise LookupError(msg)


def _line_helpers() -> list[Callable[[str], str]]:
    """Reuse the stream-line builders of the existing tests (one wire format)."""
    names = ("cid_line", "text_line", "result_line")
    for path in sorted(Path(__file__).resolve().parent.rglob("*.py")):
        if path == Path(__file__).resolve():
            continue
        source = path.read_text(encoding="utf-8")
        for prefix in ("", "_"):
            if not all(f"def {prefix}{name}(" in source for name in names):
                continue
            spec = importlib.util.spec_from_file_location(f"_agy_lines_{path.stem}", path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return [getattr(module, prefix + name) for name in names]
    msg = "no test module defines cid_line, text_line and result_line"
    raise LookupError(msg)


cid_line, text_line, result_line = _line_helpers()
TurnContext = _sym("TurnContext")
TurnResult = _sym("TurnResult")
Usage = _sym("Usage", TurnResult.__module__)
BackendUnavailable = _sym("BackendUnavailable")
AgyConfigSnapshot = _sym("AgyConfigSnapshot")
LosslessLimits = _sym("LosslessLimits")
MAX_ECHO_CHARS = _sym("MAX_ECHO_CHARS")


class _FakePipe:
    closed = False

    def close(self) -> None:
        self.closed = True

    def flush(self) -> None:
        return None

    def write(self, _data: object) -> int:
        return 0

    def readline(self, *_: object) -> str:
        return ""

    def __iter__(self) -> Iterator[str]:
        return iter(())


class _BlockingStdin(_FakePipe):
    def __init__(self) -> None:
        self.entered_write = threading.Event()
        self.shutdown_done = threading.Event()
        self.released: list[bool] = []

    def write(self, _data: object) -> int:
        self.entered_write.set()
        self.released.append(self.shutdown_done.wait(2.0))
        raise BrokenPipeError("killed by shutdown")


class _FakeProc:
    pid = 424242
    returncode = 0
    stderr = None

    def __init__(self, stdin: _FakePipe | None = None) -> None:
        self.stdin = stdin or _FakePipe()
        self.stdout = _FakePipe()

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0

    def poll(self) -> int:
        return 0


def _ctx(prompt: str, cwd: str = "") -> Any:
    return TurnContext(
        model="m", effort="e", prompt=prompt, images=(), emulate_tools=True,
        resident_identity=cast("Any", SimpleNamespace(scoped_session_id="s1", ephemeral=False)),
        owner_hash="owner", conversation_id="",
        conversation_ephemeral=False, cwd=cwd,
    )


def _new_resume() -> tuple[Any, Any]:
    resume: Any = AgyTurnResume(enabled=lambda: True)
    store = next(
        value for value in vars(resume).values()
        if callable(getattr(value, "size", None)) and callable(getattr(value, "clear", None))
    )
    store.clear()
    return resume, store


def _run(resume: Any, prompt: str, execute: Callable[[Any], Any], cwd: str = "") -> Any:
    request = ResumeRequest(_ctx(prompt, cwd), prompt, cwd, _NOT_ZERO_CANON)
    return resume.run(request, execute)


def _commit(attempt: Any, cid: str, text: str = "echo", tool_calls: Any = ()) -> Any:
    list(attempt.guard.wrap(iter([cid_line(cid), text_line("hi"), result_line(cid)])))
    assert attempt.guard.ended_on_result is True
    assert attempt.guard.tainted is False
    usage = Usage(input_tokens=100)
    result = TurnResult(state="done", rc=0, text=text, tool_calls=tool_calls, usage=usage)
    attempt.settle(_FakeProc(), result)
    return result


def _seeded(cid: str = "c-1", cwd: str = "") -> tuple[Any, Any]:
    resume, store = _new_resume()
    _run(resume, _PROMPT1, lambda attempt: _commit(attempt, cid), cwd)
    assert store.size() == 1
    return resume, store


def _assert_tainted_after_payload(foreign: str) -> None:
    guard = ResumeLineGuard("c-1")
    seen: list[str] = []
    lines = [cid_line("c-1"), text_line("hi"), foreign]
    with pytest.raises(ResumeStreamTainted) as caught:
        seen.extend(guard.wrap(iter(lines)))
    assert not isinstance(caught.value, ResumeCidMismatch)
    assert foreign not in seen
    assert guard.tainted is True
    assert guard.emitted is True
    assert guard.ended_on_result is False


def test_confirmed_resume_foreign_update_after_payload_raises_tainted_without_yielding() -> None:
    _assert_tainted_after_payload(cid_line("c-2"))


def test_confirmed_resume_foreign_result_after_payload_raises_tainted_without_yielding() -> None:
    _assert_tainted_after_payload(result_line("c-2"))


def test_confirmed_resume_foreign_cid_before_payload_raises_mismatch() -> None:
    guard = ResumeLineGuard("c-1")
    seen: list[str] = []
    with pytest.raises(ResumeCidMismatch):
        seen.extend(guard.wrap(iter([cid_line("c-1"), cid_line("c-2")])))
    assert seen == [cid_line("c-1")]
    assert guard.emitted is False
    assert guard.tainted is True


@pytest.mark.parametrize("error_type", [ResumeCidMismatch, BrokenPipeError])
def test_coordinator_does_not_replay_after_emitted_output(error_type: type[Exception]) -> None:
    resume, _store = _seeded()
    calls: list[object] = []

    def execute(attempt: Any) -> Any:
        calls.append(attempt)
        list(attempt.guard.wrap(iter([cid_line("c-1"), text_line("hi")])))
        assert attempt.guard.emitted is True
        raise error_type("boom")

    with pytest.raises(ResumeStreamTainted):
        _run(resume, _PROMPT2, execute)
    assert len(calls) == 1


@pytest.mark.parametrize(("budget", "count", "size"), [(120, 10, 20), (64, 1, 100)])
def test_pending_budget_exceeded_fails_without_releasing(
    budget: int, count: int, size: int
) -> None:
    guard = ResumeLineGuard("c-1", max_pending_bytes=budget)
    seen: list[str] = []
    lines = [text_line("x" * size) for _ in range(count)]
    with pytest.raises(ResumeCidMismatch, match="agy_resume_buffer_exceeded"):
        seen.extend(guard.wrap(iter(lines)))
    assert seen == []
    assert guard.tainted is True


def test_pending_budget_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(RESUME_PENDING_MAX_BYTES_ENV, "50")
    guard = ResumeLineGuard("c-1")
    seen: list[str] = []
    with pytest.raises(ResumeCidMismatch, match="agy_resume_buffer_exceeded"):
        seen.extend(guard.wrap(iter([text_line("x" * 60)])))
    assert seen == []


def test_coordinator_pending_overflow_triggers_single_replay() -> None:
    resume, _store = _seeded()
    seen: list[tuple[bool, str, str]] = []

    def execute(attempt: Any) -> Any:
        seen.append((bool(attempt.is_resume), str(attempt.ctx.conversation_id), str(attempt.prompt)))
        if len(seen) == 1:
            guard = ResumeLineGuard("c-1", max_pending_bytes=64)
            list(guard.wrap(iter([text_line("x" * 100)])))
        return _commit(attempt, "c-2")

    _run(resume, _PROMPT2, execute)
    assert len(seen) == 2
    assert seen[0][0] is True and seen[0][1] == "c-1"
    assert seen[1] == (False, "", _PROMPT2)


def _runtime_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Any, _BlockingStdin, list[int]]:
    monkeypatch.setattr(os, "killpg", lambda *_: None)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(turn_resume_mod, "agy_resume_enabled", lambda *_: True)
    resume, _store = _seeded("cid-1", str(tmp_path))
    snap = AgyConfigSnapshot(
        revision=1, dynamic_config_path=tmp_path / "d.json", p12_flags_path=None,
        chunk_framing_enabled=False, lossless=LosslessLimits(max_chunks=1),
        keepalive_s=0.1, zero_canon_enabled=False,
    )
    stdin = _BlockingStdin()
    spawns: list[int] = []

    def spawn(*_: object, **__: object) -> _FakeProc:
        spawns.append(1)
        return _FakeProc(stdin)

    resolver = SimpleNamespace(snapshot=lambda: snap, scrubbed_child_env=lambda env: dict(env))
    state = AgyAdapterState("ns-test", tmp_path)
    runtime = AgyRuntime(state, cast("Any", resolver), spawn_fn=cast("Any", spawn), resume=resume)
    return runtime, stdin, spawns


def test_shutdown_during_resume_broken_pipe_blocks_replay_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime, stdin, spawns = _runtime_harness(monkeypatch, tmp_path)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(runtime.execute_turn, _ctx(_PROMPT2, str(tmp_path)), None)
        try:
            assert stdin.entered_write.wait(2.0)
            runtime.shutdown()
        finally:
            stdin.shutdown_done.set()
        with pytest.raises(BackendUnavailable, match="agy_draining_or_overloaded"):
            future.result(timeout=2.0)
    assert stdin.released == [True]
    assert len(spawns) == 1
    assert vars(runtime)["_state"].supervisor_lossless.supervisor_pgids == set()


def test_config_invalidation_during_resume_forbids_stale_replay_commit() -> None:
    resume, store = _seeded()
    calls: list[object] = []

    def execute(attempt: Any) -> Any:
        calls.append(attempt)
        if len(calls) == 1:
            store.clear()
            raise ResumeCidMismatch("mismatch")
        return _commit(attempt, "cid-2")

    _run(resume, _PROMPT2, execute)
    assert len(calls) == 2
    assert store.size() == 0
    _run(resume, "independent", lambda attempt: _commit(attempt, "cid-3"))
    assert store.size() == 1


@pytest.mark.parametrize(("extra", "stored"), [(False, 1), (True, 0)])
def test_oversized_response_with_tool_calls_blocks_settle_commit(
    extra: bool, stored: int
) -> None:
    resume, store = _new_resume()
    function = SimpleNamespace(name="read_file", arguments='{"path":"a"}')
    calls = cast("Any", (SimpleNamespace(id="c1", function=function),))
    text = "x" * (MAX_ECHO_CHARS + 1) if extra else "echo"
    _run(resume, _PROMPT1, lambda attempt: _commit(attempt, "cid-1", text, calls))
    assert store.size() == stored
