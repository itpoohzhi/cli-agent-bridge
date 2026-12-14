"""Cycle 2 regressions for shared-state safety and accurate audit evidence."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import core.shared_state_gate as gate_module
import core.shared_state_lease as lease_module
import core.shared_state_probes as probes_module
from core.fp09_catalog_cleanup import Fp09Config, _archive, _post_check
from core.shared_state_gate import MutationGateConfig, QuiescencePolicy, SharedStateMutationGate
from core.shared_state_lease import (
    ActiveLeaseError, LeaseHandle, MutationGateError, QuiescenceViolationError, RollbackError,
    acquire_lease, atomic_replace_bytes, release_lease, snapshot_regular_file,
)
from core.shared_state_probes import SystemProbes, default_system_probes


def _acquire(path: Path) -> LeaseHandle:
    return acquire_lease(path, actor="test", session_id="cycle2", operation="test",
                         targets=(), backup_dir=path.parent / "backup", ttl_s=60)


def _expired(path: Path, host: str | None = None) -> None:
    path.write_text(json.dumps(dict(lease_id="expired", pid=99999999,
        host=host or socket.gethostname(),
        expires_at_utc=(datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat())))


def _gate(tmp: Path) -> SharedStateMutationGate:
    policy = QuiescencePolicy(None, ("BRIDGE_",), (), (), 0, (), 0, 0.01)
    probes = SystemProbes(lambda _: None, lambda _p, _s: {}, lambda _p, _i: (),
                          lambda _s, _i: (), lambda _: None)
    return SharedStateMutationGate(MutationGateConfig(tmp / "lease", tmp / "backup",
                                    "test", "cycle2", "test", 60, policy), probes)


def _journal(gate: SharedStateMutationGate) -> dict[str, object]:
    return json.loads((gate.config.backup_dir / "change-journal.jsonl").read_text())


def test_writers_full_command() -> None:
    args = [sys.executable, "-c", "import sys; sys.stdin.read()", "x" * 200, "fleet_compile.py"]
    process = subprocess.Popen(args, stdin=subprocess.PIPE)
    try:
        writers = default_system_probes().list_matching_writers(("fleet_compile.py",), os.getpid())
        assert any("x" * 200 + " fleet_compile.py" in command for command in writers)
    finally:
        process.terminate()
        process.communicate()


def test_empty_writers_avoids_ps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probes_module, "_run_probe", lambda *_a, **_kw: pytest.fail("ps invoked"))
    assert default_system_probes().list_matching_writers((), os.getpid()) == ()


def test_stale_recovery_serialized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "lease"
    _expired(path)
    at_unlink, contender = threading.Event(), threading.Event()
    unlink, flock = Path.unlink, lease_module.fcntl.flock
    attempts: list[int] = []

    def tracked_flock(fd: int, operation: int) -> None:
        attempts.append(fd)
        if len(attempts) == 2:
            contender.set()
        flock(fd, operation)

    def paused_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == path and not at_unlink.is_set():
            at_unlink.set()
            assert contender.wait(5)
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(lease_module.fcntl, "flock", tracked_flock)
    monkeypatch.setattr(Path, "unlink", paused_unlink)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_acquire, path)
        assert at_unlink.wait(5)
        second = pool.submit(_acquire, path)
        winner = first.result(timeout=5)
        with pytest.raises(ActiveLeaseError):
            second.result(timeout=5)
    assert json.loads(path.read_text())["lease_id"] == winner.metadata.lease_id
    coord = path.with_name(f".{path.name}.coord.lock")
    inode = coord.stat().st_ino
    assert release_lease(winner) and not path.exists()
    assert coord.stat().st_ino == inode and stat.S_IMODE(coord.stat().st_mode) == 0o600


def test_foreign_host_stale_refused(tmp_path: Path) -> None:
    path = tmp_path / "lease"
    _expired(path, socket.gethostname() + "-foreign")
    original = path.read_bytes()
    with pytest.raises(ActiveLeaseError, match="another host"):
        _acquire(path)
    assert path.read_bytes() == original


def test_stale_disappearance_is_active_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "lease"
    _expired(path)
    monkeypatch.setattr(Path, "unlink", lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(ActiveLeaseError, match="vanished"):
        _acquire(path)


@pytest.mark.parametrize("suffix", ["", "   ", " BRIDGE_VALUE=has spaces BRIDGE_API_KEY=private PATH=/bin"])
def test_bsd_environment_suffix(suffix: str, monkeypatch: pytest.MonkeyPatch) -> None:
    command = "python --BRIDGE_ARG=not-env worker.py"
    monkeypatch.setattr(Path, "exists", lambda _: False)
    monkeypatch.setattr(probes_module, "_run_probe", lambda args: command + (suffix if "eww" in args else ""))
    if not suffix.strip():
        with pytest.raises(QuiescenceViolationError, match="environment unreadable"):
            probes_module._filtered_env(42, ("BRIDGE_",))
    else:
        assert probes_module._filtered_env(42, ("BRIDGE_",)) == {
            "BRIDGE_VALUE": "has spaces", "BRIDGE_API_KEY": "private"}


def test_live_self_environment() -> None:
    assert default_system_probes().read_filtered_env(os.getpid(), ("PATH",))["PATH"] == os.environ["PATH"]


@pytest.mark.parametrize("payload", [b"", PermissionError("denied")])
def test_proc_environment_unreadable(payload: bytes | PermissionError, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "exists", lambda _: True)

    def read(_path: Path) -> bytes:
        if isinstance(payload, PermissionError):
            raise payload
        return payload

    monkeypatch.setattr(Path, "read_bytes", read)
    with pytest.raises(QuiescenceViolationError, match="environment unreadable"):
        probes_module._filtered_env(42, ("BRIDGE_",))


def test_symlink_parent_refused_before_mutation(tmp_path: Path) -> None:
    real, alias = tmp_path / "real", tmp_path / "alias"
    real.mkdir()
    alias.symlink_to(real, target_is_directory=True)
    target = alias / "state"
    target.write_bytes(b"old")
    before = hashlib.sha256(target.read_bytes()).hexdigest()
    with pytest.raises(OSError):
        atomic_replace_bytes(target, b"new", 0o640)
    gate = _gate(tmp_path)
    with pytest.raises(OSError) as caught:
        gate.run((target,), lambda _: {target: b"new"}, lambda _: {})
    assert not isinstance(caught.value, RollbackError)
    assert hashlib.sha256(target.read_bytes()).hexdigest() == before
    assert list(real.iterdir()) == [real / "state"]
    assert _journal(gate)["rollback_performed"] is False


@pytest.mark.parametrize("failure", ["drift", "rollback", "mode", "expiry"])
def test_failure_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    target = tmp_path / "state"
    target.write_bytes(b"old")
    gate = _gate(tmp_path)

    def transform(_raw: dict[Path, bytes]) -> dict[Path, bytes]:
        if failure == "drift":
            target.write_bytes(b"foreign")
        if failure == "expiry":
            monkeypatch.setattr(gate_module, "datetime", ExpiredClock)
        return {target: b"new"}

    def post_check(_backups: dict[Path, Path]) -> dict[str, object]:
        if failure == "mode":
            target.chmod(0o777)
            return {}
        raise ValueError("post-check")

    if failure == "rollback":
        monkeypatch.setattr(gate, "_rollback", lambda *_a: (_ for _ in ()).throw(RollbackError("restore failed")))
    with pytest.raises((MutationGateError, ValueError)):
        gate.run((target,), transform, post_check)
    record = _journal(gate)
    assert record["rollback_performed"] is (failure == "mode")
    if failure == "rollback":
        details = record["details"]
        assert isinstance(details, dict) and "rollback_error" in details
    if failure in ("mode", "expiry"):
        assert target.read_bytes() == b"old"


class ExpiredClock(datetime):
    @classmethod
    def now(cls, tz: timezone | None = None) -> datetime:
        return datetime.now(tz) + timedelta(days=1)


def test_early_failure_journal_cannot_mask_primary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "state"
    target.write_bytes(b"old")
    gate = _gate(tmp_path)
    gate.probes = replace(gate.probes, list_open_pids=lambda _p, _i: (42,))
    monkeypatch.setattr(gate_module, "append_audit_journal", lambda *_a: (_ for _ in ()).throw(OSError("audit")))
    with pytest.raises(QuiescenceViolationError, match="foreign file users") as caught:
        gate.run((target,), lambda _: {}, lambda _: {})
    assert not gate.config.backup_dir.exists()
    assert "audit journal failed" in caught.value.__notes__[0]


def test_lsof_empty_result(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert "-w" in args
        return subprocess.CompletedProcess(args, 1, "", "")
    monkeypatch.setattr(probes_module.subprocess, "run", run)
    assert probes_module._listener(9882) is None
    assert probes_module._open_pids((Path("state"),), os.getpid()) == ()


def test_fp09_validation_and_top_level_keys(tmp_path: Path) -> None:
    target, backup = tmp_path / "catalog.lock.json", tmp_path / "original"
    config = Fp09Config(target, tmp_path / "schema", "adr", "sq", "now")
    payload = b'{"fleet_sha256":"abc","inputs":{},"models":{}}'
    schema: dict[str, object] = {"type": "object", "properties": {
        "inputs": {"type": "object", "additionalProperties": False}}}
    with pytest.raises(MutationGateError, match="schema violations"):
        _archive(payload, config, schema)
    backup.write_bytes(payload)
    target.write_bytes(payload[:-1] + b',"unexpected":true}')
    with pytest.raises(MutationGateError, match="top-level keys"):
        _post_check(config, {target: backup}, {})


def test_snapshot_ignores_atime_but_detects_ns_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "state"
    target.write_bytes(b"old")
    baseline = snapshot_regular_file(target)
    lstat = Path.lstat

    def atime_only(path: Path) -> os.stat_result:
        value = lstat(path)
        changed = list(value)
        changed[7] = value.st_atime + 1
        return os.stat_result(changed, {"st_mtime_ns": value.st_mtime_ns,
                                      "st_ctime_ns": value.st_ctime_ns})

    monkeypatch.setattr(Path, "lstat", atime_only)
    assert snapshot_regular_file(target) == baseline
    monkeypatch.setattr(Path, "lstat", lstat)
    value = target.stat()
    os.utime(target, ns=(value.st_atime_ns, value.st_mtime_ns + 1))
    assert snapshot_regular_file(target) != baseline


def test_unreadable_backend_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _gate(tmp_path)
    port = tmp_path / "port"
    port.write_text("9882")
    policy = replace(gate.config.quiescence, port_file=port,
                     required_env_values=(("BRIDGE_QUARANTINE_V2_ENABLED", "false"),))
    gate.config = replace(gate.config, quiescence=policy)
    gate.probes = replace(gate.probes, resolve_listener_pid=lambda _: 42,
                         read_filtered_env=probes_module._filtered_env)
    monkeypatch.setattr(Path, "exists", lambda _: False)
    monkeypatch.setattr(probes_module, "_run_probe", lambda _: "worker --BRIDGE_QUARANTINE_V2_ENABLED=0")
    with pytest.raises(QuiescenceViolationError, match="environment unreadable"):
        gate._backend_evidence()


def test_secret_policy_precedes_evidence_redaction(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    port, target = tmp_path / "port", tmp_path / "state"
    port.write_text("9882")
    target.write_bytes(b"old")
    policy = replace(gate.config.quiescence, port_file=port,
                     required_env_values=(("BRIDGE_API_KEY", "allowed-private"),))
    gate.config = replace(gate.config, quiescence=policy)
    gate.probes = replace(gate.probes, resolve_listener_pid=lambda _: 42,
                         read_filtered_env=lambda _p, _s: {"BRIDGE_API_KEY": "allowed-private"})
    report = gate.run((target,), lambda _: {target: b"new"}, lambda _: {})
    assert report.quiescence.filtered_env == {"BRIDGE_API_KEY": "<redacted>"}
    assert "allowed-private" not in (gate.config.backup_dir / "change-journal.jsonl").read_text()
