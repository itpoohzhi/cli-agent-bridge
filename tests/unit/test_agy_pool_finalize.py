"""Регрессии финализации потока AGY и очистки при ошибке запуска."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, cast
from unittest.mock import Mock

import pytest

from adapters.stdio_drivers import agy_pool_session
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_reap import ReapTarget, reap_slot
from adapters.stdio_drivers.agy_pool_session import PoolTurnStream, checkpoint_for, turn_fingerprint
from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool
from adapters.stdio_drivers.agy_stream_transport import SubprocessWorkerTransport
from core.agy_resident_home import PoolPolicy, ResidentHomeStore
from core.agy_zero_canon import AGY_ZC_AUTH_RELPATHS
from core.backend_adapter import StreamSink, TurnContext, TurnResult
from core.resident_identity import ResidentIdentity


@dataclass
class _Handler:
    headers: Message


class _Worker:
    pid = pgid = 123

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks
        self.frames: list[bytes] = []
        self.terminated = 0

    def rss_mb(self) -> int:
        return 1

    def alive(self) -> bool:
        return True

    def write_frame(self, frame: bytes, *, timeout_s: float = 10.0, cancel_fn: Callable[[], bool] | None = None) -> None:
        self.frames.append(frame)

    def iter_chunks(self, timeout_s: float, *, cancel_fn: Callable[[], bool] | None = None) -> Iterator[bytes]:
        return self._chunks

    def terminate_group(self, timeout_s: float) -> bool:
        self.terminated += 1
        return True

    def close(self) -> None:
        pass


def _ctx() -> TurnContext:
    headers = Message()
    headers["X-DSH-Chat-ID"] = "chat-1"
    identity = ResidentIdentity("owner", "chat-1", False, "", "turn", "agy", "", "hmac-1")
    return TurnContext(
        model="m", effort="high", prompt="[user]\nprivate prompt", owner_hash="owner", handler=_Handler(headers),
        conversation_ephemeral=False, conversation_id="chat-1", resident_identity=identity, emulate_tools=True,
    )


def _read(ctx: TurnContext, writer: StreamSink, chunks: Iterator[bytes]) -> PoolTurnStream:
    stream = PoolTurnStream(ctx, writer, Lock(), lambda: True)
    stream.read(AgyStreamJsonDriver(), _Worker(chunks), b"test", 1.0)
    return stream


def _completed(ctx: TurnContext, writer: StreamSink) -> PoolTurnStream:
    chunks = iter((
        b'{"content":"deferred"}\n',
        b'{"event":"result","result":{"status":"ok","usage":{"input_tokens":30,"output_tokens":12}}}\n',
    ))
    stream = _read(ctx, writer, chunks)
    assert stream._acc.done and not stream._acc.err
    return stream


def _spy_finalize(
    stream: PoolTurnStream,
    monkeypatch: pytest.MonkeyPatch,
    effect: Callable[[], TurnResult] | None = None,
) -> Mock:
    bridge = stream._bridge
    assert bridge is not None
    finalize = Mock(side_effect=bridge.finalize if effect is None else effect)
    monkeypatch.setattr(type(bridge), "finalize", finalize)
    return finalize


@pytest.mark.parametrize(("reasoning", "content"), [("think", ""), ("think", "mixed"), ("", "flush")])
def test_tool_stream_stops_on_writer_refusal(reasoning: str, content: str) -> None:
    refuse = Mock(return_value=False)

    def chunks() -> Iterator[bytes]:
        yield (json.dumps({"reasoning": reasoning, "content": content}) + "\n").encode()
        assert not reasoning, "transport read past the rejected reasoning"
        yield b'{"event":"result","result":{"status":"ok"}}\n'

    stream = _read(_ctx(), refuse, chunks())
    assert refuse.call_count == int(bool(reasoning))
    result = stream.finish()
    assert (result.state, result.err) == ("error", "client_disconnected")
    refuse.assert_called_once_with("reasoning" if reasoning else "content", reasoning or content)


def test_finalize_writer_refusal_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = Mock(return_value=False)
    stream = _completed(_ctx(), writer)
    bridge = stream._bridge
    assert bridge is not None
    real_finalize = bridge.finalize

    def flush_then_return() -> TurnResult:
        writer.assert_not_called()
        try:
            _ = real_finalize()
        except agy_pool_session.ResidentStreamError as exc:
            assert agy_pool_session.is_client_disconnected_error(exc)
        writer.assert_called_once_with("content", "deferred")
        assert stream._acc.err == "client_disconnected"
        # Exercise the latched-error check when the bridge returns normally.
        return TurnResult(state="done", rc=0, text="deferred")

    finalize = _spy_finalize(stream, monkeypatch, flush_then_return)
    first = stream.finish()
    assert (first.state, first.rc, first.err) == ("error", 1, "client_disconnected")
    assert stream._acc.err == "client_disconnected"
    finalize.assert_called_once_with()
    assert stream.finish() is first
    finalize.assert_called_once_with()
    writer.assert_called_once_with("content", "deferred")


def test_existing_error_skips_finalize(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = Mock(return_value=True)
    stream = _completed(_ctx(), writer)
    stream._acc.err = "upstream_interrupted"
    finalize = _spy_finalize(stream, monkeypatch)

    result = stream.finish()

    assert (result.state, result.rc, result.err) == ("error", 1, "upstream_interrupted")
    finalize.assert_not_called()
    writer.assert_not_called()


@pytest.mark.parametrize(
    ("message", "code", "latch_disconnect", "suppressed"),
    [
        pytest.param("client_disconnected", "client_disconnected", True, True, id="latched-disconnect"),
        pytest.param("bad utf8", "invalid_upstream_encoding", True, False, id="encoding-error-with-latch"),
        pytest.param("bad utf8", "invalid_upstream_encoding", False, False, id="encoding-error-without-latch"),
        pytest.param("client_disconnected", "client_disconnected", False, False, id="unlatched-disconnect"),
    ],
)
def test_finalize_stream_error(
    monkeypatch: pytest.MonkeyPatch, message: str, code: str, latch_disconnect: bool, suppressed: bool,
) -> None:
    stream = _completed(_ctx(), Mock(return_value=True))
    error = agy_pool_session.ResidentStreamError(message, code=code)

    def raise_during_finalize() -> TurnResult:
        assert not stream._acc.err
        if latch_disconnect:
            stream._acc.err = "client_disconnected"
        raise error

    finalize = _spy_finalize(stream, monkeypatch, raise_during_finalize)
    if suppressed:
        result = stream.finish()
        assert (result.state, result.rc, result.err) == ("error", 1, "client_disconnected")
    else:
        with pytest.raises(type(error), match=message) as caught:
            _ = stream.finish()
        assert caught.value is error
    finalize.assert_called_once_with()


def test_successful_finish_caches_flush_usage_and_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx()
    writer = Mock(return_value=True)
    stream = _completed(ctx, writer)
    finalize = _spy_finalize(stream, monkeypatch)
    writer.assert_not_called()

    first = stream.finish()
    assert (first.state, first.rc, first.text) == ("done", 0, "deferred")
    assert (first.usage.input_tokens, first.usage.output_tokens) == (30, 12)
    finalize.assert_called_once_with()
    writer.assert_called_once_with("content", "deferred")
    fingerprint = turn_fingerprint(ctx)
    checkpoint = checkpoint_for(ctx, fingerprint, first)
    assert checkpoint is not None

    second = stream.finish()
    assert second is first
    assert (second.usage.input_tokens, second.usage.output_tokens) == (30, 12)
    repeated = checkpoint_for(ctx, fingerprint, second)
    assert repeated is not None
    assert (repeated.echo, repeated.digest) == (checkpoint.echo, checkpoint.digest)
    finalize.assert_called_once_with()
    writer.assert_called_once_with("content", "deferred")


def test_init_cleanup_exception_preserves_pool_error(monkeypatch: pytest.MonkeyPatch) -> None:
    transport: list[SubprocessWorkerTransport] = []
    terminate = SubprocessWorkerTransport.terminate_group

    def fail_setup(fd: int, blocking: bool) -> None:
        raise OSError("setup fault")

    def fail_cleanup(worker: SubprocessWorkerTransport, timeout_s: float) -> bool:
        transport.append(worker)
        raise KeyboardInterrupt("cleanup fault")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "set_blocking", fail_setup)
            patch.setattr(SubprocessWorkerTransport, "terminate_group", fail_cleanup)
            with pytest.raises((RuntimeError, KeyboardInterrupt), match="worker_init_reap_failed") as caught:
                _ = SubprocessWorkerTransport([sys.executable, "-c", "pass"], dict(os.environ))
            assert isinstance(caught.value, RuntimeError)
    finally:
        assert transport and terminate(transport[0], 1.5)


def test_pre_write_check_blocks_t2_stdin_write() -> None:
    worker = _Worker(iter(()))
    stream = PoolTurnStream(_ctx(), Mock(return_value=True), Lock(), lambda: True)
    stream.read(AgyStreamJsonDriver(), worker, b"T2", 1.0, pre_write_check=lambda: False)
    assert worker.frames == [] and stream.finish().err == "late_commit_detected"


def test_reap_snapshots_readers_after_emit_lock(tmp_path: Path) -> None:
    home = tmp_path / "h"
    home.mkdir()
    lock = Lock()
    readers: list[Mock] = []
    store, done, result = cast(ResidentHomeStore, Mock()), Mock(), Mock()
    target = ReapTarget(
        1, home, lock, Mock(return_value=True), (), store, 0.2, done,
        readers_fn=lambda: cast(Any, tuple(readers)),
    )
    t = Thread(target=lambda: result(reap_slot(target)), daemon=True)
    with lock:
        t.start()
        time.sleep(0.03)
        r = Mock(is_finalized=False, bound_cid="c1")
        r.is_reader_alive.return_value = True
        readers.append(r)
    t.join(2)
    assert not t.is_alive() and result.call_args is not None
    proof = result.call_args.args[0]
    assert proof.pgid_exited is True and not proof.readers_finalized and not proof.can_remove_home and home.exists()
    done.assert_not_called()


def test_deferred_reap_retries_after_emit_lock_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    canon = tmp_path / "canon"
    for path in (canon / rel for rel in AGY_ZC_AUTH_RELPATHS):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    worker = _Worker(iter([
        b'{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"ok"}}\n',
        b'{"event":"result","result":{"status":"ok","response":"ok"}}\n',
    ]))
    monkeypatch.setattr(worker, "terminate_group", Mock(side_effect=lambda _t: setattr(worker, "terminated", worker.terminated + 1) or True))
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda _s, e: dict(e))
    deps = PoolDeps(transport_factory=lambda *_a, **_kw: worker, source_home=canon, free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536)
    pool = ResidentAgyPool("fake-agy", ResidentHomeStore(tmp_path / "pool"), policy=PoolPolicy(reap_timeout_s=0.05), deps=deps)
    pool.execute_if_eligible(_ctx(), Mock(return_value=True))
    slot, started = next(iter(cast(Any, pool)._slots.values())), Event()
    t = Thread(target=lambda: (started.set(), pool.abort_turn(slot.key, slot.epoch)), daemon=True)
    with slot.emit_lock:
        t.start()
        assert started.wait(1)
        time.sleep(0.08)
        assert worker.terminated == 0 and slot.home_dir.exists()
    t.join(2)
    deadline = time.monotonic() + 2
    while pool.has_unreaped() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.terminated == 1 and not slot.home_dir.exists() and not pool.has_unreaped()
