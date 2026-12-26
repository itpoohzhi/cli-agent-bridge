"""Single-pass, bounded byte verification of an SQ bundle write receipt."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path

from core.sq_bundle_receipt import WriteReceipt
from core.sq_file_lock import open_regular

_MAX_BUFFER_BYTES = 64 * 1024


class FrameMatchKind(Enum):
    """Outcome of comparing an on-disk frame with a write receipt."""

    MATCH = auto()
    MISSING = auto()
    INCOMPLETE = auto()
    MISMATCH = auto()
    CORRUPT = auto()
    IO_ERROR = auto()


@dataclass(frozen=True, slots=True)
class FrameMatch:
    """Readback outcome and the number of frame bytes actually consumed."""

    kind: FrameMatchKind
    bytes_read: int
    detail: str = ""


def _compare_frame(
    expected: WriteReceipt, total: int, digest: bytes
) -> FrameMatch:
    if total < expected.frame_size:
        return FrameMatch(FrameMatchKind.INCOMPLETE, total, "truncated frame")
    if total > expected.frame_size:
        return FrameMatch(FrameMatchKind.MISMATCH, total, "trailing bytes")
    if digest != expected.frame_sha256:
        return FrameMatch(FrameMatchKind.MISMATCH, total, "SHA-256 mismatch")
    return FrameMatch(FrameMatchKind.MATCH, total)


def _read_frame(
    descriptor: int, expected: WriteReceipt, limit: int, chunk_bytes: int
) -> FrameMatch:
    """Consume and close the descriptor using one reusable byte buffer."""
    total = 0
    try:
        try:
            digest = hashlib.sha256()
            buffer = bytearray(min(chunk_bytes, _MAX_BUFFER_BYTES, limit))
            with memoryview(buffer) as view:
                while total < limit:
                    count = os.readv(descriptor, (view[:limit - total],))
                    if count == 0:
                        break
                    total += count
                    digest.update(view[:count])
        finally:
            os.close(descriptor)
    except OSError as error:
        return FrameMatch(FrameMatchKind.IO_ERROR, total, str(error))
    return _compare_frame(expected, total, digest.digest())


def match_frame(
    path: Path, expected: WriteReceipt, *, max_bytes: int, chunk_bytes: int
) -> FrameMatch:
    """Verify exact frame bytes through EOF without decoding the bundle."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be >= 0")
    if chunk_bytes <= 0:
        raise ValueError("chunk_bytes must be > 0")

    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return FrameMatch(FrameMatchKind.CORRUPT, 0, "not a regular file")
        if expected.frame_size > max_bytes:
            return FrameMatch(FrameMatchKind.CORRUPT, 0, "receipt exceeds max_bytes")
        descriptor = open_regular(path, os.O_RDONLY)
    except FileNotFoundError:
        return FrameMatch(FrameMatchKind.MISSING, 0)
    except ValueError as error:
        return FrameMatch(FrameMatchKind.CORRUPT, 0, str(error))
    except OSError as error:
        if error.errno == errno.ELOOP:
            return FrameMatch(FrameMatchKind.CORRUPT, 0, str(error))
        return FrameMatch(FrameMatchKind.IO_ERROR, 0, str(error))

    limit = min(expected.frame_size, max_bytes) + 1
    return _read_frame(descriptor, expected, limit, chunk_bytes)
