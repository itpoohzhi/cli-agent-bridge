"""Fail-closed JSONL audit trail for docker -> host fallback decisions.

Only non-secret routing metadata is recorded (reason, slot name, cwd, request id);
token material is never accepted by this module. Any security or I/O problem
raises :class:`AuditWriteError` so the caller can refuse to continue rather than
silently lose the audit record.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from .contracts import AuditWriteError, FallbackReason

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_UNSAFE_DIR_BITS = 0o022
_LOOSE_FILE_BITS = 0o077


def _create_parent(parent: Path) -> None:
    try:
        parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
    except OSError as exc:
        raise AuditWriteError(f"audit directory could not be created: {parent}") from exc


def _check_parent(parent: Path) -> None:
    try:
        st = parent.lstat()
    except OSError as exc:
        raise AuditWriteError(f"audit directory not inspectable: {parent}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise AuditWriteError(f"audit directory is not a real directory: {parent}")
    if st.st_uid != os.getuid():
        raise AuditWriteError(f"audit directory is not owned by the caller: {parent}")
    if st.st_mode & _UNSAFE_DIR_BITS:
        raise AuditWriteError(f"audit directory is group/world writable: {parent}")


def _ensure_parent(parent: Path) -> None:
    try:
        _ = parent.lstat()
    except FileNotFoundError:
        _create_parent(parent)
    except OSError as exc:
        raise AuditWriteError(f"audit directory not inspectable: {parent}") from exc
    _check_parent(parent)


def _verify_fd(fd: int, log_path: Path) -> None:
    try:
        st = os.fstat(fd)
    except OSError as exc:
        raise AuditWriteError(f"audit log not inspectable: {log_path}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise AuditWriteError(f"audit log is not a regular file: {log_path}")
    if st.st_uid != os.getuid():
        raise AuditWriteError(f"audit log is not owned by the caller: {log_path}")
    if st.st_mode & _LOOSE_FILE_BITS:
        try:
            os.fchmod(fd, _FILE_MODE)
        except OSError as exc:
            raise AuditWriteError(f"audit log mode could not be tightened: {log_path}") from exc


def _open_log(log_path: Path) -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    try:
        fd = os.open(str(log_path), flags, _FILE_MODE)
    except OSError as exc:
        raise AuditWriteError(f"audit log could not be opened: {log_path}") from exc
    try:
        _verify_fd(fd, log_path)
    except AuditWriteError:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd


def _close_fd(fd: int, log_path: Path) -> None:
    try:
        os.close(fd)
    except OSError as exc:
        raise AuditWriteError(f"audit log could not be closed: {log_path}") from exc


def _render_line(*, reason: FallbackReason, slot: str, cwd: str, req_id: str) -> bytes:
    record: dict[str, str] = {
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "event": "docker_fallback",
        "reason": reason.value,
        "slot": slot or "-",
        "cwd": cwd,
        "req_id": req_id or "-",
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    return line.encode("utf-8")


def _write_all(fd: int, payload: bytes) -> None:
    remaining = payload
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise AuditWriteError("audit append made no progress")
        remaining = remaining[written:]


def _locked_append(fd: int, payload: bytes) -> None:
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        _write_all(fd, payload)
        os.fsync(fd)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


def append_fallback_log(
    log_path: Path, *, reason: FallbackReason, slot: str, cwd: str, req_id: str
) -> None:
    """Append exactly one fallback record; raise AuditWriteError on any doubt."""
    _ensure_parent(log_path.parent)
    payload = _render_line(reason=reason, slot=slot, cwd=cwd, req_id=req_id)
    fd = _open_log(log_path)
    try:
        _locked_append(fd, payload)
    except OSError as exc:
        raise AuditWriteError(f"audit append failed: {log_path}") from exc
    finally:
        _close_fd(fd, log_path)
