"""Допуск кадров и однократная доставка событий резидентного хода AGY."""

from __future__ import annotations

import re
from collections.abc import Callable, Set as AbstractSet
from typing import Literal, Protocol

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_frame_policy import measure_user_frame
from adapters.stdio_drivers.agy_stream_transport import NdjsonLineBuffer, WorkerTransport
from core.agy_resident_home import PoolPolicy
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.resident_identity import ResidentRequestError
from core.stdio_resident.frame_admission import admit_resident_frame

__all__ = ("encode_measured_frame", "read_resident_turn_stream")

_REPORTED_SIZE_RE = re.compile(r"\((\d+) B\)")


class ResidentTurnTimer(Protocol):
    """Минимальный интерфейс отметок времени резидентного хода."""

    def mark(self, event: Literal["stdin_written", "first_stdout"], /) -> object: ...


def encode_measured_frame(
    prompt: str,
    driver: AgyStreamJsonDriver,
    policy: PoolPolicy,
    internal_ctx_keys: AbstractSet[str],
    *,
    admission_enabled: bool = False,
) -> tuple[bytes, int | None, str]:
    """Кодирует один кадр, сохраняя исходный размер при превышении лимита."""
    limit = min(policy.frame_clamp_bytes, HARD_FRAME_CLAMP_BYTES)
    try:
        frame = driver.encode_turn(prompt)
    except ResidentRequestError as exc:
        if exc.http_status != 413:
            return b"", None, "encode_error"
        if type(driver) is not AgyStreamJsonDriver:
            if match := _REPORTED_SIZE_RE.search(str(exc)):
                return b"", int(match[1]), "frame_oversize"
        size = measure_user_frame(
            prompt, None, internal_ctx_keys, threshold_bytes=limit,
        ).encoded_frame_bytes
        return b"", size, "frame_oversize"
    except (TypeError, ValueError):
        return b"", None, "encode_error"

    size = len(frame)
    if admission_enabled:
        admission = admit_resident_frame(frame, threshold_bytes=limit, enabled=True)
        if admission.handoff_count or size > limit:
            return b"", size, "frame_oversize"
        if admission.chunking_enabled or admission.frame_bytes != frame:
            return b"", None, "encode_error"
        frame = admission.frame_bytes
    return (frame, size, "ok") if size <= limit else (b"", size, "frame_oversize")


def read_resident_turn_stream(
    driver: AgyStreamJsonDriver, transport: WorkerTransport, frame: bytes, idle_s: float,
    *,
    owns_slot: Callable[[], bool],
    is_cancelled: Callable[[], bool],
    consume_line: Callable[[AgyStreamJsonDriver, str], bool],
    register_pgid: Callable[[int], object] | None = None,
    pre_write_check: Callable[[], bool] | None = None,
    on_activity: Callable[[Literal["chunk"]], object] | None = None,
    timer: ResidentTurnTimer | None = None,
) -> str | None:
    """Записывает кадр один раз и передаёт каждую строку единственному потребителю."""
    buf = NdjsonLineBuffer()
    if not owns_slot():
        return "aborted_or_evicted"
    if register_pgid is not None:
        register_pgid(transport.pgid)
    if pre_write_check is not None and not pre_write_check():
        return "late_commit_detected"

    transport.write_frame(frame, timeout_s=idle_s, cancel_fn=is_cancelled)
    if timer is not None:
        _ = timer.mark("stdin_written")
    for raw in transport.iter_chunks(idle_s, cancel_fn=is_cancelled):
        if is_cancelled():
            return "cancelled"
        if raw and timer is not None:
            _ = timer.mark("first_stdout")
            timer = None
        if not all(consume_line(driver, line) for line in buf.feed(raw)):
            return None
        if on_activity is not None:
            on_activity("chunk")

    # Хвост передаётся только после штатного завершения чтения.
    if tail := buf.flush():
        _ = consume_line(driver, tail)
    return None
