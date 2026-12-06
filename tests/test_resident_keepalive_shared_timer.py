"""Tests for shared keepalive timer between ResidentBridgeRuntime and runtime_wire."""

from __future__ import annotations

import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import cast

import pytest

from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_io import TIMEOUT
from core.stdio_resident.process_pool import ResidentProcessPool
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_poll_slice import resolve_keepalive_interval_s
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import _TurnState  # pyright: ignore[reportPrivateUsage]
from core.stdio_resident.runtime_wire import _write_cancel_payload  # pyright: ignore[reportPrivateUsage]


class _FakeHandle:
    def __init__(self, outcomes: list[tuple[str, object]]) -> None:
        self.generation = 1
        self._outcomes = list(outcomes)
        self.written: list[bytes] = []

    def is_alive(self) -> bool:
        return True

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def read_line_outcome(self, timeout_s: float) -> tuple[str, object]:
        _ = timeout_s
        return self._outcomes.pop(0)


class _FakeDriver:
    protocol = "fake-proto"

    def encode_turn(self, prompt: str, turn_context: Mapping[str, object]) -> bytes:
        _ = (prompt, turn_context)
        return b"prompt\n"

    def decode_line(self, raw_line: object) -> DecodedChunk:
        return DecodedChunk(text=str(raw_line), is_terminal=True)

    def is_terminal(self, raw_line: object, decoded: DecodedChunk | None) -> bool:
        _ = raw_line
        return bool(decoded and decoded.is_terminal)


def test_shared_last_ka_ref_prevents_double_keepalive_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    interval = resolve_keepalive_interval_s()
    base_now = time.monotonic()
    clock_values = iter([base_now - interval - 1.0, base_now + 0.1])

    def fake_monotonic() -> float:
        return next(clock_values, base_now + 0.1)

    monkeypatch.setattr("core.stdio_resident.resident_runtime.time.monotonic", fake_monotonic)

    ka_calls = 0

    def keepalive() -> bool:
        nonlocal ka_calls
        ka_calls += 1
        return True

    handle = _FakeHandle([(TIMEOUT, None), ("", "ok\n")])
    cfg = StdioPoolConfig(max_slots=1)
    runtime = ResidentBridgeRuntime(
        cast(ResidentProcessPool, cast(object, SimpleNamespace())),
        _FakeDriver(),
        cfg,
    )
    monkeypatch.setattr(runtime, "_commit_terminal", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime, "_cleanup_turn", lambda *_args, **_kwargs: None)

    state = cast(
        _TurnState,
        cast(
            object,
            SimpleNamespace(
                envelope=SimpleNamespace(emulate_tools=False),
                options=SimpleNamespace(
                    extra_turn_context={},
                    cancel_event=None,
                    keepalive=keepalive,
                    max_output_bytes=0,
                    terminal_validator=None,
                ),
                session_key="sess-1",
                slot=SimpleNamespace(slot_id="slot-1", lease_id="lease-1", handle=handle),
                plan=SimpleNamespace(prompt_to_send="hi", next_state=None),
                non_committable=False,
                dispatched=False,
                slot_released=False,
                committed_ok=False,
                released_gen=None,
                evicted=[],
            ),
        ),
    )

    chunks = list(runtime._stream_and_commit_turn(state))  # pyright: ignore[reportPrivateUsage]
    assert len(chunks) == 1
    assert chunks[0].text == "ok\n"
    assert ka_calls == 1


def test_write_cancel_payload_handles_valid_and_plain_object_handles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.stdio_resident.runtime_wire._resolve_cancel_payload", lambda _d, _ctx: b"cancel\n")
    valid_handle = _FakeHandle([])
    _write_cancel_payload(object(), valid_handle, {})
    assert valid_handle.written == [b"cancel\n"]

    _write_cancel_payload(object(), object(), {})
