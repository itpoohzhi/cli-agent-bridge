"""Deterministic FP05/FP08/FP09 contracts, using isolated files and injected probes."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import socket
import stat
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from core.config_validator import validate
from core.fp08_quarantine_cleanup import _assert_not_sq_checkpoint, run_fp08
from core.fp09_catalog_cleanup import _assert_catalog_lock_only, run_fp09
from core.quarantine_machine.ledger import validate_ledger_data
from core.shared_state_gate import MutationGateConfig, QuiescencePolicy, SharedStateMutationGate, SystemProbes
from core.shared_state_lease import ActiveLeaseError, QuiescenceViolationError, acquire_lease, release_lease


def _probes(*, env: dict[str, str] | None = None, lsof: tuple[int, ...] = (),
            writers: tuple[str, ...] = (), sleep_fn: Callable[[float], None] = lambda _: None) -> SystemProbes:
    return SystemProbes(lambda _: 4242, lambda _pid, _prefixes: env or {},
                        lambda _paths, _own: lsof, lambda _parts, _own: writers, sleep_fn)


def _common(tmp_path: Path) -> dict[str, Any]:
    return dict(port_file=None, backup_dir=tmp_path / "backup", session_id="s", actor="tests",
                ttl_s=60.0, quiet_window_s=0.1, lock_wait_s=0.0, lock_poll_s=0.01, probes=_probes())


def _gate(tmp_path: Path, target: Path, probes: SystemProbes | None = None) -> SharedStateMutationGate:
    port = tmp_path / "port.txt"
    port.write_text("9882")
    policy = QuiescencePolicy(port, ("BRIDGE_QUARANTINE_V2_ENABLED",),
                             (("BRIDGE_QUARANTINE_V2_ENABLED", "false"),), ("fleet_compile.py",),
                             0.1, (target.with_suffix(".lock"),), 0.0, 0.01)
    config = MutationGateConfig(tmp_path / "lease.json", tmp_path / "backup", "tests", "s", "test", 60, policy)
    return SharedStateMutationGate(config, probes or _probes())


@pytest.fixture
def target(tmp_path: Path) -> Path:
    path = tmp_path / "state.json"
    path.write_bytes(b"old")
    path.chmod(0o640)
    return path


def _journal(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "backup/change-journal.jsonl").read_text().splitlines()[-1])


def _record(key: str, until: float) -> dict[str, Any]:
    model, transport = key.split("|")
    return dict(key=key, model=model, transport=transport, state="QUARANTINE", escalation_level=0,
                quarantine_until=until, amnesty_at=None, probe_locked_until=None, probe_attempted_at=None,
                probe_count=0, probe_extensions=0, healthy_streak=0, last_ok_at=None, last_event_at=None,
                grace_started_at=None, landing_due_at=None, fail_timestamps=[], sparse_fail_timestamps=[],
                legacy=False, legacy_fails=None)


def _schema_path() -> Path:
    return Path(__file__).resolve().parents[1] / "providers.d/_schema/catalog-lock.schema.json"


def test_lease_precedes_quiescence_and_artifacts(tmp_path: Path, target: Path) -> None:
    gate = _gate(tmp_path, target)
    observed: list[bool] = []
    gate.probes = replace(gate.probes, sleep_fn=lambda _: observed.append(gate.config.lease_path.exists()))
    report = gate.run((target,), lambda _: {target: b"new"}, lambda _: {"status": "ok"})
    assert observed == [True] and report.lease_before_quiescence
    assert report.lease_acquired_mono_ns < report.quiescence_checked_mono_ns
    assert report.sha256_before[str(target)] == hashlib.sha256(b"old").hexdigest()
    assert report.sha256_after[str(target)] == hashlib.sha256(b"new").hexdigest()
    backup = tmp_path / "backup"
    manifest = json.loads((backup / "backup-manifest.json").read_bytes())
    assert manifest["files"][0]["sha256"] == report.sha256_before[str(target)]
    assert (backup / "SHA256SUMS").read_text() == f'{hashlib.sha256(b"old").hexdigest()}  state.json\n'
    assert (backup / "state.json").read_bytes() == b"old"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in backup.iterdir())
    assert _journal(tmp_path)["lease_id"] == report.lease_id and report.lease_released
    assert not gate.config.lease_path.exists()


@pytest.mark.parametrize(("expired", "alive"), [(False, True), (False, False), (True, True), (True, False)])
def test_stale_recovery_requires_both_conditions(tmp_path: Path, target: Path, expired: bool, alive: bool) -> None:
    lease = tmp_path / "lease.json"
    expiry = datetime.now(timezone.utc) + timedelta(seconds=-60 if expired else 60)
    original = json.dumps(dict(lease_id="foreign", pid=os.getpid(), host=socket.gethostname(), expires_at_utc=expiry.isoformat()))
    lease.write_text(original)
    kwargs = dict(actor="tests", session_id="s", operation="test", targets=(target,),
                  backup_dir=tmp_path / "backup", ttl_s=60.0, pid_alive_fn=lambda _: alive)
    if expired and not alive:
        handle = acquire_lease(lease, **kwargs)
        assert handle.stale_recovered and release_lease(handle)
    else:
        with pytest.raises(ActiveLeaseError):
            acquire_lease(lease, **kwargs)
        assert lease.read_text() == original
    assert target.read_bytes() == b"old"


def test_foreign_active_lease_blocks_gate(tmp_path: Path, target: Path) -> None:
    gate = _gate(tmp_path, target)
    handle = acquire_lease(gate.config.lease_path, actor="foreign", session_id="s", operation="test",
                           targets=(target,), backup_dir=tmp_path / "backup", ttl_s=60)
    with pytest.raises(ActiveLeaseError):
        gate.run((target,), lambda _: {target: b"new"}, lambda _: {})
    assert target.read_bytes() == b"old" and gate.config.lease_path.exists()
    assert release_lease(handle)


@pytest.mark.parametrize("probes", [_probes(env={"BRIDGE_QUARANTINE_V2_ENABLED": "1"}),
                                    _probes(lsof=(999999,)), _probes(writers=("fleet_compile.py",))])
def test_quiescence_failures(tmp_path: Path, target: Path, probes: SystemProbes) -> None:
    gate = _gate(tmp_path, target, probes)
    with pytest.raises(QuiescenceViolationError):
        gate.run((target,), lambda _: {target: b"new"}, lambda _: {})
    assert target.read_bytes() == b"old" and not gate.config.lease_path.exists()


def test_quiet_window_drift(tmp_path: Path, target: Path) -> None:
    gate = _gate(tmp_path, target, _probes(sleep_fn=lambda _: target.write_bytes(b"drift")))
    with pytest.raises(QuiescenceViolationError):
        gate.run((target,), lambda _: {target: b"new"}, lambda _: {})
    assert target.read_bytes() == b"drift" and not gate.config.lease_path.exists()


def test_post_check_failure_rolls_back_all_files(tmp_path: Path, target: Path) -> None:
    second = tmp_path / "second.json"
    second.write_bytes(b"second")

    def fail(_backups: dict[Path, Path]) -> dict[str, object]:
        assert target.read_bytes() == second.read_bytes() == b"changed"
        raise RuntimeError("post-check failed")

    with pytest.raises(RuntimeError, match="post-check failed"):
        _gate(tmp_path, target).run((target, second), lambda _: {target: b"changed", second: b"changed"}, fail)
    assert target.read_bytes() == b"old" and second.read_bytes() == b"second"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    report = _journal(tmp_path)
    assert report["rollback_performed"] is True and report["lease_released"] is True
    assert report["sha256_before"] == report["sha256_after"]


def test_transform_drift_is_rejected(tmp_path: Path, target: Path) -> None:
    def drift(_raw: dict[Path, bytes]) -> dict[Path, bytes]:
        target.write_bytes(b"foreign")
        return {target: b"new"}

    with pytest.raises(QuiescenceViolationError):
        _gate(tmp_path, target).run((target,), drift, lambda _: {})
    assert target.read_bytes() == b"foreign"


@pytest.mark.parametrize(("journal", "kept"), [
    (b'{"ts":1}\r\n{"ts":99}\n{"ts":2}\n{"ts":99}', b'{"ts":1}\r\n{"ts":2}\n'),
    (b'{"ts":99}\n', b''), (b'', b''),
    (b'null\n{"ts":true}\n{"ts":"99"}\n{"ts":99}\n', b'null\n{"ts":true}\n{"ts":"99"}\n'),
])
def test_fp08_end_to_end(tmp_path: Path, journal: bytes, kept: bytes) -> None:
    quarantine = tmp_path / "quarantine"
    quarantine.mkdir()
    expired, future = "expired|test", "future|test"
    ledger = dict(schema_version=2, meta={}, records={expired: _record(expired, 98), future: _record(future, 100)})
    lp, jp = quarantine / "ledger-v2.json", quarantine / "journal.jsonl"
    lp.write_text(json.dumps(ledger))
    jp.write_bytes(journal)
    jp.chmod(0o640)
    report = run_fp08(quarantine_dir=quarantine, sentinel_ts=99, now_ts=99, **_common(tmp_path))
    result = json.loads(lp.read_bytes())
    validate_ledger_data(result)
    assert set(result["records"]) == {future}
    assert result["meta"]["health_source_of_truth"] == "sq-checkpoint"
    assert result["meta"]["decommissioned_by"] == "FP08"
    assert jp.read_bytes() == kept
    assert stat.S_IMODE(jp.stat().st_mode) == 0o640
    assert (tmp_path / "backup/journal.jsonl").read_bytes() == journal
    assert not report.rollback_performed


@pytest.mark.parametrize("name", ["sq-checkpoint", "sq-quota.json", "429-cache/x"])
def test_fp08_protected_paths(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="protected SQ checkpoint"):
        run_fp08(quarantine_dir=tmp_path / name, sentinel_ts=99, **_common(tmp_path))
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / name)
    with pytest.raises(ValueError):
        _assert_not_sq_checkpoint((alias,))


def test_fp08_invalid_journal_preserves_both_files(tmp_path: Path) -> None:
    quarantine = tmp_path / "quarantine"
    quarantine.mkdir()
    lp, jp = quarantine / "ledger-v2.json", quarantine / "journal.jsonl"
    original = b'{"schema_version":2,"meta":{},"records":{}}'
    lp.write_bytes(original)
    jp.write_bytes(b'{"ts":1}\ninvalid\n')
    with pytest.raises(ValueError):
        run_fp08(quarantine_dir=quarantine, sentinel_ts=99, **_common(tmp_path))
    assert lp.read_bytes() == original and jp.read_bytes() == b'{"ts":1}\ninvalid\n'


def test_fp09_end_to_end_real_schema(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.lock.json"
    models = {"no-family": dict(status="quarantine", quorum_eligible=True),
              "owned": dict(status="quarantine", quorum_eligible=False, family="test", family_source="owned_by"),
              "unknown": dict(status="quarantine", family="test", family_source="unknown"),
              "healthy": dict(status="confirmed", quorum_eligible=True)}
    original = dict(schema="catalog-lock/1", compiler_version=1, fleet_sha256="a" * 64, inputs={}, models=models)
    catalog.write_text(json.dumps(original))
    report = run_fp09(catalog_lock=catalog, schema_path=_schema_path(), adr_ref="docs/adr/0029.md",
                      sq_checkpoint_ref="sq-quota.json.sq-checkpoint", **_common(tmp_path))
    result = json.loads(catalog.read_bytes())
    assert set(result) == set(original) and validate(result, json.loads(_schema_path().read_bytes())) == []
    assert result["fleet_sha256"] == original["fleet_sha256"]
    assert all(model["status"] == "confirmed" for model in result["models"].values())
    assert [result["models"][key]["quorum_eligible"] for key in ("no-family", "owned", "unknown")] == [False, True, False]
    assert result["models"]["owned"]["quarantine_archived"]["previous_quorum_eligible"] is False
    assert result["models"]["owned"]["quarantine_archived"]["previous_status"] == "quarantine"
    assert result["inputs"]["health_source_of_truth"]["source_of_truth"] == "sq-checkpoint"
    assert not report.rollback_performed


@pytest.mark.parametrize("name", ["fleet.json", "fleet.compiled.json", "models/catalog.lock.json",
                                 "providers.d/catalog.lock.json", "other.json"])
def test_fp09_rejects_forbidden_paths(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        _assert_catalog_lock_only(tmp_path / name)
    with pytest.raises(ValueError):
        run_fp09(catalog_lock=tmp_path / name, schema_path=_schema_path(), adr_ref="adr",
                 sq_checkpoint_ref="checkpoint", **_common(tmp_path))



def test_native_flock_contention_is_closed(tmp_path: Path, target: Path) -> None:
    gate = _gate(tmp_path, target)
    with target.with_suffix(".lock").open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ActiveLeaseError):
            gate.run((target,), lambda _: {target: b"new"}, lambda _: {})
    assert target.read_bytes() == b"old" and not gate.config.lease_path.exists()


def test_failure_after_second_rename_restores_all(tmp_path: Path, target: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    import core.shared_state_gate as module
    from core.shared_state_lease import atomic_replace_bytes

    second = tmp_path / "second.json"
    second.write_bytes(b"second")
    calls: list[Path] = []

    def fail_after_rename(path: Path, payload: bytes, mode: int) -> None:
        atomic_replace_bytes(path, payload, mode)
        calls.append(path)
        if calls == [target, second]:
            raise OSError("directory fsync failed")

    monkeypatch.setattr(module, "atomic_replace_bytes", fail_after_rename)
    with pytest.raises(OSError, match="directory fsync failed"):
        _gate(tmp_path, target).run((target, second), lambda _: {target: b"new", second: b"new"}, lambda _: {})
    assert target.read_bytes() == b"old" and second.read_bytes() == b"second"
    assert _journal(tmp_path)["rollback_performed"] is True


def test_lease_release_verifies_identity(tmp_path: Path, target: Path) -> None:
    lease = tmp_path / "lease.json"
    handle = acquire_lease(lease, actor="tests", session_id="s", operation="test",
                           targets=(target,), backup_dir=tmp_path / "backup", ttl_s=60)
    data = json.loads(lease.read_bytes())
    data["lease_id"] = "foreign"
    lease.write_text(json.dumps(data))
    assert not release_lease(handle) and lease.exists()
