"""Deterministic byte comparison and streaming bounds for SQ readback."""

from __future__ import annotations

import errno
import hashlib
import os
import time
from pathlib import Path

import pytest

from core import sq_bundle_readback as readback
from core.sq_bundle_readback import FrameMatch, FrameMatchKind, match_frame
from core.sq_bundle_receipt import BundleIdentity, WriteReceipt
from core.sq_bundle_store import BundleState, CommitStatus, HealthBundleStore
from core.sq_checkpoint import CheckpointEntry, CheckpointEnvelope
from core.sq_seed import StaleProbe, detect_stale_probes, seed_from_v1
from core.sq_types import HealthState, PairKey
from deploy.rollout_model import Generation
from deploy.sq_cutover import CutoverPhase, commit_cutover, prepare_cutover
from tests.sq_test_support import sq_isolation as sq_isolation

_FRAME = b'{"seq":7}'
_IDENTITY = BundleIdentity("test", "blue", "boot", 1, 7, 2, "seal")


def _receipt(frame: bytes) -> WriteReceipt:
    return WriteReceipt(_IDENTITY, len(frame), hashlib.sha256(frame).digest())


@pytest.mark.parametrize(("expected", "actual", "kind"), [
    pytest.param(_FRAME, _FRAME, FrameMatchKind.MATCH, id="exact"),
    pytest.param(b"", b"", FrameMatchKind.MATCH, id="empty"),
    pytest.param(b"", b"x", FrameMatchKind.MISMATCH, id="empty-plus-one"),
    pytest.param(_FRAME, b"", FrameMatchKind.INCOMPLETE, id="empty-file"),
    pytest.param(_FRAME, _FRAME[:-1], FrameMatchKind.INCOMPLETE, id="truncated"),
    pytest.param(_FRAME, _FRAME + b"\n", FrameMatchKind.MISMATCH, id="trailing"),
    pytest.param(_FRAME, _FRAME + b"\x00", FrameMatchKind.MISMATCH, id="nul"),
    pytest.param(_FRAME, b'{"seq":6}', FrameMatchKind.MISMATCH, id="bit-flip"),
    pytest.param(_FRAME, b'{"seq":8,"seq":7}', FrameMatchKind.MISMATCH, id="duplicate-key"),
    pytest.param(b'{"foo":8,"seq":7}', b'{"seq":8,"seq":7}', FrameMatchKind.MISMATCH, id="same-size-duplicate-key"),
    pytest.param(b"\xff\x00", b"\xff\x00", FrameMatchKind.MATCH, id="opaque"),
])
@pytest.mark.parametrize("chunk_bytes", [1, 4, 65536])
def test_frame_comparison(tmp_path: Path, expected: bytes, actual: bytes, kind: FrameMatchKind, chunk_bytes: int) -> None:
    path = tmp_path / "bundle"
    path.write_bytes(actual)
    result = match_frame(path, _receipt(expected), max_bytes=len(expected), chunk_bytes=chunk_bytes)
    assert result.kind is kind and result.bytes_read == min(len(actual), len(expected) + 1)
    assert path.read_bytes() == actual

@pytest.mark.parametrize("max_bytes,chunk_bytes", [(-1, 1), (0, 0), (1, -1)])
def test_invalid_bounds(tmp_path: Path, max_bytes: int, chunk_bytes: int) -> None:
    with pytest.raises(ValueError):
        match_frame(tmp_path / "missing", _receipt(_FRAME), max_bytes=max_bytes, chunk_bytes=chunk_bytes)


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


def _make_gen(root: Path, colour: str) -> Generation:
    state = root / "hub" / colour
    adm = state / "admission"
    return Generation(
        colour, 19882 if colour == "blue" else 19883, state,
        root / f"{colour}.plist", root / f"{colour}-release", state / "workspace",
        300, quota_cache_path=adm / "cooldowns.v2.json", sq_checkpoint_path=adm / "health.v2.json",
    )


@pytest.mark.usefixtures("sq_isolation")
def test_cutover_bundle_readback_and_stale_probes(tmp_path: Path) -> None:
    """После cutover байты health.v2.json сходятся, а stale_probes детектируются без мутации."""
    now, epoch = 1_800_000_000.0, 7
    donor, candidate = _make_gen(tmp_path / "cut", "blue"), _make_gen(tmp_path / "cut", "green")
    assert donor.quota_cache_path is not None and donor.sq_checkpoint_path is not None
    assert candidate.quota_cache_path is not None and candidate.sq_checkpoint_path is not None
    donor.quota_cache_path.parent.mkdir(parents=True, exist_ok=True)
    donor.quota_cache_path.write_text("{}")
    records = (
        CheckpointEntry(PairKey("claude-sonnet-5-6", "agy"), HealthState.LIVE, 0, 0.0, 0.0, epoch, 1, quarantine_started_at_s=0.0),
        CheckpointEntry(PairKey("expired-q", "route"), HealthState.QUARANTINED, 1, now + 1200.0, now - 600.0, epoch, 2, quarantine_started_at_s=now - 60.0),
        CheckpointEntry(PairKey("fresh-live", "route"), HealthState.LIVE, 0, 0.0, now - 10.0, epoch, 3, quarantine_started_at_s=0.0),
    )
    bundle = BundleState("hub", "blue", epoch, "donor-rb", 0, CheckpointEnvelope("donor-rb", epoch, now, records), {}, {}, epoch - 1)
    assert HealthBundleStore(donor.sq_checkpoint_path).save_atomic(bundle) is CommitStatus.COMMITTED
    started = time.monotonic()
    prepared = prepare_cutover(donor, candidate, now_s=now)
    loaded = HealthBundleStore(candidate.sq_checkpoint_path).load(now)
    assert loaded is not None
    assert commit_cutover(prepared, lambda: loaded, lambda _gen: None, now_s=now) is CutoverPhase.CUT
    assert time.monotonic() - started < 5.0
    raw = candidate.sq_checkpoint_path.read_bytes()
    ident = BundleIdentity(loaded.profile, loaded.colour, loaded.boot_id, 1, loaded.epoch, loaded.seq, loaded.seal)
    receipt = WriteReceipt(ident, len(raw), hashlib.sha256(raw).digest())
    assert match_frame(candidate.sq_checkpoint_path, receipt, max_bytes=len(raw), chunk_bytes=1024) == FrameMatch(FrameMatchKind.MATCH, len(raw))
    truncated, mutated = tmp_path / "truncated", tmp_path / "mutated"
    truncated.write_bytes(raw[:-1])
    mutated.write_bytes(raw[:-1] + (b"}" if raw[-1:] != b"}" else b" "))
    assert match_frame(truncated, receipt, max_bytes=len(raw), chunk_bytes=256).kind is FrameMatchKind.INCOMPLETE
    assert match_frame(mutated, receipt, max_bytes=len(raw), chunk_bytes=256).kind is FrameMatchKind.MISMATCH
    expected_stale = (
        StaleProbe("claude-sonnet-5-6@agy", "LIVE", 0.0, "missing_probe"),
        StaleProbe("expired-q@route", "QUARANTINED", now - 600.0, "expired_probe"),
    )
    assert detect_stale_probes(loaded.checkpoint, now_s=now, max_probe_age_s=300.0) == expected_stale
    assert candidate.sq_checkpoint_path.read_bytes() == raw
    seed_target = _make_gen(tmp_path / "seed", "green")
    assert seed_target.quota_cache_path is not None and seed_target.sq_checkpoint_path is not None
    seeded = seed_from_v1(donor.quota_cache_path, seed_target.quota_cache_path, seed_target.sq_checkpoint_path,
                          now_s=now, donor_checkpoint_path=donor.sq_checkpoint_path)
    assert seeded.stale_probes == expected_stale


def test_detect_stale_probes_empty_and_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверка пустого checkpoint, порога BRIDGE_SQ_STALE_PROBE_MAX_AGE_S и невалидного порога."""
    now = 1_800_000_000.0
    assert detect_stale_probes(None, now_s=now) == ()
    entries = (
        CheckpointEntry(PairKey("claude-sonnet-5-6", "agy"), HealthState.LIVE, 0, 0.0, 0.0, 1, 1, quarantine_started_at_s=0.0),
        CheckpointEntry(PairKey("mid-age", "route"), HealthState.LIVE, 0, 0.0, now - 120.0, 1, 2, quarantine_started_at_s=0.0),
        CheckpointEntry(PairKey("fresh", "route"), HealthState.LIVE, 0, 0.0, now - 30.0, 1, 3, quarantine_started_at_s=0.0),
    )
    env = CheckpointEnvelope("boot", 1, now, entries)
    monkeypatch.setenv("BRIDGE_SQ_STALE_PROBE_MAX_AGE_S", "60")
    assert detect_stale_probes(env, now_s=now) == (
        StaleProbe("claude-sonnet-5-6@agy", "LIVE", 0.0, "missing_probe"),
        StaleProbe("mid-age@route", "LIVE", now - 120.0, "expired_probe"),
    )
    monkeypatch.setenv("BRIDGE_SQ_STALE_PROBE_MAX_AGE_S", "300")
    assert detect_stale_probes(env, now_s=now) == (StaleProbe("claude-sonnet-5-6@agy", "LIVE", 0.0, "missing_probe"),)
    with pytest.raises(ValueError, match="Invalid SQ threshold"):
        _ = detect_stale_probes(env, now_s=now, max_probe_age_s=0.0)

@pytest.mark.usefixtures("sq_isolation")
def test_seed_rejects_invalid_probe_age_before_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Невалидный BRIDGE_SQ_STALE_PROBE_MAX_AGE_S отклоняется до записи целевых файлов."""
    now, donor, target = 1_800_000_000.0, _make_gen(tmp_path / "d", "blue"), _make_gen(tmp_path / "t", "green")
    assert donor.quota_cache_path is not None and donor.sq_checkpoint_path is not None and target.quota_cache_path is not None and target.sq_checkpoint_path is not None
    donor.quota_cache_path.parent.mkdir(parents=True, exist_ok=True)
    donor.quota_cache_path.write_text("{}")
    assert HealthBundleStore(donor.sq_checkpoint_path).save_atomic(BundleState("hub", "blue", 1, "b", 0, CheckpointEnvelope("b", 1, now, ()), {}, {}, 0)) is CommitStatus.COMMITTED
    monkeypatch.setenv("BRIDGE_SQ_STALE_PROBE_MAX_AGE_S", "0")
    with pytest.raises(ValueError, match="Invalid SQ threshold"):
        _ = seed_from_v1(donor.quota_cache_path, target.quota_cache_path, target.sq_checkpoint_path, now_s=now, donor_checkpoint_path=donor.sq_checkpoint_path)
    assert not target.quota_cache_path.exists() and not target.sq_checkpoint_path.exists() and not target.quota_cache_path.parent.exists()
