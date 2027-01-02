"""Регрессия: сохранение AttachmentError без маскировки под 502 PreDispatchResidentError."""

from __future__ import annotations

# pyright: reportPrivateUsage=false
from collections.abc import Iterator
from types import SimpleNamespace
from typing import cast

import pytest

from core.attachment_contract import AttachmentError
from core.http_error_boundary import handle_post_exception
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_pool import ResidentProcessPool
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import (
    PreDispatchResidentError,
    ResidentTurnOptions,
    _TurnState,
)


class _FakePool:
    def __init__(self) -> None:
        self.released: list[tuple[str, bool, str]] = []
        self.closed: list[tuple[str, int]] = []

    def release(self, slot_id: str, *, success: bool = False, cancel: bool = False, lease_id: str = "") -> bool:
        _ = success
        self.released.append((slot_id, cancel, lease_id))
        return True

    def close_if_idle(self, slot_id: str, generation: int) -> bool:
        self.closed.append((slot_id, generation))
        return True


class _RejectingHandler:
    def __init__(self) -> None:
        self.rejected: list[tuple[int, str, str]] = []

    def _reject(self, status: int, code: str, message: str) -> None:
        self.rejected.append((status, code, message))


def _make_runtime_and_state(exc_to_raise: Exception) -> tuple[ResidentBridgeRuntime, _TurnState, _FakePool]:
    pool = _FakePool()
    runtime = ResidentBridgeRuntime(cast(ResidentProcessPool, cast(object, pool)), driver=object(), config=StdioPoolConfig())

    def _failing_chunks(_state: _TurnState, _last_ka_ref: list[float] | None = None) -> Iterator[DecodedChunk]:
        raise exc_to_raise
        yield  # pragma: no cover

    setattr(runtime, "_driver_chunks", _failing_chunks)
    slot = SimpleNamespace(slot_id="slot-1", lease_id="lease-1", handle=SimpleNamespace(generation=1))
    state = _TurnState(
        envelope=SimpleNamespace(model="claude-sonnet-4-6"),
        options=ResidentTurnOptions(argv_builder=lambda: ["claude"]),
        session_key="sess-1",
        slot=slot,
        plan=SimpleNamespace(next_state=None),
        non_committable=True,
    )
    return runtime, state, pool


@pytest.mark.parametrize(
    ("code", "expected_status", "message"),
    [
        ("zero_canon_required", 403, "attachments require Zero-Canon tools suppression"),
        ("attachment_payload_too_large", 413, "attachment exceeds configured byte limit"),
    ],
)
def test_stream_and_commit_preserves_attachment_error(code: str, expected_status: int, message: str) -> None:
    expected = AttachmentError(code, message)
    runtime, state, pool = _make_runtime_and_state(expected)
    with pytest.raises(AttachmentError) as exc_info:
        list(runtime._stream_and_commit_turn(state))
    assert exc_info.value is expected
    assert exc_info.value.http_status == expected_status
    assert exc_info.value.code == code
    assert pool.released == [("slot-1", True, "lease-1")]


def test_http_error_boundary_maps_zero_canon_attachment_error_to_403() -> None:
    err = AttachmentError("zero_canon_required", "attachments require Zero-Canon tools suppression")
    runtime, state, _pool = _make_runtime_and_state(err)
    handler = _RejectingHandler()
    with pytest.raises(AttachmentError) as exc_info:
        list(runtime._stream_and_commit_turn(state))
    handle_post_exception(handler, SimpleNamespace(), exc_info.value)
    assert handler.rejected == [(403, "zero_canon_required", "attachments require Zero-Canon tools suppression")]


def test_stream_and_commit_still_wraps_unrelated_predispatch_runtime_error() -> None:
    runtime, state, pool = _make_runtime_and_state(RuntimeError("boom"))
    with pytest.raises(PreDispatchResidentError) as exc_info:
        list(runtime._stream_and_commit_turn(state))
    assert exc_info.value.http_status == 502
    assert exc_info.value.code == "resident_dispatch_failed"
    assert pool.released == [("slot-1", True, "lease-1")]
