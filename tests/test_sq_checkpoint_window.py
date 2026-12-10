"""VER-004: strict checkpoint migration, bounded restore, and protected writes."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from sq_test_support import SqPaths, sq_isolation as sq_isolation

from core.sq_checkpoint import (
    CheckpointCorruptError,
    CheckpointEnvelope,
    HealthCheckpointStore,
    entries_to_records,
    records_to_entries,
)
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot, HealthState, Outcome, OutcomeSample, PairKey

CONFIG = ConfigSnapshot(enabled=True)
PAIR = PairKey("model", "route")


def _envelope() -> CheckpointEnvelope:
    """Use explicit times so restoration never depends on wall-clock delays."""
    record = PairHealthRecord(
        PAIR, state=HealthState.QUARANTINED, consecutive_failures=5,
        quarantine_until_s=1000.0, last_probe_at_s=480.0, epoch=7, version=9,
        samples=(OutcomeSample(490.0, Outcome.FAIL_503), OutcomeSample(500.0, Outcome.SUCCESS)),
        window_incomplete_until_s=650.0, recovery_generation=3,
    )
    return CheckpointEnvelope("boot-a", 7, 500.0, records_to_entries((record,)))


def test_v1_migration(sq_isolation: SqPaths) -> None:
    """VER-004: v1 retains streak/deadline and migrates to complete empty evidence."""
    path = sq_isolation.checkpoint
    data = asdict(_envelope())
    data["schema_version"] = 1
    for entry in data["records"]:
        for field in ("samples", "window_incomplete_until_s", "recovery_generation"):
            entry.pop(field)
    path.write_text(json.dumps(data), encoding="utf-8")
    store = HealthCheckpointStore(path)
    restored = store.load(now_s=500.0)
    assert restored is not None and restored.schema_version == 2
    entry = restored.records[0]
    assert (entry.samples, entry.window_incomplete_until_s, entry.recovery_generation) == ((), 0.0, 0)
    assert (entry.consecutive_failures, entry.quarantine_until_s) == (5, 1000.0)
    assert (entry.epoch, entry.version, entry.last_probe_at_s) == (7, 9, 480.0)
    assert entry.state is HealthState.QUARANTINED and entry.pair == PAIR
    assert store.save(restored)
    assert json.loads(path.read_bytes())["schema_version"] == 2
    assert store.load(now_s=500.0) == restored


def test_v2_round_trip(sq_isolation: SqPaths) -> None:
    """VER-004: real storage preserves samples, completeness, generation and private mode."""
    path = sq_isolation.checkpoint
    store = HealthCheckpointStore(path)
    expected = _envelope()
    assert store.save(expected)
    assert store.load(now_s=500.0) == expected
    assert json.loads(path.read_bytes())["schema_version"] == 2
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    records = entries_to_records(expected.records)
    assert records_to_entries(records) == expected.records
    assert records[0].samples == expected.records[0].samples
    assert records[0].window_incomplete_until_s == 650.0
    assert records[0].recovery_generation == 3


@pytest.mark.parametrize("now_s,expected_times", ((500.0, (200.001, 500.0)), (800.0, ())))
def test_restore_prunes_expired_samples(
    sq_isolation: SqPaths, now_s: float, expected_times: tuple[float, ...],
) -> None:
    """VER-004: the lower window boundary is exclusive; pruning keeps streak and ban."""
    envelope = _envelope()
    entry = replace(envelope.records[0], samples=tuple(
        OutcomeSample(at_s, Outcome.FAIL_503) for at_s in (199.999, 200.0, 200.001, 500.0)
    ))
    store = HealthCheckpointStore(sq_isolation.checkpoint)
    assert store.save(replace(envelope, records=(entry,)))
    loaded = store.load(now_s=now_s)
    assert loaded is not None
    restored = loaded.records[0]
    assert tuple(sample.at_s for sample in restored.samples) == expected_times
    assert restored.consecutive_failures == 5 and restored.quarantine_until_s == 1000.0
    assert restored.recovery_generation == 3
    assert restored.window_incomplete_until_s == (650.0 if now_s < 650.0 else 0.0)


def test_reduced_capacity_marks_dropped_evidence_incomplete(sq_isolation: SqPaths) -> None:
    """VER-003/004: shrinking bounds retains the suffix and fences biased rate decisions."""
    envelope = _envelope()
    entry = replace(envelope.records[0], samples=tuple(
        OutcomeSample(at_s, Outcome.SUCCESS) for at_s in (490.0, 492.0, 494.0, 496.0, 498.0, 500.0)
    ), window_incomplete_until_s=0.0)
    path = sq_isolation.checkpoint
    assert HealthCheckpointStore(path).save(replace(envelope, records=(entry,)))
    before = path.read_bytes()
    store = HealthCheckpointStore(path, config=replace(CONFIG, max_window_samples=4))
    loaded = store.load(now_s=500.0)
    assert loaded is not None
    assert loaded.records[0].samples == entry.samples[2:]
    assert loaded.records[0].window_incomplete_until_s == 792.0
    assert path.read_bytes() == before
    complete = store.load(now_s=792.0)
    assert complete is not None and complete.records[0].window_incomplete_until_s == 0.0


@pytest.mark.parametrize("case", (
    "schema_zero", "schema_future", "schema_bool", "duplicate_key", "duplicate_nested_key",
    "duplicate_pair", "corrupt", "oversized", "invalid_outcome", "nonfinite_time",
    "bool_generation", "inconsistent_epoch", "future_sample", "extra_field", "too_many_pairs",
))
def test_rejected_inputs_never_overwrite(sq_isolation: SqPaths, case: str) -> None:
    """VER-004: both reading and saving over invalid state fail without changing bytes."""
    data = asdict(_envelope())
    entry = data["records"][0]
    config = CONFIG
    if case.startswith("schema_"):
        data["schema_version"] = {"schema_zero": 0, "schema_future": 3, "schema_bool": True}[case]
    elif case in ("duplicate_pair", "too_many_pairs"):
        data["records"] = (entry, entry)
        if case == "too_many_pairs":
            config = replace(CONFIG, max_pairs=1)
    elif case == "invalid_outcome":
        entry["samples"][0]["outcome"] = "UNKNOWN"
    elif case == "nonfinite_time":
        entry["samples"][0]["at_s"] = float("nan")
    elif case == "bool_generation":
        entry["recovery_generation"] = True
    elif case == "inconsistent_epoch":
        entry["epoch"] = 8
    elif case == "future_sample":
        entry["samples"][0]["at_s"] = 501.0
    elif case == "extra_field":
        entry["unexpected"] = 1
    payload = json.dumps(data).encode()
    if case == "duplicate_key":
        payload = payload.replace(b'"schema_version": 2', b'"schema_version": 1, "schema_version": 2')
    elif case == "duplicate_nested_key":
        payload = payload.replace(b'"model_id": "model"', b'"model_id": "other", "model_id": "model"')
    elif case == "corrupt":
        payload = b'{"schema_version":'
    elif case == "oversized":
        config = replace(CONFIG, checkpoint_max_bytes=len(payload))
        payload += b" "
    path = sq_isolation.checkpoint
    path.write_bytes(payload)
    store = HealthCheckpointStore(path, config=config)
    with pytest.raises(CheckpointCorruptError, match="Невозможно прочитать"):
        store.load(now_s=500.0)
    with pytest.raises(CheckpointCorruptError, match="Невозможно сохранить"):
        store.save(_envelope())
    assert path.read_bytes() == payload
    assert HealthCheckpointStore(path, config=config, strict=False).load(now_s=500.0) is None
    assert path.read_bytes() == payload


@pytest.mark.parametrize("kind", ("symlink", "directory", "fifo", "lock_symlink"))
def test_no_follow_and_regular_file_inputs(sq_isolation: SqPaths, kind: str) -> None:
    """VER-004: unsafe checkpoint/lock paths cannot be read or replaced."""
    path = sq_isolation.checkpoint
    target = path.with_name("target.json")
    assert HealthCheckpointStore(target).save(_envelope())
    original = target.read_bytes()
    unsafe = path
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        if kind == "lock_symlink":
            unsafe = Path(f"{path}.lock")
            path.write_bytes(original)
        unsafe.symlink_to(target)
    store = HealthCheckpointStore(path)
    with pytest.raises(CheckpointCorruptError, match="Невозможно прочитать"):
        store.load(now_s=500.0)
    with pytest.raises(CheckpointCorruptError, match="Невозможно сохранить"):
        store.save(_envelope())
    assert target.read_bytes() == original
    if kind in ("symlink", "lock_symlink"):
        assert unsafe.is_symlink() and unsafe.readlink() == target
    elif kind == "directory":
        assert path.is_dir() and tuple(path.iterdir()) == ()
    else:
        assert stat.S_ISFIFO(path.lstat().st_mode)


@pytest.mark.parametrize("case", ("old_epoch", "other_boot", "old_pair_version"))
def test_stale_save_returns_false(sq_isolation: SqPaths, case: str) -> None:
    """VER-004: stale writer rejection preserves the exact current checkpoint."""
    current = _envelope()
    candidate = replace(current, saved_at_s=501.0)
    if case == "old_epoch":
        candidate = replace(candidate, epoch=6, records=(replace(current.records[0], epoch=6),))
    elif case == "other_boot":
        candidate = replace(candidate, boot_id="boot-b")
    else:
        candidate = replace(candidate, records=(replace(current.records[0], version=8),))
    path = sq_isolation.checkpoint
    store = HealthCheckpointStore(path)
    assert store.save(current)
    before = path.read_bytes()
    assert store.save(candidate) is False
    assert path.read_bytes() == before
    assert store.load(now_s=500.0) == current
