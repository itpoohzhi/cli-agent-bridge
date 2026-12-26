"""Сквозные регрессии достижимости и отказа B10-гейта записи quarantine v2."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import cast

import pytest

from core.quarantine_cache_sync import _replace_entries, get_b10_refusal_count, get_mirror_failure_count
from core.quarantine_machine import QuarantineConfig
from core.quarantine_v2_adapter import QuarantineV2Settings, QuarantineV2Tracker
from core.quarantine_v2_writer_gate import B10_CODE
from core.sq_cache_lock import LockedCacheMirror
from core.sq_cache_projection import CacheProjectionDelta
from core.sq_composition import SlidingQuarantineRuntime, reset_runtime_for_tests
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_legacy_quota import QuotaCircuitBreakerCache

NOW = 1_750_000_000.0
_SQ_STAMP: dict[str, object] = {"expires_at": NOW + 120, "reason": "sliding_quarantine", "mirror_boot_id": "b1", "mirror_epoch": 1, "mirror_version": 1}


class _OpaqueCache:
    def __init__(self) -> None:
        self._store: object = object()
        self.calls: list[tuple[str, float, str]] = []

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
        self.calls.append((model_id, ttl_s, reason))


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in tuple(os.environ):
        if key == "BRIDGE_QUARANTINE_V2_ENABLED" or key.startswith(("BRIDGE_SLIDING_QUARANTINE_", "BRIDGE_SQ_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent-dynamic.json"))
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(tmp_path / "quota.json"))
    monkeypatch.delattr(sys.modules["__main__"], "_QUOTA_CB_CACHE", raising=False)
    reset_runtime_for_tests(None)
    try:
        yield
    finally:
        reset_runtime_for_tests(None)


def _write_0600(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def _tracker(tmp_path: Path, name: str = "state", clock: Callable[[], float] | None = None) -> QuarantineV2Tracker:
    state_dir = tmp_path / name
    state_dir.mkdir(exist_ok=True)
    hard_exclude = state_dir / "hard-exclude.json"
    if not hard_exclude.exists():
        hard_exclude.write_text('{"version": 1, "entries": {}}', encoding="utf-8")
    settings = QuarantineV2Settings(state_dir=state_dir, hard_exclude_path=hard_exclude, model_notes_path=None, default_transport="custom", tick_interval_s=1.0, gc_interval_s=10.0, cfg=QuarantineConfig(MODE="enforcing"))
    return QuarantineV2Tracker(settings, clock=clock or (lambda: NOW))


def _record(tracker: QuarantineV2Tracker, caplog: pytest.LogCaptureFixture, ttl_s: float = 120.0) -> tuple[int, int, str]:
    caplog.clear()
    caplog.set_level(logging.WARNING)
    f0, b0 = get_mirror_failure_count(), get_b10_refusal_count()
    tracker.record_start_failure("sq-model", "quota", ttl_s)
    warn = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    return get_mirror_failure_count() - f0, get_b10_refusal_count() - b0, warn


def _bind_server_cache(monkeypatch: pytest.MonkeyPatch, cache: object) -> None:
    mod = ModuleType("server")
    setattr(mod, "_QUOTA_CB_CACHE", cache)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", "")
    monkeypatch.setitem(sys.modules, "server", mod)


def test_env_binding_refuses_v2_file_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    quota_path = tmp_path / "quota.json"
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(quota_path))
    monkeypatch.setenv("BRIDGE_SQ_CHECKPOINT_PATH", str(tmp_path / "checkpoint.json"))
    df, db, warn = _record(_tracker(tmp_path), caplog)
    assert B10_CODE == "QUARANTINE_V2_FILE_WRITER_FORBIDDEN"
    assert (df, db) == (1, 1) and not quota_path.exists() and B10_CODE in warn and "env_binding" in warn


def test_config_unreadable_refuses_without_v2_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    bad_cfg = tmp_path / "dynamic_config.json"
    bad_cfg.write_text("{broken", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(bad_cfg))
    df, db, warn = _record(_tracker(tmp_path), caplog)
    assert (df, db) == (1, 1) and not (tmp_path / "quota.json").exists() and B10_CODE in warn and "config_unreadable" in warn


def test_real_sq_runtime_and_mirror_blocks_v2_writer(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    quota_path, checkpoint_path = tmp_path / "quota.json", tmp_path / "checkpoint.json"
    _write_0600(quota_path, json.dumps({"legacy@custom": {"expires_at": NOW + 300, "reason": "429_quota"}}))
    mirror = LockedCacheMirror(quota_path)
    deltas = (CacheProjectionDelta("sq@custom", "set", NOW + 120, "boot-1", 1, 1), CacheProjectionDelta("legacy@custom", "set", NOW + 120, "boot-1", 1, 2), CacheProjectionDelta("gone@custom", "clear", 0.0, "boot-1", 1, 3))
    mirror.apply_deltas(deltas, NOW)
    assert "sq@custom" in mirror.read_active(NOW)
    rt = SlidingQuarantineRuntime(SlidingQuarantineConfigAdapter(stat_ttl_s=0), quota_path, checkpoint_path)
    before_sha = hashlib.sha256(quota_path.read_bytes()).hexdigest()
    df, db, warn = _record(_tracker(tmp_path), caplog)
    assert (df, db) == (1, 1) and hashlib.sha256(quota_path.read_bytes()).hexdigest() == before_sha
    assert rt.decide_route("sq", "custom", NOW).allow is True and "sq@custom" in mirror.read_active(NOW)
    assert "QUARANTINE_V2_FILE_WRITER_FORBIDDEN" in warn and "store_marks" in warn


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (json.dumps({"other@custom": _SQ_STAMP}), "store_marks"),
        (json.dumps({"old@custom": {**_SQ_STAMP, "expires_at": NOW - 60}}), "store_marks"),
        (json.dumps({"_tombstones": {"gone@custom": {"mirror_boot_id": "b1", "mirror_epoch": 1, "mirror_version": 2}}}), "store_marks"),
        ("{broken", "store_unreadable"),
        ("[]", "store_unreadable"),
    ],
    ids=["foreign_key", "expired_boot_id", "nonempty_tombstones", "broken_json", "json_array"],
)
def test_isolated_store_marks_and_unreadable(tmp_path: Path, caplog: pytest.LogCaptureFixture, raw: str, reason: str) -> None:
    quota_path = tmp_path / "quota.json"
    _write_0600(quota_path, raw)
    before = quota_path.read_bytes()
    df, db, warn = _record(_tracker(tmp_path), caplog)
    assert (df, db) == (1, 1) and quota_path.read_bytes() == before and B10_CODE in warn and reason in warn


@pytest.mark.parametrize("mode", ["direct", "symlink_dir", "realpath_env"])
def test_bundle_direct_symlink_and_realpath(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str) -> None:
    real_dir, link_dir = tmp_path / "gen", tmp_path / "gen-link"
    real_dir.mkdir()
    link_dir.symlink_to(real_dir, target_is_directory=True)
    if mode == "realpath_env":
        monkeypatch.setenv("BRIDGE_SQ_CHECKPOINT_PATH", str(real_dir / "health.v2.json"))
        target = link_dir / "cooldowns.v2.json"
    else:
        (real_dir / "health.v2.json").write_text("{}", encoding="utf-8")
        target = (real_dir if mode == "direct" else link_dir) / "cooldowns.v2.json"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(target))
    df, db, warn = _record(_tracker(tmp_path), caplog)
    assert (df, db) == (1, 1) and not (real_dir / "cooldowns.v2.json").exists() and B10_CODE in warn


def test_server_cache_branch_sq_clean_and_opaque(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    sq_path = tmp_path / "sq-quota.json"
    LockedCacheMirror(sq_path).apply_deltas((CacheProjectionDelta("sq@custom", "set", NOW + 120, "b1", 1, 1),), NOW)
    before, sq_cache = sq_path.read_bytes(), QuotaCircuitBreakerCache(sq_path)
    assert sq_cache.path == sq_path
    _bind_server_cache(monkeypatch, sq_cache)
    df, db, warn = _record(_tracker(tmp_path, "s_sq"), caplog)
    assert (df, db) == (1, 1) and sq_path.read_bytes() == before and B10_CODE in warn and "cache_bound_to_sq" in warn
    clean_path = tmp_path / "clean-quota.json"
    _bind_server_cache(monkeypatch, QuotaCircuitBreakerCache(clean_path))
    assert _record(_tracker(tmp_path, "s_clean"), caplog)[:2] == (0, 0)
    assert "sq-model@custom" in cast(dict[str, object], json.loads(clean_path.read_text(encoding="utf-8")))
    opaque = _OpaqueCache()
    _bind_server_cache(monkeypatch, opaque)
    df, db, warn = _record(_tracker(tmp_path, "s_opaque"), caplog)
    assert (df, db) == (1, 1) and opaque.calls == [] and B10_CODE in warn and "cache_binding_unknown" in warn


def test_concurrent_race_injected_before_flock_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    quota_path, sq_payload = tmp_path / "quota.json", {"sq@custom": _SQ_STAMP}
    lock_path = quota_path.with_name(quota_path.name + ".lock")
    real_flock, injected = fcntl.flock, [False]

    def _raced_flock(fd: int, op: int) -> None:
        if not injected[0] and lock_path.exists() and os.path.samestat(os.fstat(fd), lock_path.stat()):
            injected[0] = True
            _write_0600(quota_path, json.dumps(sq_payload))
        real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", _raced_flock)
    df, db, warn = _record(_tracker(tmp_path), caplog)
    assert (df, db) == (1, 1) and injected[0] is True and B10_CODE in warn and "store_marks" in warn
    assert json.loads(quota_path.read_text(encoding="utf-8")) == sq_payload


def test_controls_empty_tombstones_sequential_and_clean_format(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    quota_path = tmp_path / "quota.json"
    _write_0600(quota_path, json.dumps({"_tombstones": {}, "other@custom": {"expires_at": NOW + 60, "reason": "429_quota"}}))
    assert _record(_tracker(tmp_path, "s_empty"), caplog)[:2] == (0, 0)
    assert cast(dict[str, dict[str, object]], json.loads(quota_path.read_text(encoding="utf-8")))["sq-model@custom"]["reason"] == "quarantine_v2"
    quota_path.unlink()
    now = [NOW]
    tracker = _tracker(tmp_path, "s_seq", clock=lambda: now[0])
    assert _record(tracker, caplog, 120.0)[:2] == (0, 0)
    d1 = cast(dict[str, dict[str, object]], json.loads(quota_path.read_text(encoding="utf-8")))
    assert set(d1) == {"sq-model@custom"} and "_tombstones" not in d1
    assert {"expires_at", "reason"} <= set(d1["sq-model@custom"]) <= {"expires_at", "reason", "mirror_version"}
    now[0] += 5.0
    assert _record(tracker, caplog, 180.0)[:2] == (0, 0)
    d2 = cast(dict[str, dict[str, object]], json.loads(quota_path.read_text(encoding="utf-8")))
    assert d2["sq-model@custom"]["expires_at"] == NOW + 185.0 and "_tombstones" not in d2


def test_controls_replace_entries_and_plain_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    quota_path = tmp_path / "quota.json"
    sq_data: dict[str, object] = {"sq@custom": _SQ_STAMP, "_tombstones": {"gone@custom": {"mirror_boot_id": "b1", "mirror_epoch": 1, "mirror_version": 2}}}
    _write_0600(quota_path, json.dumps(sq_data))
    f0, b0 = get_mirror_failure_count(), get_b10_refusal_count()
    _replace_entries(quota_path, sq_data)
    assert (get_mirror_failure_count() - f0, get_b10_refusal_count() - b0) == (0, 0)
    assert json.loads(quota_path.read_text(encoding="utf-8")) == sq_data
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(tmp_path / "clean-err.json"))
    def _boom(path: Path, entries: dict[str, object]) -> None:
        raise OSError("disk full")
    monkeypatch.setattr("core.quarantine_cache_sync._replace_entries", _boom)
    assert _record(_tracker(tmp_path, "s_err"), caplog)[:2] == (1, 0)


def test_is_enabled_never_called_under_flock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    lock_path = (tmp_path / "quota.json").with_name("quota.json.lock")
    real_flock, real_close, real_is_enabled = fcntl.flock, os.close, SlidingQuarantineConfigAdapter.is_enabled
    locked: set[int] = set()
    quota_flocks = [0]

    def _spy_flock(fd: int, op: int) -> None:
        real_flock(fd, op)
        if op & fcntl.LOCK_UN:
            locked.discard(fd)
        else:
            locked.add(fd)
            if lock_path.exists() and os.path.samestat(os.fstat(fd), lock_path.stat()):
                quota_flocks[0] += 1

    def _spy_close(fd: int) -> None:
        try:
            real_close(fd)
        finally:
            locked.discard(fd)

    def _spy_is_enabled(self: SlidingQuarantineConfigAdapter, now_s: float | None = None) -> bool:
        if locked:
            raise AssertionError("SlidingQuarantineConfigAdapter.is_enabled called under flock")
        return real_is_enabled(self, now_s)

    monkeypatch.setattr(fcntl, "flock", _spy_flock)
    monkeypatch.setattr(os, "close", _spy_close)
    monkeypatch.setattr(SlidingQuarantineConfigAdapter, "is_enabled", _spy_is_enabled)
    assert _record(_tracker(tmp_path), caplog)[:2] == (0, 0) and quota_flocks[0] >= 1 and not locked
