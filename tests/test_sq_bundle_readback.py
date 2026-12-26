"""Deterministic byte comparison and streaming bounds for SQ readback."""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path

import pytest

from core import sq_bundle_readback as readback
from core.sq_bundle_readback import FrameMatch, FrameMatchKind, match_frame
from core.sq_bundle_receipt import BundleIdentity, WriteReceipt

_FRAME = b'{"seq":7}'
_IDENTITY = BundleIdentity("test", "blue", "boot", 1, 7, 2, "seal")


def _receipt(frame: bytes) -> WriteReceipt:
    return WriteReceipt(_IDENTITY, len(frame), hashlib.sha256(frame).digest())


@pytest.mark.parametrize(
    ("expected", "actual", "kind"),
    [
        pytest.param(_FRAME, _FRAME, FrameMatchKind.MATCH, id="exact"),
        pytest.param(b"", b"", FrameMatchKind.MATCH, id="empty"),
        pytest.param(b"", b"x", FrameMatchKind.MISMATCH, id="empty-plus-one"),
        pytest.param(_FRAME, b"", FrameMatchKind.INCOMPLETE, id="empty-file"),
        pytest.param(_FRAME, _FRAME[:-1], FrameMatchKind.INCOMPLETE, id="truncated"),
        pytest.param(_FRAME, _FRAME + b"\n", FrameMatchKind.MISMATCH, id="trailing"),
        pytest.param(_FRAME, _FRAME + b"\x00", FrameMatchKind.MISMATCH, id="nul"),
        pytest.param(_FRAME, b'{"seq":6}', FrameMatchKind.MISMATCH, id="bit-flip"),
        pytest.param(
            _FRAME, b'{"seq":8,"seq":7}', FrameMatchKind.MISMATCH, id="duplicate-key"
        ),
        pytest.param(
            b'{"foo":8,"seq":7}', b'{"seq":8,"seq":7}',
            FrameMatchKind.MISMATCH, id="same-size-duplicate-key"
        ),
        pytest.param(b"\xff\x00", b"\xff\x00", FrameMatchKind.MATCH, id="opaque"),
    ],
)
@pytest.mark.parametrize("chunk_bytes", [1, 4, 65536])
def test_frame_comparison(
    tmp_path: Path, expected: bytes, actual: bytes, kind: FrameMatchKind,
    chunk_bytes: int,
) -> None:
    path = tmp_path / "bundle"
    path.write_bytes(actual)
    result = match_frame(
        path, _receipt(expected), max_bytes=len(expected), chunk_bytes=chunk_bytes
    )
    assert result.kind is kind
    assert result.bytes_read == min(len(actual), len(expected) + 1)
    assert path.read_bytes() == actual


@pytest.mark.parametrize("max_bytes,chunk_bytes", [(-1, 1), (0, 0), (1, -1)])
def test_invalid_bounds(tmp_path: Path, max_bytes: int, chunk_bytes: int) -> None:
    with pytest.raises(ValueError):
        match_frame(
            tmp_path / "missing", _receipt(_FRAME),
            max_bytes=max_bytes, chunk_bytes=chunk_bytes,
        )


def test_missing(tmp_path: Path) -> None:
    path = tmp_path / "missing"
    result = match_frame(path, _receipt(_FRAME), max_bytes=len(_FRAME), chunk_bytes=3)
    assert result == FrameMatch(FrameMatchKind.MISSING, 0)
    assert not path.exists()


@pytest.mark.parametrize("entry", ["directory", "symlink", "dangling", "fifo"])
def test_non_regular(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    path = tmp_path / "bundle"
    if entry == "directory":
        path.mkdir()
    elif entry == "fifo":
        os.mkfifo(path)
    else:
        target = tmp_path / "target"
        if entry == "symlink":
            target.write_bytes(_FRAME)
        path.symlink_to(target)

    def forbidden_open(path: Path, flags: int) -> int:
        raise AssertionError((path, flags))

    monkeypatch.setattr(readback, "open_regular", forbidden_open)
    result = match_frame(path, _receipt(_FRAME), max_bytes=len(_FRAME), chunk_bytes=2)
    assert result.kind is FrameMatchKind.CORRUPT
    assert result.bytes_read == 0


@pytest.mark.parametrize("maximum", [0, len(_FRAME) - 1])
def test_oversize_receipt(tmp_path: Path, maximum: int) -> None:
    path = tmp_path / "bundle"
    path.write_bytes(_FRAME)
    result = match_frame(path, _receipt(_FRAME), max_bytes=maximum, chunk_bytes=2)
    assert result.kind is FrameMatchKind.CORRUPT
    assert result.bytes_read == 0


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (FileNotFoundError(), FrameMatchKind.MISSING),
        (ValueError("not regular"), FrameMatchKind.CORRUPT),
        (OSError(errno.ELOOP, "symlink"), FrameMatchKind.CORRUPT),
        (PermissionError(errno.EACCES, "denied"), FrameMatchKind.IO_ERROR),
    ],
)
def test_open_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    error: Exception, kind: FrameMatchKind,
) -> None:
    path = tmp_path / "bundle"
    path.write_bytes(_FRAME)

    def fail_open(candidate: Path, flags: int) -> int:
        assert candidate == path
        assert flags == os.O_RDONLY
        raise error

    monkeypatch.setattr(readback, "open_regular", fail_open)
    result = match_frame(path, _receipt(_FRAME), max_bytes=len(_FRAME), chunk_bytes=2)
    assert result.kind is kind
    assert result.bytes_read == 0


@pytest.mark.parametrize("chunk_bytes", [257, 65536, 131072])
@pytest.mark.parametrize("extra", [0, 1, 200000])
def test_single_buffer_and_read_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk_bytes: int, extra: int
) -> None:
    frame = b"a" * 131079
    path = tmp_path / "bundle"
    path.write_bytes(frame + b"x" * extra)
    real_readv = os.readv
    owners: list[object] = []
    consumed = 0
    eof_count = 0
    limit = len(frame) + 1

    def tracked_readv(descriptor: int, buffers: tuple[memoryview, ...]) -> int:
        nonlocal consumed, eof_count
        assert len(buffers) == 1
        view = buffers[0]
        owners.append(view.obj)
        assert 0 < len(view) <= min(chunk_bytes, 65536, limit - consumed)
        count = real_readv(descriptor, buffers)
        consumed += count
        eof_count += int(count == 0)
        return count

    monkeypatch.setattr(os, "readv", tracked_readv)
    result = match_frame(
        path, _receipt(frame), max_bytes=len(frame), chunk_bytes=chunk_bytes
    )
    assert result.kind is (FrameMatchKind.MISMATCH if extra else FrameMatchKind.MATCH)
    assert result.bytes_read == consumed == len(frame) + min(extra, 1)
    assert eof_count == int(extra == 0)
    assert len(owners) > 1
    first = owners[0]
    assert isinstance(first, bytearray)
    assert len(first) <= min(chunk_bytes, 65536)
    assert all(owner is first for owner in owners)


def test_short_reads_continue_until_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "bundle"
    path.write_bytes(_FRAME)
    real_readv = os.readv
    calls = 0

    def short_readv(descriptor: int, buffers: tuple[memoryview, ...]) -> int:
        nonlocal calls
        calls += 1
        return real_readv(descriptor, (buffers[0][:1],))

    monkeypatch.setattr(os, "readv", short_readv)
    result = match_frame(path, _receipt(_FRAME), max_bytes=len(_FRAME), chunk_bytes=8)
    assert result == FrameMatch(FrameMatchKind.MATCH, len(_FRAME))
    assert calls == len(_FRAME) + 1


def test_partial_io_failure_closes_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "bundle"
    path.write_bytes(_FRAME)
    real_readv = os.readv
    descriptors: list[int] = []

    def fail_readv(descriptor: int, buffers: tuple[memoryview, ...]) -> int:
        if descriptors:
            raise OSError(errno.EIO, "read failed")
        descriptors.append(descriptor)
        return real_readv(descriptor, buffers)

    monkeypatch.setattr(os, "readv", fail_readv)
    result = match_frame(path, _receipt(_FRAME), max_bytes=len(_FRAME), chunk_bytes=3)
    assert result.kind is FrameMatchKind.IO_ERROR
    assert result.bytes_read == 3
    assert result.detail
    with pytest.raises(OSError) as caught:
        os.fstat(descriptors[0])
    assert caught.value.errno == errno.EBADF
