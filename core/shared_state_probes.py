"""Quiescence probes and verified, private FP05 audit artifacts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from core.shared_state_lease import (
    FileBaseline, MutationGateError, QuiescenceViolationError, atomic_replace_bytes,
    snapshot_regular_file,
)


@dataclass(frozen=True, slots=True)
class QuiescencePolicy:
    port_file: Path | None
    env_prefixes: tuple[str, ...]
    required_env_values: tuple[tuple[str, str], ...]
    forbidden_writer_substrings: tuple[str, ...]
    quiet_window_s: float
    native_lock_paths: tuple[Path, ...]
    lock_wait_s: float
    lock_poll_s: float


@dataclass(frozen=True, slots=True)
class QuiescenceEvidence:
    checked_at_utc: str
    checked_mono_ns: int
    backend_port: int | None
    backend_pid: int | None
    filtered_env: dict[str, str]
    foreign_lsof_pids: tuple[int, ...]
    foreign_writer_cmds: tuple[str, ...]
    quiet_window_s: float
    baselines_before: dict[str, str]
    baselines_after: dict[str, str]


@dataclass(frozen=True, slots=True)
class SystemProbes:
    resolve_listener_pid: Callable[[int], int | None]
    read_filtered_env: Callable[[int, tuple[str, ...]], dict[str, str]]
    list_open_pids: Callable[[Sequence[Path], int], tuple[int, ...]]
    list_matching_writers: Callable[[tuple[str, ...], int], tuple[str, ...]]
    sleep_fn: Callable[[float], None]


def _run_probe(args: Sequence[str], *, lsof_query: bool = False) -> str:
    timeout = float(os.environ.get("BRIDGE_MUTATION_PROBE_TIMEOUT_S", "10"))
    result = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout, check=False)
    # lsof returns 1 for partially matched file queries, including valid PID output.
    if result.returncode != 0 and not (
        lsof_query and result.returncode == 1 and not result.stderr
    ):
        raise QuiescenceViolationError(f"probe failed: {args[0]}")
    if lsof_query and any(not token.isdigit() for token in result.stdout.split()):
        raise QuiescenceViolationError("invalid lsof PID output")
    return result.stdout


def _listener(port: int) -> int | None:
    output = _run_probe(["lsof", "-w", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], lsof_query=True)
    pids = {int(token) for token in output.split() if token.isdigit()}
    if len(pids) > 1:
        raise QuiescenceViolationError("ambiguous backend listener")
    return next(iter(pids), None)


def _environment_entries(pid: int) -> list[str]:
    proc_env = Path(f"/proc/{pid}/environ")
    try:
        if proc_env.exists():
            payload = proc_env.read_bytes()
            if not payload:
                raise QuiescenceViolationError("backend environment unreadable")
            return [os.fsdecode(entry) for entry in payload.split(b"\0") if entry]
        cmd_out = _run_probe(["ps", "-ww", "-o", "command=", "-p", str(pid)]).strip()
        eww_out = _run_probe(["ps", "eww", "-o", "command=", "-p", str(pid)]).strip()
    except OSError as exc:
        raise QuiescenceViolationError("backend environment unreadable") from exc
    if not cmd_out or not eww_out or eww_out == cmd_out or not eww_out.startswith(cmd_out + " "):
        raise QuiescenceViolationError("backend environment unreadable")
    suffix = eww_out[len(cmd_out):].strip()
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", suffix):
        raise QuiescenceViolationError("backend environment unreadable")
    return re.split(r"\s+(?=[A-Za-z_][A-Za-z0-9_]*=)", suffix)


def _filtered_env(pid: int, prefixes: tuple[str, ...]) -> dict[str, str]:
    if not prefixes or any(not prefix for prefix in prefixes):
        raise ValueError("non-empty environment prefixes required")
    filtered: dict[str, str] = {}
    for token in _environment_entries(pid):
        key, separator, value = token.partition("=")
        if separator and key.startswith(prefixes):
            filtered[key] = value
    return filtered


def _open_pids(paths: Sequence[Path], own_pid: int) -> tuple[int, ...]:
    if not paths:
        return ()
    output = _run_probe(["lsof", "-w", "-t", "--", *map(str, paths)], lsof_query=True)
    return tuple(sorted({int(token) for token in output.split() if token.isdigit()} - {own_pid}))


def _writers(substrings: tuple[str, ...], own_pid: int) -> tuple[str, ...]:
    if not substrings:
        return ()
    matches: list[str] = []
    for line in _run_probe(["ps", "-ww", "-eo", "pid=,args="]).splitlines():
        fields = line.strip().split(maxsplit=1)
        if (len(fields) == 2 and fields[0].isdigit() and int(fields[0]) != own_pid
                and any(part in fields[1] for part in substrings)):
            matches.append(fields[1])
    return tuple(matches)


def default_system_probes() -> SystemProbes:
    return SystemProbes(_listener, _filtered_env, _open_pids, _writers, time.sleep)


def read_regular_file_checked(path: Path, baseline: FileBaseline) -> bytes:
    if snapshot_regular_file(path) != baseline:
        raise QuiescenceViolationError(f"file drift: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise MutationGateError(f"not a regular file: {path}")
        payload = stream.read()
    if hashlib.sha256(payload).hexdigest() != baseline.sha256 or snapshot_regular_file(path) != baseline:
        raise QuiescenceViolationError(f"file drift while reading: {path}")
    return payload


def create_backups(directory: Path, baselines: Mapping[Path, FileBaseline]) -> dict[Path, Path]:
    # A fresh directory prevents overwriting an earlier run's rollback evidence.
    directory.mkdir(parents=True, mode=0o700)
    os.chmod(directory, 0o700)
    reserved = {"backup-manifest.json", "SHA256SUMS", "change-journal.jsonl"}
    names = {path.name for path in baselines}
    if len(names) != len(baselines) or names & reserved:
        raise MutationGateError("duplicate or reserved backup names")
    backups: dict[Path, Path] = {}
    files: list[dict[str, object]] = []
    for path, baseline in baselines.items():
        destination = directory / path.name
        if destination.absolute() == path.absolute():
            raise MutationGateError("backup cannot overwrite target")
        atomic_replace_bytes(destination, read_regular_file_checked(path, baseline), 0o600)
        if snapshot_regular_file(destination).sha256 != baseline.sha256:
            raise MutationGateError(f"backup hash mismatch: {path}")
        backups[path] = destination
        files.append({"target": str(path), "backup": str(destination),
                      "sha256": baseline.sha256, "mode": baseline.mode})
    atomic_replace_bytes(directory / "backup-manifest.json", json.dumps({"files": files}).encode(), 0o600)
    sums = "".join(f"{item.sha256}  {path.name}\n" for path, item in baselines.items())
    atomic_replace_bytes(directory / "SHA256SUMS", sums.encode(), 0o600)
    return backups


def append_audit_journal(path: Path, record: Mapping[str, object]) -> None:
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    if path.parent.is_symlink():
        raise MutationGateError("audit directory must not be a symlink")
    line = (json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MutationGateError("audit journal must be regular")
        os.fchmod(fd, 0o600)
        view = memoryview(line)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short journal write")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
