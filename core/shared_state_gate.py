"""Executable FP05 shared-state mutation transaction."""
from __future__ import annotations

import math
import os
import stat
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from core.shared_state_lease import (
    ActiveLeaseError, FileBaseline, LeaseHandle, MutationGateError, NativeLockBundle, QuiescenceViolationError,
    RollbackError, acquire_lease, acquire_native_flocks, atomic_replace_bytes, release_lease,
    snapshot_regular_file,
)
from core.shared_state_probes import (
    QuiescenceEvidence, QuiescencePolicy, SystemProbes, append_audit_journal,
    create_backups, default_system_probes, read_regular_file_checked,
)

__all__ = ["MutationAuditReport", "MutationGateConfig", "QuiescenceEvidence", "QuiescencePolicy",
           "SharedStateMutationGate", "SystemProbes", "default_system_probes"]
Transform = Callable[[dict[Path, bytes]], dict[Path, bytes]]
PostCheck = Callable[[dict[Path, Path]], dict[str, object]]


@dataclass(frozen=True, slots=True)
class MutationGateConfig:
    lease_path: Path
    backup_dir: Path
    actor: str
    session_id: str
    operation: str
    ttl_s: float
    quiescence: QuiescencePolicy


@dataclass(frozen=True, slots=True)
class MutationAuditReport:
    operation: str
    lease_id: str
    lease_acquired_at_utc: str
    lease_acquired_mono_ns: int
    quiescence_checked_at_utc: str
    quiescence_checked_mono_ns: int
    lease_before_quiescence: bool
    stale_lease_recovered: bool
    backup_dir: str
    sha256_before: dict[str, str]
    sha256_after: dict[str, str]
    quiescence: QuiescenceEvidence
    post_check_status: str
    rollback_performed: bool
    lease_released: bool
    details: dict[str, object]


@dataclass(slots=True)
class _RunState:
    evidence: QuiescenceEvidence
    baselines: dict[Path, FileBaseline] = field(default_factory=dict)
    sha_after: dict[str, str] = field(default_factory=dict)
    status: str = "not_run"
    details: dict[str, object] = field(default_factory=dict)
    rollback: bool = False


def _report(config: MutationGateConfig, handle: LeaseHandle, state: _RunState,
            released: bool) -> MutationAuditReport:
    e = replace(state.evidence, filtered_env={
        key: ("<redacted>" if any(word in key.upper() for word in
              ("TOKEN", "SECRET", "PASSWORD", "KEY", "CREDENTIAL")) else value)
        for key, value in state.evidence.filtered_env.items()
    })
    return MutationAuditReport(
        config.operation, handle.metadata.lease_id, handle.metadata.acquired_at_utc,
        handle.acquired_mono_ns, e.checked_at_utc, e.checked_mono_ns,
        handle.acquired_mono_ns < e.checked_mono_ns, handle.stale_recovered,
        str(config.backup_dir), {str(p): b.sha256 for p, b in state.baselines.items()},
        state.sha_after, e, state.status, state.rollback, released, state.details,
    )


class SharedStateMutationGate:
    def __init__(self, config: MutationGateConfig, probes: SystemProbes | None = None) -> None:
        self.config = config
        self.probes = probes or default_system_probes()

    def run(self, targets: Sequence[Path], transform: Transform,
            post_check: PostCheck) -> MutationAuditReport:
        targets = tuple(targets)
        if not targets or len(set(targets)) != len(targets):
            raise ValueError("targets must be non-empty and unique")
        c, policy = self.config, self.config.quiescence
        handle = acquire_lease(c.lease_path, actor=c.actor, session_id=c.session_id,
                              operation=c.operation, targets=targets, backup_dir=c.backup_dir,
                              ttl_s=c.ttl_s)
        locks = NativeLockBundle(())
        state = _RunState(QuiescenceEvidence("", 0, None, None, {}, (), (), policy.quiet_window_s, {}, {}))
        try:
            locks = acquire_native_flocks(policy.native_lock_paths, wait_s=policy.lock_wait_s,
                                          poll_s=policy.lock_poll_s)
            self._mutate(targets, transform, post_check, handle, state)
        except BaseException as exc:
            state.details["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            try:
                locks.release_all()
            finally:
                released = release_lease(handle)
                report = _report(c, handle, state, released)
                self._audit(report, sys.exception())
        if not released:
            raise MutationGateError("lease release could not be verified")
        return report

    def _audit(self, report: MutationAuditReport, primary: BaseException | None) -> None:
        directory = self.config.backup_dir
        journal = (directory / "change-journal.jsonl" if directory.is_dir() else
                   directory.with_name(f"{directory.name}.change-journal.jsonl"))
        try:
            append_audit_journal(journal, asdict(report))
        except Exception as exc:
            if primary is None:
                raise
            primary.add_note(f"audit journal failed: {type(exc).__name__}")

    def _mutate(self, targets: Sequence[Path], transform: Transform, post_check: PostCheck,
                handle: LeaseHandle, state: _RunState) -> None:
        state.evidence, state.baselines = self.check_quiescence(handle, targets)
        baselines = state.baselines
        backups = create_backups(self.config.backup_dir, baselines)
        raw = {p: read_regular_file_checked(p, b) for p, b in baselines.items()}
        replacements = transform(raw)
        if set(replacements) - set(targets):
            raise ValueError("transform returned unknown targets")
        replaced: list[Path] = []
        try:
            for path, payload in replacements.items():
                if snapshot_regular_file(path) != baselines[path]:
                    raise QuiescenceViolationError(f"pre-replace drift: {path}")
                if payload != raw[path]:
                    self._replace(path, payload, baselines[path], handle, replaced)
            state.details["post_check"] = post_check(backups)
            snapshots = {p: snapshot_regular_file(p) for p in targets}
            if any(stat.S_IMODE(b.mode) != stat.S_IMODE(baselines[p].mode)
                   for p, b in snapshots.items()):
                raise MutationGateError("target mode changed")
            state.sha_after = {str(p): b.sha256 for p, b in snapshots.items()}
            state.status = "passed"
        except BaseException as exc:
            state.status = "failed"
            self._restore(replaced, backups, baselines, state, exc)
            raise

    @staticmethod
    def _replace(path: Path, payload: bytes, baseline: FileBaseline, handle: LeaseHandle,
                 replaced: list[Path]) -> None:
        if datetime.now(timezone.utc) >= datetime.fromisoformat(handle.metadata.expires_at_utc):
            raise ActiveLeaseError("lease expired before replacement")
        try:
            atomic_replace_bytes(path, payload, baseline.mode)
        except BaseException as exc:
            try:
                if snapshot_regular_file(path) != baseline:
                    replaced.append(path)
            except Exception:
                replaced.append(path)
                exc.add_note("target unavailable after replacement failure")
            raise
        replaced.append(path)

    def _restore(self, replaced: Sequence[Path], backups: dict[Path, Path],
                 baselines: dict[Path, FileBaseline], state: _RunState,
                 primary: BaseException) -> None:
        if replaced:
            try:
                self._rollback(replaced, backups, baselines)
            except RollbackError as exc:
                state.details["rollback_error"] = str(exc)
                raise
            state.rollback = True
        try:
            state.sha_after = {str(p): snapshot_regular_file(p).sha256 for p in baselines}
        except Exception as exc:
            primary.add_note(f"post-failure hashing failed: {type(exc).__name__}")

    @staticmethod
    def _rollback(replaced: Sequence[Path], backups: dict[Path, Path],
                  baselines: dict[Path, FileBaseline]) -> None:
        failures: list[str] = []
        for path in reversed(replaced):
            try:
                saved = snapshot_regular_file(backups[path])
                if saved.sha256 != baselines[path].sha256:
                    raise RollbackError(f"corrupt backup: {path}")
                payload = read_regular_file_checked(backups[path], saved)
                atomic_replace_bytes(path, payload, baselines[path].mode)
                if snapshot_regular_file(path).sha256 != baselines[path].sha256:
                    raise RollbackError(f"rollback hash mismatch: {path}")
            except BaseException as exc:
                failures.append(f"{path}: {exc}")
        if failures:
            raise RollbackError("; ".join(failures))

    def check_quiescence(self, handle: LeaseHandle, targets: Sequence[Path]
                         ) -> tuple[QuiescenceEvidence, dict[Path, FileBaseline]]:
        policy = self.config.quiescence
        if not math.isfinite(policy.quiet_window_s) or policy.quiet_window_s < 0:
            raise ValueError("quiet_window_s must be finite and non-negative")
        port, pid, env = self._backend_evidence()
        self._check_foreign_users(targets)
        before = {p: snapshot_regular_file(p) for p in targets}
        self.probes.sleep_fn(policy.quiet_window_s)
        after = {p: snapshot_regular_file(p) for p in targets}
        if before != after:
            raise QuiescenceViolationError("file drift during quiet window")
        self._check_foreign_users(targets)
        if self._backend_evidence() != (port, pid, env):
            raise QuiescenceViolationError("backend changed during quiet window")
        checked = time.monotonic_ns()
        if checked <= handle.acquired_mono_ns:
            raise QuiescenceViolationError("lease must precede quiescence")
        hashes = {str(p): b.sha256 for p, b in before.items()}
        return QuiescenceEvidence(datetime.now(timezone.utc).isoformat(), checked, port, pid,
                                  env, (), (), policy.quiet_window_s, hashes, dict(hashes)), before

    def _check_foreign_users(self, targets: Sequence[Path]) -> None:
        policy = self.config.quiescence
        observed = tuple(dict.fromkeys((*targets, *policy.native_lock_paths)))
        if self.probes.list_open_pids(observed, os.getpid()):
            raise QuiescenceViolationError("foreign file users")
        if self.probes.list_matching_writers(policy.forbidden_writer_substrings, os.getpid()):
            raise QuiescenceViolationError("competing writers")

    def _backend_evidence(self) -> tuple[int | None, int | None, dict[str, str]]:
        policy = self.config.quiescence
        if policy.port_file is None:
            return None, None, {}
        try:
            baseline = snapshot_regular_file(policy.port_file)
        except FileNotFoundError:
            return None, None, {}
        port = int(read_regular_file_checked(policy.port_file, baseline).strip())
        if not 1 <= port <= 65535:
            raise QuiescenceViolationError("invalid backend port")
        pid = self.probes.resolve_listener_pid(port)
        if pid is None:
            return port, None, {}
        env = self.probes.read_filtered_env(pid, policy.env_prefixes)
        env = {k: v for k, v in env.items() if k.startswith(policy.env_prefixes)}
        for key, expected in policy.required_env_values:
            actual = env.get(key)
            false_values = ("0", "false", "no", "off", "")
            expected = expected.strip().lower()
            allowed = (None, *false_values) if expected in false_values else (expected,)
            if (actual.strip().lower() if actual is not None else None) not in allowed:
                raise QuiescenceViolationError(f"backend environment violates {key}")
        return port, pid, env
