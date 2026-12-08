"""Регрессии короткого TTL, зеркала карантина и единой probe-пары."""
from __future__ import annotations

import fcntl
import json
import os
import stat
import sys
import time
from pathlib import Path
from threading import Timer

import pytest

from core.quota_classifier import QuotaRules, classify_429
from core.quarantine_machine import Ledger
from core.quarantine_machine.models import RecordDict, make_default_record
from test_quarantine_v2_bridge import _make_tracker


def _persist_records(tmp_path: Path, records: list[RecordDict]) -> None:
    # Write the legacy on-disk schema directly, as a pre-upgrade process would.
    from core.quarantine_machine.models import make_empty_ledger

    data = make_empty_ledger()
    data["records"] = {rec["key"]: rec for rec in records}
    (tmp_path / "qv2-state" / "ledger-v2.json").write_text(json.dumps(data))


@pytest.mark.parametrize("canonical_state", [None, "LIVE", "GRACE", "QUARANTINE"])
def test_persisted_http_alias_migrates_to_single_probe_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, canonical_state: str | None,
) -> None:
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(tmp_path / "quota.json"))
    _, clock = _make_tracker(tmp_path)
    model, key = "claude-sonnet-5-5", "claude-sonnet-5-5|claude-p"
    alias = make_default_record(key + "-bridge-http")
    alias.update(state="QUARANTINE", quarantine_until=clock[0] + 120,
                 amnesty_at=clock[0] + 120, fail_timestamps=[clock[0]])
    records = [alias]
    if canonical_state is not None:
        canonical = make_default_record(key)
        canonical.update(state=canonical_state, fail_timestamps=[clock[0] - 2, clock[0] - 1])
        if canonical_state == "QUARANTINE":
            canonical.update(quarantine_until=clock[0] + 180, amnesty_at=clock[0] + 180)
        records.append(canonical)
    _persist_records(tmp_path, records)
    tracker, _ = _make_tracker(tmp_path, clock_ref=clock)
    until = clock[0] + (180 if canonical_state == "QUARANTINE" else 120)
    for transport in ("claude-p-bridge-http", "claude-p"):
        status = tracker.get_model_status(model, transport)
        assert status["state"] == "QUARANTINE" and status["is_penalized"] is True
        assert status["penalized_until"] == until
    ledger = Ledger(tmp_path / "qv2-state")
    snapshot = ledger.read_snapshot()
    assert set(snapshot["records"]) == {key}
    assert snapshot["records"][key]["transport"] == "claude-p"
    assert len(snapshot["records"][key]["fail_timestamps"]) >= len(records[-1]["fail_timestamps"])
    clock[0] = until + 1
    tracker.tick_now()
    assert tracker.try_acquire_probe(model, "claude-p-bridge-http", request_id="probe")
    assert not tracker.try_acquire_probe(model, "claude-p", request_id="other")
    tracker.record_start_failure(model, "quota", 120, transport="claude-p", request_id="probe")
    assert set(ledger.read_snapshot()["records"]) == {key}
    assert tracker.get_model_status(model, "claude-p-bridge-http")["state"] == "QUARANTINE"


@pytest.mark.parametrize("has_canonical", [False, True])
def test_late_http_alias_status_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_canonical: bool,
) -> None:
    tracker, clock = _make_tracker(tmp_path)
    key = "m|claude-p"
    alias = make_default_record(key + "-bridge-http")
    alias.update(state="QUARANTINE", quarantine_until=clock[0] + 120, amnesty_at=clock[0] + 120)
    _persist_records(tmp_path, [alias, make_default_record(key)] if has_canonical else [alias])
    state_dir = tmp_path / "qv2-state"
    before = {p.name: p.read_bytes() for p in state_dir.iterdir()}
    original_open = os.open

    def read_only_open(path: str, flags: int, mode: int = 0o777, **kwargs: object) -> int:
        assert not flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND)
        return original_open(path, flags, mode, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", read_only_open)
        for transport in ("claude-p", "claude-p-bridge-http"):
            status = tracker.get_model_status("m", transport)
            assert status["state"] == "QUARANTINE" and status["is_penalized"] is True
    assert before == {p.name: p.read_bytes() for p in state_dir.iterdir()}
    tracker.record_start_failure("m", "quota", 120, transport="claude-p")
    assert set(Ledger(state_dir).read_snapshot()["records"]) == {key}


def test_alias_merge_preserves_intact_probe_reservation(tmp_path: Path) -> None:
    _, clock = _make_tracker(tmp_path)
    key = "m|claude-p"
    canonical, alias = make_default_record(key), make_default_record(key + "-bridge-http")
    for rec, owner, duration in ((canonical, "short", 20), (alias, "long", 60)):
        rec.update(state="PROBE", amnesty_at=clock[0], probe_count=1,
                   probe_locked_until=clock[0] + duration, probe_request_id=owner,
                   probe_last_activity_at=clock[0], probe_attempted_at=clock[0])
    _persist_records(tmp_path, [canonical, alias])
    tracker, _ = _make_tracker(tmp_path, clock_ref=clock)
    rec = Ledger(tmp_path / "qv2-state").read_snapshot()["records"][key]
    assert rec["probe_locked_until"] == clock[0] + 60
    assert rec.get("probe_request_id") == "long" and rec.get("probe_last_activity_at") == clock[0]
    assert not tracker.try_acquire_probe("m", "claude-p", request_id="new")
    assert not tracker.release_probe("m", "claude-p", "short", "discard")
    assert tracker.release_probe("m", "claude-p-bridge-http", "long", "discard")


def test_startup_without_alias_does_not_write_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.quarantine_machine import ledger

    tracker, clock = _make_tracker(tmp_path)
    tracker.record_start_success("m")
    before = tracker.storage_path.read_bytes()
    lock_path = tracker.storage_path.with_suffix(".lock")
    lock_path.unlink()

    def forbidden(*args: object) -> None:
        raise AssertionError("startup rewrote alias-free ledger")

    monkeypatch.setattr(ledger, "_atomic_write_json", forbidden)
    _make_tracker(tmp_path, clock_ref=clock)
    assert tracker.storage_path.read_bytes() == before
    assert not lock_path.exists()


@pytest.mark.parametrize("duration", [1, 5])
def test_mirror_expires_at_authoritative_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duration: float,
) -> None:
    from core.quarantine_cache_sync import _live_entries, mirror_quarantine

    path = tmp_path / "quota.json"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    monkeypatch.delenv("BRIDGE_QUOTA_CACHE_MIN_TTL_S", raising=False)
    now, until = 100.0, 100.0 + duration
    record = {"state": "QUARANTINE", "quarantine_until": until}
    mirror_quarantine("m|claude-p", record, now, "enforcing")
    assert json.loads(path.read_text())["m@claude-p"]["expires_at"] == pytest.approx(until)
    assert "m@claude-p" in _live_entries(path, until - 0.1)
    mirror_quarantine("m|claude-p", record, until + 0.1, "enforcing")
    assert "m@claude-p" not in _live_entries(path, until + 0.1)


@pytest.mark.parametrize("existing_reason,expected", [("quarantine_v2", 101), ("upstream_429", 200)])
def test_mirror_deadline_preserves_only_unrelated_longer_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_reason: str, expected: float,
) -> None:
    from core.quarantine_cache_sync import mirror_quarantine

    path = tmp_path / "quota.json"
    path.write_text(json.dumps({"m@claude-p": {"expires_at": 200, "reason": existing_reason}}))
    path.chmod(0o600)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    for now in (100.0, 100.5):
        mirror_quarantine("m|claude-p", {"state": "QUARANTINE", "quarantine_until": 101}, now, "enforcing")
        entry = json.loads(path.read_text())["m@claude-p"]
        assert entry["expires_at"] == expected
        assert entry["reason"] == existing_reason


def test_fifo_cache_is_rejected_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    os.mkfifo(path)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    tracker, _ = _make_tracker(tmp_path)
    before = sync.get_mirror_failure_count()

    started = time.monotonic()
    tracker.record_start_failure("m", "quota", 120)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert stat.S_ISFIFO(path.lstat().st_mode)
    assert sync.get_mirror_failure_count() == before + 1
    assert "quota cache mirror failed for m@bridge" in caplog.text
    assert "untrusted quota cache file" in caplog.text
    assert tracker.get_model_status("m")["state"] == "QUARANTINE"


def test_fifo_lock_is_rejected_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    lock_path = path.with_name(path.name + ".lock")
    os.mkfifo(lock_path, 0o600)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    before = sync.get_mirror_failure_count()

    started = time.monotonic()
    sync.mirror_quarantine("m|custom", {"state": "QUARANTINE", "quarantine_until": 200}, 100, "enforcing")
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert stat.S_ISFIFO(lock_path.lstat().st_mode)
    assert not path.exists()
    assert sync.get_mirror_failure_count() == before + 1
    assert "quota cache mirror failed for m@custom" in caplog.text
    assert "untrusted quota cache lock file" in caplog.text


@pytest.mark.parametrize("error", [OSError, ValueError, RuntimeError])
def test_injected_cache_failure_is_logged(
    caplog: pytest.LogCaptureFixture, error: type[Exception],
) -> None:
    from core import quarantine_cache_sync as sync

    class Cache:
        def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
            raise error("cache unavailable")

    before = sync.get_mirror_failure_count()
    sync.mirror_quarantine(
        "m|custom", {"state": "QUARANTINE", "quarantine_until": 200}, 100, "enforcing", Cache(),
    )

    assert sync.get_mirror_failure_count() == before + 1
    assert "quota cache mirror failed for m@custom: cache unavailable" in caplog.text


@pytest.mark.parametrize("kind", ["symlink", "permissions", "hardlink"])
def test_untrusted_lock_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str,
) -> None:
    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    lock_path = path.with_name(path.name + ".lock")
    victim = tmp_path / "victim"
    victim.write_bytes(b"sentinel")
    victim.chmod(0o600)
    if kind == "symlink":
        lock_path.symlink_to(victim)
    elif kind == "hardlink":
        os.link(victim, lock_path)
    else:
        lock_path.write_bytes(b"sentinel")
        lock_path.chmod(0o644)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    before = sync.get_mirror_failure_count()

    sync.mirror_quarantine("m|custom", {"state": "QUARANTINE", "quarantine_until": 200}, 100, "enforcing")

    assert victim.read_bytes() == b"sentinel"
    assert lock_path.read_bytes() == b"sentinel"
    assert not path.exists()
    assert sync.get_mirror_failure_count() == before + 1
    assert "quota cache mirror failed for m@custom" in caplog.text


def test_held_lock_bounds_tracker_hot_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_LOCK_TIMEOUT_S", "0.1")
    tracker, _ = _make_tracker(tmp_path)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    # Release even with the old blocking implementation so the regression fails without hanging.
    release = Timer(2, fcntl.flock, args=(fd, fcntl.LOCK_UN))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        release.start()
        before = sync.get_mirror_failure_count()
        started = time.monotonic()
        tracker.record_start_failure("m", "quota", 120)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert sync.get_mirror_failure_count() == before + 1
        assert not path.exists()
        assert "quota cache lock busy" in caplog.text
        assert tracker.get_model_status("m")["state"] == "QUARANTINE"
    finally:
        release.cancel()
        release.join()
        os.close(fd)
    # Once contention is gone, the next mirror must write normally.
    sync.mirror_quarantine("m|custom", {"state": "QUARANTINE", "quarantine_until": 200}, 100, "enforcing")
    assert json.loads(path.read_text())["m@custom"]["expires_at"] == 200


@pytest.mark.parametrize("kind", ["symlink", "foreign_uid", "hardlink"])
def test_untrusted_cache_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str,
) -> None:
    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    target = tmp_path / "target.json"
    sentinel = b'{"legacy": {"until": 123}}'
    target.write_bytes(sentinel)
    if kind == "symlink":
        path.symlink_to(target)
    elif kind == "hardlink":
        os.link(target, path)
    else:
        path.write_bytes(sentinel)
        cache_inode = path.stat().st_ino
        original_fstat = os.fstat

        def foreign_cache_stat(fd: int) -> os.stat_result:
            st = original_fstat(fd)
            if st.st_ino == cache_inode:
                fields = list(st)
                fields[4] = os.geteuid() + 1
                return os.stat_result(fields)
            return st

        monkeypatch.setattr(sync.os, "fstat", foreign_cache_stat)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    before = sync.get_mirror_failure_count()

    sync.mirror_quarantine("m|custom", {"state": "QUARANTINE", "quarantine_until": 200}, 100, "enforcing")

    assert path.read_bytes() == sentinel
    assert target.read_bytes() == sentinel
    assert path.is_symlink() == (kind == "symlink")
    assert sync.get_mirror_failure_count() == before + 1
    assert "quota cache mirror failed for m@custom" in caplog.text
    if kind != "symlink":
        assert "untrusted quota cache file" in caplog.text


@pytest.mark.parametrize("value", ["not-a-number", "nan", "inf", "-inf", "-1"])
@pytest.mark.parametrize("setting,expected", [
    ("BRIDGE_QUOTA_CACHE_MIN_TTL_S", 60.0), ("BRIDGE_QUOTA_CACHE_LOCK_TIMEOUT_S", 0.5),
])
def test_invalid_cache_env_uses_safe_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    value: str, setting: str, expected: float,
) -> None:
    from core import quarantine_cache_sync as sync

    monkeypatch.setenv(setting, value)
    actual = sync.cooldown_floor() if setting.endswith("MIN_TTL_S") else sync._lock_timeout_s()
    assert actual == expected
    assert setting in caplog.text


@pytest.mark.parametrize("value", ["0", "0.125"])
def test_valid_cache_env_is_honored(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from core import quarantine_cache_sync as sync

    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_MIN_TTL_S", value)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_LOCK_TIMEOUT_S", value)
    assert sync.cooldown_floor() == float(value)
    assert sync._lock_timeout_s() == float(value)


def test_missing_retry_uses_configured_default() -> None:
    rules = QuotaRules.from_config(env={"BRIDGE_QUOTA_COOLDOWN_DEFAULT_S": "123"})
    assert classify_429({}, b"usage_limit_reached", rules).reset_s == 123


def test_route_and_preflight_share_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(tmp_path / "quota.json"))
    tracker, clock = _make_tracker(tmp_path, resolver=lambda _: "claude-p")
    tracker.record_start_failure("m", "quota", 120, transport="claude-p-bridge-http")
    assert tracker.get_model_status("m")["state"] == "QUARANTINE"
    cache_path = tmp_path / "quota.json"
    entry = json.loads(cache_path.read_text())["m@claude-p"]
    assert entry["expires_at"] - clock[0] == pytest.approx(120)
    cache_path.unlink()
    tracker.get_model_status("m")
    assert not cache_path.exists()
    clock[0] += 121
    tracker.tick_now()
    status = tracker.get_model_status("m")
    assert tracker.allow_probe_if_reserved("m", status, request_id="probe")
    tracker.record_start_failure("m", "quota", 120, transport="claude-p-bridge-http", request_id="probe")
    assert tracker.get_model_status("m")["state"] == "QUARANTINE"
    assert tracker.resolve_pair_key("m|claude-p-bridge-http") == "m|claude-p"


def test_legacy_cache_ttl_and_canonical_mirror() -> None:
    from types import SimpleNamespace

    from core.route_attempts import RouteRefusal
    from core.route_cb_legacy import apply_quota_429

    calls: list[tuple[str, float]] = []

    class Cache:
        def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
            calls.append((model_id, ttl_s))

    result = apply_quota_429(
        RouteRefusal(429, (), b"quota"), SimpleNamespace(reset_s=1, reason="quota"),
        SimpleNamespace(_QUOTA_CB_CACHE=Cache()), "claude-p-bridge-http",
    )
    assert calls == [("claude-p-bridge-http", 60), ("claude-p", 60)]
    assert ("Retry-After", "60") in result.response_headers


def test_mirror_injected_cache_and_shadow(tmp_path: Path) -> None:
    from core.quarantine_cache_sync import mirror_quarantine

    calls: list[tuple[str, float]] = []

    class Cache:
        def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
            calls.append((model_id, ttl_s))

    record = {"state": "QUARANTINE", "quarantine_until": 200.0}
    mirror_quarantine("m|custom-bridge-http", record, 100, "shadow", Cache())
    mirror_quarantine("m|custom-bridge-http", record, 201, "enforcing", Cache())
    assert calls == []
    mirror_quarantine("m|custom-bridge-http", record, 100, "enforcing", Cache())
    assert calls == [("m@custom", 100)]


def test_mirror_file_without_importing_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.quarantine_cache_sync import mirror_quarantine

    path = tmp_path / "quota.json"
    path.write_text(json.dumps({
        "live": {"expires_at": 300, "reason": "existing"},
        "expired": {"expires_at": 100, "reason": "old"},
    }))
    path.chmod(0o600)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    monkeypatch.delitem(sys.modules, "server", raising=False)
    record = {"state": "QUARANTINE", "quarantine_until": 200.0}

    mirror_quarantine("m|custom-bridge-http", record, 100, "enforcing")

    assert "server" not in sys.modules
    assert json.loads(path.read_text()) == {
        "live": {"expires_at": 300, "reason": "existing"},
        "m@custom": {"expires_at": 200, "reason": "quarantine_v2"},
    }
    assert path.stat().st_mode & 0o777 == 0o600
    assert set(tmp_path.glob("quota.json*")) == {path, path.with_name(path.name + ".lock")}


def test_status_is_read_only_and_outcome_mirrors_outside_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    from core import quarantine_cache_sync as sync
    from core import quarantine_v2_adapter as adapter

    path = tmp_path / "quota.json"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    tracker, _ = _make_tracker(tmp_path)
    original = sync.mirror_quarantine
    with ThreadPoolExecutor(max_workers=1) as pool:
        def mirror(*args: object, state_dir: Path | None = None) -> None:
            assert pool.submit(lambda: tracker.mode).result(timeout=5) == "enforcing"
            original(*args, state_dir=state_dir)

        monkeypatch.setattr(adapter, "mirror_quarantine", mirror)
        tracker.record_start_failure("m", "quota", 120)
    assert "m@bridge" in json.loads(path.read_text())
    replace = Mock(side_effect=AssertionError("status wrote a file"))
    file_mirror = Mock(side_effect=AssertionError("status mirrored quota"))
    monkeypatch.setattr(sync.os, "replace", replace)
    monkeypatch.setattr(sync, "_record_file_429", file_mirror)
    assert tracker.get_model_status("m")["state"] == "QUARANTINE"
    replace.assert_not_called()
    file_mirror.assert_not_called()


@pytest.mark.parametrize("second_scope,first_ttl,second_ttl", [
    ("B", 100, 200), ("A", 100, 200), ("A", 200, 100),
])
def test_concurrent_file_writers_preserve_scopes_and_maximum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    second_scope: str, first_ttl: float, second_ttl: float,
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    first_read, second_attempt = threading.Event(), threading.Event()
    load, flock = sync._live_entries, sync.fcntl.flock

    def locked(fd: int, operation: int) -> None:
        assert sync.os.fstat(fd).st_ino == path.with_name(path.name + ".lock").stat().st_ino
        if first_read.is_set():
            second_attempt.set()
        flock(fd, operation)

    def read(cache_path: Path, now: float) -> dict[str, object]:
        if not first_read.is_set():
            first_read.set()
            assert second_attempt.wait(timeout=5)
        return load(cache_path, now)

    monkeypatch.setattr(sync.fcntl, "flock", locked)
    monkeypatch.setattr(sync, "_live_entries", read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(sync._record_file_429, path, "A", first_ttl, "quota", 100)
        assert first_read.wait(timeout=5)
        second = pool.submit(sync._record_file_429, path, second_scope, second_ttl, "quota", 100)
        first.result(timeout=5)
        second.result(timeout=5)
    data = json.loads(path.read_text())
    expected = {"A": {"expires_at": 100 + first_ttl, "reason": "quota"}}
    expected[second_scope] = {"expires_at": 100 + max(first_ttl if second_scope == "A" else 0, second_ttl), "reason": "quota"}
    assert data == expected


def test_foreign_schema_entries_survive_mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.quarantine_cache_sync import mirror_quarantine

    path = tmp_path / "quota.json"
    foreign = {"legacy": {"until": 123}, "bool": {"expires_at": True}, "text": "unknown",
               "string": {"expires_at": "100"}, "null": None}
    path.write_text(json.dumps({**foreign, "expired": {"expires_at": 100}}))
    path.chmod(0o600)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    mirror_quarantine("m|custom", {"state": "QUARANTINE", "quarantine_until": 200}, 100, "enforcing")
    assert json.loads(path.read_text()) == {
        **foreign, "m@custom": {"expires_at": 200, "reason": "quarantine_v2"},
    }


def test_write_failure_is_logged_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    path.write_text('{"legacy": {"until": 123}}')
    path.chmod(0o600)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))

    def fail_replace(*args: object) -> None:
        raise PermissionError("write denied")

    monkeypatch.setattr(sync.os, "replace", fail_replace)
    before = sync.get_mirror_failure_count()
    sync.mirror_quarantine("m|custom", {"state": "QUARANTINE", "quarantine_until": 200}, 100, "enforcing")
    assert sync.get_mirror_failure_count() == before + 1
    assert "quota cache mirror failed for m@custom: write denied" in caplog.text
    assert json.loads(path.read_text()) == {"legacy": {"until": 123}}
    assert set(tmp_path.glob("quota.json*")) == {path, path.with_name(path.name + ".lock")}


@pytest.mark.parametrize("case", ["fresh", "missing_lock", "stale", "invalid_static", "invalid_ledger"])
def test_status_never_creates_locks_or_appends_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    import os
    from unittest.mock import Mock

    from core.quarantine_machine import preflight

    tracker, clock = _make_tracker(tmp_path)
    state_dir = tmp_path / "qv2-state"
    if case != "fresh":
        tracker.record_start_failure("m", "quota", 120)
    if case == "missing_lock":
        (state_dir / "ledger-v2.lock").unlink()
    if case == "stale":
        clock[0] += 100000
    if case == "invalid_static":
        (state_dir / "hard-exclude.json").write_text("invalid")
    if case == "invalid_ledger":
        (state_dir / "ledger-v2.json").write_text("invalid")
    before = {p.name: p.read_bytes() for p in state_dir.iterdir() if p.is_file()}
    journal = Mock(side_effect=AssertionError("status appended journal"))
    monkeypatch.setattr(preflight, "append_journal", journal)
    original_open = os.open

    def read_only_open(path: str, flags: int, mode: int = 0o777, **kwargs: object) -> int:
        assert not flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND)
        return original_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", read_only_open)
    status = tracker.get_model_status("m")
    assert status["reason"] == {"stale": "TICK_STALE", "invalid_static": "HARD_EXCLUDE_UNVERIFIED",
                                "invalid_ledger": "READ_ERROR"}.get(case, "ALLOWED" if case == "fresh" else "QUARANTINED")
    assert before == {p.name: p.read_bytes() for p in state_dir.iterdir() if p.is_file()}
    journal.assert_not_called()


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o660, 0o666])
def test_cache_permissions_do_not_launder_poison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: int,
) -> None:
    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    poison = b'{"victim@claude-p": {"expires_at": 9999999999, "reason": "poison"}}'
    path.write_bytes(poison)
    path.chmod(mode)
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    before = sync.get_mirror_failure_count()
    sync.mirror_quarantine("m|claude-p", {"state": "QUARANTINE", "quarantine_until": 200}, 100, "enforcing")
    if mode == 0o600:
        assert json.loads(path.read_text())["m@claude-p"]["expires_at"] == 200
        assert sync.get_mirror_failure_count() == before
    else:
        assert path.read_bytes() == poison
        assert stat.S_IMODE(path.stat().st_mode) == mode
        assert sync.get_mirror_failure_count() == before + 1
        assert "untrusted quota cache file" in caplog.text


class _DeadlineCache:
    def __init__(self) -> None:
        self.until = 0.0

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
        self.until = 100 + ttl_s


@pytest.mark.parametrize("memory", [False, True])
def test_delayed_mirror_refreshes_authority_and_allows_shortening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory: bool,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from core import quarantine_cache_sync as sync

    path, state_dir = tmp_path / "quota.json", tmp_path / "qv2-state"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    _make_tracker(tmp_path)
    cache = _DeadlineCache() if memory else None
    old = make_default_record("m|claude-p")
    old.update(state="QUARANTINE", quarantine_until=120, last_event_at=100)
    _persist_records(tmp_path, [old])
    paused, resume = Event(), Event()
    def delayed() -> None:
        paused.set()
        assert resume.wait(5)
        sync.mirror_quarantine("m|claude-p", old, 100, "enforcing", cache, state_dir)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(delayed)
        try:
            assert paused.wait(5)
            newer = dict(old, quarantine_until=180, last_event_at=101)
            _persist_records(tmp_path, [newer])
            sync.mirror_quarantine("m|claude-p", newer, 100, "enforcing", cache, state_dir)
        finally:
            resume.set()
        pending.result(5)
    assert (cache.until if cache else json.loads(path.read_text())["m@claude-p"]["expires_at"]) == 180
    newer.update(quarantine_until=150, last_event_at=102)
    _persist_records(tmp_path, [newer])
    sync.mirror_quarantine("m|claude-p", old, 100, "enforcing", cache, state_dir)
    assert (cache.until if cache else json.loads(path.read_text())["m@claude-p"]["expires_at"]) == 150


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_mirror_version_rejects_stale_and_permits_shortening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory: bool, explicit: bool,
) -> None:
    from core import quarantine_cache_sync as sync

    path = tmp_path / "quota.json"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    cache = _DeadlineCache() if memory else None
    for until, version, expected in [(180, 2, 180), (120, 1, 180), (150, 3, 150)]:
        record = {"state": "QUARANTINE", "quarantine_until": until}
        if not explicit:
            record["last_event_at"] = version
        sync.mirror_quarantine("m|custom", record, 100, "enforcing", cache, version=version if explicit else None)
        assert (cache.until if cache else json.loads(path.read_text())["m@custom"]["expires_at"]) == expected


@pytest.mark.parametrize("floor,expected", [(0.5, "1"), (1.5, "2"), (0, None)])
def test_fractional_retry_after_rounds_up(
    monkeypatch: pytest.MonkeyPatch, floor: float, expected: str | None,
) -> None:
    from types import SimpleNamespace

    from core.route_attempts import RouteRefusal
    from core.route_cb_legacy import apply_quota_429

    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_MIN_TTL_S", str(floor))
    cache = _DeadlineCache()
    result = apply_quota_429(RouteRefusal(429, (), b"quota"), SimpleNamespace(reset_s=0, reason="quota"),
                             SimpleNamespace(_QUOTA_CB_CACHE=cache), "m")
    assert cache.until == 100 + floor
    assert dict(result.response_headers).get("Retry-After") == expected


@pytest.mark.parametrize("state", ["LIVE", "GRACE"])
@pytest.mark.parametrize("memory", [False, True])
def test_fresh_non_quarantine_record_does_not_publish_stale_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, memory: bool,
) -> None:
    from core import quarantine_cache_sync as sync

    _make_tracker(tmp_path)
    fresh = make_default_record("m|custom")
    fresh.update(state=state)
    _persist_records(tmp_path, [fresh])
    path = tmp_path / "quota.json"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    cache = _DeadlineCache() if memory else None
    sync.mirror_quarantine("m|custom", {"state": "QUARANTINE", "quarantine_until": 200},
                           100, "enforcing", cache, tmp_path / "qv2-state")
    assert cache.until == 0 if cache else not path.exists()


def test_real_quota_cache_allows_authoritative_shortening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server
    from core.quarantine_cache_sync import mirror_quarantine

    monkeypatch.setattr(server.time, "time", lambda: 100.0)
    cache = server.QuotaCircuitBreakerCache(tmp_path / "quota.json")
    for until, version in [(180, 2), (120, 1), (150, 3)]:
        mirror_quarantine("m|custom", {"state": "QUARANTINE", "quarantine_until": until},
                           100, "enforcing", cache, version=version)
        assert cache.entries["m@custom"]["expires_at"] == (180 if version < 3 else 150)


def test_file_versions_fence_separate_processes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    path = tmp_path / "quota.json"
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
    script = (
        'import sys; from core.quarantine_cache_sync import mirror_quarantine; '
        'mirror_quarantine("m|custom", {"state": "QUARANTINE", '
        '"quarantine_until": float(sys.argv[1])}, 100, "enforcing", version=float(sys.argv[2]))'
    )
    for until, version, expected in [(180, 2, 180), (120, 1, 180), (150, 3, 150)]:
        subprocess.run([sys.executable, "-c", script, str(until), str(version)], check=True, timeout=5)
        entry = json.loads(path.read_text())["m@custom"]
        assert entry["expires_at"] == expected
        assert entry["mirror_version"] == max(2, version)
