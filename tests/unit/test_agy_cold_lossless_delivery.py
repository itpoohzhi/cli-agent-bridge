"""Чанковая lossless-доставка больших промптов в инпроцесс AGY cold-лейне.

Инцидент DSH: HTTP 413 `context_length_exceeded` на любом gemini-запросе
с телом >96KB из-за единственного resident-кадра stdin. Регрессия удерживает
возврат чанковой доставки (`core/lossless_*`) в cold-лейн хаба.
"""

# Private seams `_build_delivery_plan`/`_deliver_framed` — намерительные цели
# теста (прецедент tests/unit/test_agy_chunk_delivery.py).
# pyright: reportAny=false, reportPrivateUsage=false

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import IO, cast

import pytest
from typing import override

from adapters.agy_config import AgyConfigResolver
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.backend_adapter import BackendProtocolError, StreamSink, TurnContext, TurnResult
from core.lossless_chunk_framing import count_exact_framed_chunks, framing_nonce_for_text
from core.lossless_turn_delivery import SyntheticAckGate
from core.lossless_contracts import (
    DEFAULT_MAX_CHUNKS,
    DEFAULT_SAFE_FRAME_BYTES,
    HARD_FRAME_CLAMP_BYTES,
)
from core.resident_identity import ResidentRequestError

_SECRET = "SECRET_COLD_LOSSLESS_777"


class _RecordingStdin:
    """Одноразовый stdin-писец: кадры сохраняются без потерь."""

    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.closed: bool = False

    def write(self, data: bytes) -> int:
        self.frames.append(data)
        return len(data)

    def flush(self) -> None:
        """Ничего не делает: писец не буферизует (контракт BufferedWriter)."""

    def close(self) -> None:
        self.closed = True


class _AckEmittingStdin(_RecordingStdin):
    """CLI-контракт: каждый записанный кадр подтверждается ACK в stdout-пайп."""

    def __init__(self, emit: Callable[[bytes], None]) -> None:
        super().__init__()
        self._emit: Callable[[bytes], None] = emit

    @override
    def write(self, data: bytes) -> int:
        written = super().write(data)
        self._emit(data)
        return written


class _OrderAckStdin(_AckEmittingStdin):
    """Дополнительно фиксирует момент каждой записи кадра (анти-дедлок регрессия)."""

    def __init__(self, emit: Callable[[bytes], None], order: list[str]) -> None:
        super().__init__(emit)
        self._order: list[str] = order

    @override
    def write(self, data: bytes) -> int:
        self._order.append(f"write:{len(self.frames)}")
        return super().write(data)


class _AckingPopen:
    """Одноразовый CLI-двойник: ACK кадра появляется только после записи кадра."""

    def __init__(
        self, *, total_frames: int, final_text: str, order: list[str] | None = None,
    ) -> None:
        self.total_frames: int = total_frames
        self.final_text: str = final_text
        self.stdin: _AckEmittingStdin = (
            _OrderAckStdin(self._emit_ack, order) if order is not None
            else _AckEmittingStdin(self._emit_ack)
        )
        read_fd, write_fd = os.pipe()
        self._write_fd: int = write_fd
        self.stdout: IO[bytes] | None = os.fdopen(read_fd, "rb", buffering=0)
        self.stderr: None = None
        # Несуществующая группа процессов: killpg даёт OSError и подавляется.
        self.pid: int = 2**31 - 1

    def _emit_ack(self, frame: bytes) -> None:
        del frame
        index = len(self.stdin.frames) - 1
        line = _result_line(self.final_text) if index + 1 == self.total_frames else _result_line("ack")
        _ = os.write(self._write_fd, (line + "\n").encode("utf-8"))

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0

    def close_streams(self) -> None:
        """Освобождает пайп двойника (runtime закрывает только свою сторону)."""
        try:
            os.close(self._write_fd)
        except OSError:
            pass
        if self.stdout is not None:
            try:
                self.stdout.close()
            except OSError:
                pass


class _SilentPopen:
    """Живой CLI без ACK: stdout-пайп открыт, но данных нет (протокольный дедлок-тест)."""

    def __init__(self) -> None:
        self.stdin: _RecordingStdin = _RecordingStdin()
        read_fd, write_fd = os.pipe()
        self._write_fd: int = write_fd
        self.stdout: IO[bytes] | None = os.fdopen(read_fd, "rb", buffering=0)
        self.stderr: None = None
        self.pid: int = 2**31 - 1

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0

    def close_streams(self) -> None:
        """Освобождает пайп двойника (runtime закрывает только свою сторону)."""
        try:
            os.close(self._write_fd)
        except OSError:
            pass
        if self.stdout is not None:
            try:
                self.stdout.close()
            except OSError:
                pass


class _SpyRuntime(AgyRuntime):
    """Записывает порядок записи кадров и ACK-ожиданий (анти-дедлок регрессия)."""

    def __init__(
        self, state: AgyAdapterState, resolver: AgyConfigResolver,
        spawn_fn: Callable[..., subprocess.Popen[bytes]], order: list[str],
    ) -> None:
        super().__init__(state, resolver, spawn_fn=spawn_fn)
        self._order: list[str] = order

    @override
    def _await_ack(
        self, lines: Iterator[str], gate: SyntheticAckGate, driver: AgyStreamJsonDriver,
    ) -> SyntheticAckGate:
        self._order.append(f"await:{gate.pending_acks}")
        return super()._await_ack(lines, gate, driver)


class _FakePopen:
    """Держатель pipe-backed stdout: `_lines` читает его через select/os.read."""

    def __init__(self, response_lines: Sequence[str]) -> None:
        self.stdin: _RecordingStdin = _RecordingStdin()
        read_fd, write_fd = os.pipe()
        payload = "".join(line + "\n" for line in response_lines).encode("utf-8")
        _ = os.write(write_fd, payload)
        os.close(write_fd)
        self.stdout: IO[bytes] | None = os.fdopen(read_fd, "rb", buffering=0)
        self.stderr: None = None
        # Несуществующая группа процессов: killpg даёт OSError и подавляется.
        self.pid: int = 2**31 - 1

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0


def _result_line(text: str, *, is_error: bool = False) -> str:
    payload: dict[str, object] = {"type": "result", "event": "result", "result": text}
    if is_error:
        payload["is_error"] = True
    return json.dumps(payload)


def _ctx(prompt: str) -> TurnContext:
    return TurnContext(model="gemini-x", effort="high", prompt=prompt)


def _sink(events: list[tuple[str, str]]) -> StreamSink:
    def write(kind: str, value: str) -> bool:
        events.append((kind, value))
        return True

    return write


def _make_runtime(
    tmp_path: Path, env: dict[str, str], response_lines: Sequence[str]
) -> tuple[AgyRuntime, _FakePopen, list[subprocess.Popen[bytes]]]:
    state = AgyAdapterState("cold-lossless-test", tmp_path / "ns")
    resolver = AgyConfigResolver(tmp_path, env=env)
    proc = _FakePopen(response_lines)
    spawns: list[subprocess.Popen[bytes]] = []

    def spawn_fn(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        spawns.append(cast("subprocess.Popen[bytes]", cast("object", proc)))
        del args, kwargs
        return cast("subprocess.Popen[bytes]", cast("object", proc))

    runtime = AgyRuntime(state, resolver, spawn_fn=cast("Callable[..., subprocess.Popen[bytes]]", spawn_fn))
    return runtime, proc, spawns


def _expected_chunks(prompt: str) -> int:
    """Точное число кадров дефолтного framed-плана (SSOT core-константы, без литералов)."""
    return count_exact_framed_chunks(
        prompt,
        safe_frame_bytes=DEFAULT_SAFE_FRAME_BYTES,
        max_chunks=DEFAULT_MAX_CHUNKS,
        nonce=framing_nonce_for_text(prompt),
        framing_enabled=True,
        tool_emulation=False,
    )


async def test_large_prompt_delivers_framed_chunks_and_surfaces_only_final(
    tmp_path: Path,
) -> None:
    """Промпт >клампа пишется несколькими BUFFER_ONLY/FINAL-кадрами <=клампа."""
    prompt = _SECRET + "chunk " * 33_000
    acks = _expected_chunks(prompt) - 1
    assert acks >= 1
    runtime, proc, _spawns = _make_runtime(
        tmp_path, {}, [_result_line("ack")] * acks + [_result_line("final answer")]
    )
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx(prompt), _sink(events))
    frames = proc.stdin.frames
    assert len(frames) >= 2
    for frame in frames:
        assert len(frame) <= HARD_FRAME_CLAMP_BYTES
        assert frame.endswith(b"\n")
        obj = json.loads(frame)
        assert obj["message"]["role"] == "user"
        assert obj["message"]["content"][0]["type"] == "text"
    last_text = json.loads(frames[-1])["message"]["content"][0]["text"]
    assert "FINAL" in last_text and "REASSEMBLE_AND_ANSWER" in last_text
    for frame in frames[:-1]:
        text = json.loads(frame)["message"]["content"][0]["text"]
        assert "BUFFER_ONLY" in text and "ACK_ONLY" in text
    assert proc.stdin.closed
    assert result.text == "final answer"
    assert events == [("content", "final answer")]


async def test_delivery_plan_counts_synthetic_frames(tmp_path: Path) -> None:
    """План хода помечает ровно N-1 synthetic-кадров при чанковой доставке."""
    prompt = _SECRET + "chunk " * 33_000
    runtime, _proc, _spawns = _make_runtime(tmp_path, {}, [])
    snap = runtime.config_resolver.snapshot()
    plan = runtime._build_delivery_plan(prompt, _ctx(prompt), snap)
    assert plan.chunk_count == len(plan.frames) == _expected_chunks(prompt)
    assert plan.synthetic_count == len(plan.frames) - 1
    assert plan.total_prompt_bytes == len(prompt.encode("utf-8"))


async def test_small_prompt_stays_single_frame_byte_identical(tmp_path: Path) -> None:
    """Малый промпт даёт ровно один кадр, байт-в-байт как encode_turn."""
    prompt = 'Привет\n"мир"\\'
    runtime, proc, _spawns = _make_runtime(tmp_path, {}, [_result_line("ok")])
    result = runtime.execute_turn(_ctx(prompt), _sink([]))
    driver = AgyStreamJsonDriver(runtime.config_resolver.snapshot().resident)
    assert proc.stdin.frames == [driver.encode_turn(prompt)]
    assert isinstance(result, TurnResult)
    assert result.text == "ok"


async def test_ack_gate_swallows_ack_results_before_final(tmp_path: Path) -> None:
    """K synthetic-результатов поглощаются гейтом; в дельтах только финал."""
    prompt = _SECRET + "cold " * 20_000
    acks = _expected_chunks(prompt) - 1
    assert acks == 1
    runtime, _proc, _spawns = _make_runtime(
        tmp_path, {}, [_result_line("ack-text")] * acks + [_result_line("done")]
    )
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx(prompt), _sink(events))
    assert result.text == "done"
    assert events == [("content", "done")]


async def test_ack_phase_error_fails_closed(tmp_path: Path) -> None:
    """Терминал с ошибкой в фазе ACK даёт протокольный отказ хода."""
    prompt = _SECRET + "cold " * 20_000
    assert _expected_chunks(prompt) >= 2
    runtime, _proc, _spawns = _make_runtime(tmp_path, {}, [_result_line("boom", is_error=True)])
    with pytest.raises(BackendProtocolError, match="agy_stream_error"):
        _ = runtime.execute_turn(_ctx(prompt), _sink([]))


async def test_max_chunks_overflow_fails_closed_413_without_prompt_text(
    tmp_path: Path,
) -> None:
    """Промпт сверх max_chunks*safe_frame даёт 413 без текста промпта."""
    prompt = _SECRET + "chunk " * 33_000
    env = {"AGY_BRIDGE_SAFE_FRAME_BYTES": "16384", "AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "2"}
    runtime, _proc, spawns = _make_runtime(tmp_path, env, [])
    with pytest.raises(ResidentRequestError) as caught:
        _ = runtime.execute_turn(_ctx(prompt), _sink([]))
    exc = caught.value
    assert exc.http_status == 413
    assert exc.code == "context_length_exceeded"
    assert "Prompt is too long: exceeds the context window" in str(exc)
    assert "lossless max_chunks" in str(exc)
    assert _SECRET not in str(exc)
    # План строится ДО спавна: переполнение не поднимает процесс CLI.
    assert spawns == []


async def test_kill_switch_keeps_single_frame_and_clamp_413(tmp_path: Path) -> None:
    """AGY_BRIDGE_LOSSLESS_ENABLED=0: один кадр; переполнение даёт 413 от клампа."""
    env = {"AGY_BRIDGE_LOSSLESS_ENABLED": "0"}
    small_runtime, small_proc, _small_spawns = _make_runtime(tmp_path, env, [_result_line("ok")])
    result = small_runtime.execute_turn(_ctx("hello"), _sink([]))
    assert small_proc.stdin.frames == [AgyStreamJsonDriver().encode_turn("hello")]
    assert result.text == "ok"

    large_runtime, large_proc, _large_spawns = _make_runtime(tmp_path, env, [])
    prompt = _SECRET + "chunk " * 33_000
    with pytest.raises(ResidentRequestError) as caught:
        _ = large_runtime.execute_turn(_ctx(prompt), _sink([]))
    exc = caught.value
    assert exc.http_status == 413
    assert exc.code == "context_length_exceeded"
    assert "HARD_FRAME_CLAMP_BYTES" in str(exc)
    assert _SECRET not in str(exc)
    assert large_proc.stdin.frames == []


def _step_line(text: str) -> str:
    return json.dumps(
        {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": text}}
    )


async def test_interleaved_delivery_waits_for_each_ack(tmp_path: Path) -> None:
    """Кадр N+1 пишется только после ACK кадра N (анти-дедлок pipe)."""
    prompt = _SECRET + "chunk " * 33_000
    chunks = _expected_chunks(prompt)
    assert chunks >= 3
    state = AgyAdapterState("cold-lossless-test", tmp_path / "ns")
    resolver = AgyConfigResolver(tmp_path, env={})
    order: list[str] = []
    proc = _AckingPopen(total_frames=chunks, final_text="done", order=order)

    def spawn_fn(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        del args, kwargs
        return cast("subprocess.Popen[bytes]", cast("object", proc))

    runtime = _SpyRuntime(
        state, resolver, cast("Callable[..., subprocess.Popen[bytes]]", spawn_fn), order
    )
    try:
        events: list[tuple[str, str]] = []
        result = runtime.execute_turn(_ctx(prompt), _sink(events))
        assert result.text == "done"
        assert events == [("content", "done")]
        expected: list[str] = []
        for index in range(chunks - 1):
            expected += [f"write:{index}", f"await:{chunks - 1 - index}"]
        expected.append(f"write:{chunks - 1}")
        assert order == expected
    finally:
        proc.close_streams()


async def test_missing_ack_eof_fails_closed(tmp_path: Path) -> None:
    """EOF до завершения ACK-цикла — отказ хода, а не молчаливая потеря финала."""
    prompt = _SECRET + "cold " * 20_000
    assert _expected_chunks(prompt) == 2
    runtime, _proc, _spawns = _make_runtime(tmp_path, {}, [])
    with pytest.raises(BackendProtocolError, match="agy_ack_phase_eof"):
        _ = runtime.execute_turn(_ctx(prompt), _sink([]))


async def test_partial_acks_then_eof_fails_closed(tmp_path: Path) -> None:
    """Неполный ACK-цикл (K-1 подтверждений) — отказ до выдачи финала."""
    prompt = _SECRET + "chunk " * 33_000
    chunks = _expected_chunks(prompt)
    assert chunks >= 3
    runtime, _proc, _spawns = _make_runtime(
        tmp_path, {}, [_result_line("ack")] * (chunks - 2)
    )
    with pytest.raises(BackendProtocolError, match="agy_ack_phase_eof"):
        _ = runtime.execute_turn(_ctx(prompt), _sink([]))


async def test_ack_phase_deltas_are_suppressed_not_delivered(tmp_path: Path) -> None:
    """Нетерминальные дельты фазы ACK не доходят до клиента и не копятся."""
    prompt = _SECRET + "cold " * 20_000
    assert _expected_chunks(prompt) == 2
    runtime, _proc, _spawns = _make_runtime(
        tmp_path, {},
        [_step_line("synthetic-noise"), _result_line("ack"), _result_line("final-text")],
    )
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx(prompt), _sink(events))
    assert result.text == "final-text"
    assert result.reasoning == ""
    assert events == [("content", "final-text")]


async def test_silent_cli_in_ack_phase_times_out_fails_closed(tmp_path: Path) -> None:
    """Живой молчащий CLI: ACK-фаза ограничена таймаутом `_lines`, ход fail-closed."""
    prompt = _SECRET + "cold " * 20_000
    assert _expected_chunks(prompt) == 2
    # safety_cap (ext_max) клампит окно даже при дефолтном first_token: срок
    # реакции ACK-фазы ограничен конфигурируемым таймаутом без новых литералов.
    env = {"AGY_EXT_MAX_TIMEOUT_S": "0.5"}
    state = AgyAdapterState("cold-lossless-test", tmp_path / "ns")
    resolver = AgyConfigResolver(tmp_path, env=env)
    proc = _SilentPopen()

    def spawn_fn(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        del args, kwargs
        return cast("subprocess.Popen[bytes]", cast("object", proc))

    runtime = AgyRuntime(
        state, resolver, spawn_fn=cast("Callable[..., subprocess.Popen[bytes]]", spawn_fn)
    )
    try:
        with pytest.raises(BackendProtocolError, match="agy_stream_timeout"):
            _ = runtime.execute_turn(_ctx(prompt), _sink([]))
        # Финальный кадр не писется: процесс не сотрудничает; finally-cleanup
        # закрывает pipe и освобождает слот (нет зависшего хода).
        assert len(proc.stdin.frames) == 1
        assert proc.stdin.closed
    finally:
        proc.close_streams()


async def test_all_acks_then_eof_fails_closed_missing_terminal(tmp_path: Path) -> None:
    """Полный ACK-цикл, затем EOF до терминала — отказ, а не пустой успех."""
    prompt = _SECRET + "chunk " * 33_000
    chunks = _expected_chunks(prompt)
    assert chunks >= 2
    runtime, _proc, _spawns = _make_runtime(
        tmp_path, {}, [_result_line("ack")] * (chunks - 1)
    )
    with pytest.raises(BackendProtocolError, match="agy_missing_terminal"):
        _ = runtime.execute_turn(_ctx(prompt), _sink([]))


async def test_framing_off_kill_switch_delivers_plain_chunks(tmp_path: Path) -> None:
    """AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED=0: чанки без маркеров, ACK-контракт тот же."""
    env = {"AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED": "0"}
    prompt = _SECRET + "chunk " * 33_000
    chunks = count_exact_framed_chunks(
        prompt,
        safe_frame_bytes=DEFAULT_SAFE_FRAME_BYTES,
        max_chunks=DEFAULT_MAX_CHUNKS,
        nonce=framing_nonce_for_text(prompt),
        framing_enabled=False,
        tool_emulation=False,
    )
    assert chunks >= 2
    state = AgyAdapterState("cold-lossless-test", tmp_path / "ns")
    resolver = AgyConfigResolver(tmp_path, env=env)
    assert resolver.snapshot().chunk_framing_enabled is False
    proc = _AckingPopen(total_frames=chunks, final_text="plain-done")

    def spawn_fn(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        del args, kwargs
        return cast("subprocess.Popen[bytes]", cast("object", proc))

    runtime = AgyRuntime(
        state, resolver, spawn_fn=cast("Callable[..., subprocess.Popen[bytes]]", spawn_fn)
    )
    try:
        events: list[tuple[str, str]] = []
        result = runtime.execute_turn(_ctx(prompt), _sink(events))
        frames = proc.stdin.frames
        assert len(frames) == chunks
        reassembled = ""
        for frame in frames:
            assert b"[BRIDGE_CHUNK" not in frame
            obj = json.loads(frame)
            assert obj["message"]["role"] == "user"
            reassembled += obj["message"]["content"][0]["text"]
        assert reassembled == prompt
        assert result.text == "plain-done"
        assert events == [("content", "plain-done")]
        assert proc.stdin.closed
    finally:
        proc.close_streams()
