#!/usr/bin/env python3
# pyright: strict
"""Phase 1 atomic rollback from backup manifest with Phase C boundary enforcement."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from typing import Final, Literal, TextIO, cast

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.bridge_layout import paths_overlap  # noqa: E402
from deploy.phase1_preparation import (  # noqa: E402
    MANIFEST_FILENAME, O_CLOEXEC, assert_host_authorization, write_atomic_nofollow,
)
from deploy.rollout_model import RolloutError  # noqa: E402
from deploy.rollout_transaction import decide_recovery  # noqa: E402

_VALID_PHASES: Final[frozenset[str]] = frozenset({"A", "B", "C"})
_LEDGER_SUFFIXES: Final[tuple[str, ...]] = (".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".db", ".db-wal", ".db-shm")


@dataclass(frozen=True)
class VerifiedBackupEntry:
    target: Path
    kind: str
    existed: bool
    mode: int
    sha256: str | None
    data: bytes | None


@dataclass(frozen=True)
class RollbackResult:
    mode: Literal["plan_only", "apply"]
    phase: str
    backup_dir: Path
    restored: tuple[str, ...]
    removed_new_files: tuple[str, ...]
    preserved_ledgers: tuple[str, ...]

    def to_payload(self) -> dict[str, object]:
        return {
            "mode": self.mode, "phase": self.phase, "backup_dir": str(self.backup_dir),
            "restored": list(self.restored), "removed_new_files": list(self.removed_new_files),
            "preserved_ledgers": list(self.preserved_ledgers),
        }


def is_protected_ledger_path(path: Path, protected_ledgers: Sequence[str] = ()) -> bool:
    """Return True if path is a SQLite ledger/WAL/SHM file or overlaps any shared ledger."""
    raw = str(path)
    if raw.endswith(_LEDGER_SUFFIXES):
        return True
    return any(paths_overlap(raw, ledger + sfx) for ledger in protected_ledgers if ledger.strip() for sfx in ("", "-wal", "-shm"))


def _open_dir_nofollow(path: Path) -> int:
    try:
        return os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | O_CLOEXEC)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise RolloutError(f"STOP: symlink directory forbidden: {path}") from exc
        raise RolloutError(f"STOP: cannot open directory {path}: {exc}") from exc


def _read_rel_nofollow(root_dir: Path, rel_path: str) -> bytes:
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise RolloutError(f"STOP: invalid relative backup path: {rel_path!r}")
    dir_fd = _open_dir_nofollow(root_dir)
    leaf_fd: int | None = None
    try:
        for comp in rel.parts[:-1]:
            try:
                next_fd = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | O_CLOEXEC, dir_fd=dir_fd)
            except OSError as exc:
                raise RolloutError(f"STOP: unsafe backup directory component {comp!r}: {exc}") from exc
            old_fd, dir_fd = dir_fd, next_fd
            os.close(old_fd)
        try:
            leaf_fd = os.open(rel.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | O_CLOEXEC, dir_fd=dir_fd)
        except OSError as exc:
            raise RolloutError(f"STOP: unsafe or missing backup file {rel_path!r}: {exc}") from exc
        if not stat.S_ISREG(os.fstat(leaf_fd).st_mode):
            raise RolloutError(f"STOP: backup entry is not a regular file: {rel_path!r}")
        chunks: list[bytes] = []
        while chunk := os.read(leaf_fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        if leaf_fd is not None:
            os.close(leaf_fd)
        os.close(dir_fd)


def enforce_recovery_boundary(phase: str) -> bool:
    """Enforce rollout recovery boundary; Phase C raises RolloutError with zero silent auto-recovery."""
    if phase not in _VALID_PHASES:
        raise RolloutError(f"STOP: invalid rollout phase {phase!r}; expected A, B, or C")
    return decide_recovery(phase)


def _extract_protected_ledgers(manifest: dict[str, object]) -> tuple[str, ...]:
    raw = manifest.get("shared_ledger_paths")
    vals: Sequence[object] = tuple(cast(dict[object, object], raw).values()) if isinstance(raw, dict) else (cast(list[object], raw) if isinstance(raw, list) else ())
    return tuple(sorted({v for v in vals if isinstance(v, str) and v.strip()}))


def load_and_verify_manifest(
    backup_dir: Path, *, owner_ack_path: Path | None = None, home: Path | None = None,
) -> tuple[tuple[VerifiedBackupEntry, ...], tuple[str, ...]]:
    """Load manifest.json and verify SHA-256 + symlink/ledger/host guards for every entry before restore."""
    if backup_dir.is_symlink():
        raise RolloutError(f"STOP: symlink backup_dir forbidden: {backup_dir}")
    raw_manifest = _read_rel_nofollow(backup_dir, MANIFEST_FILENAME)
    try:
        parsed: object = cast(object, json.loads(raw_manifest.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RolloutError(f"STOP: invalid rollback manifest JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RolloutError("STOP: rollback manifest must be a JSON object")
    manifest = {str(k): v for k, v in cast(dict[object, object], parsed).items()}
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list):
        raise RolloutError("STOP: rollback manifest missing entries list")
    protected_ledgers = _extract_protected_ledgers(manifest)
    verified: list[VerifiedBackupEntry] = []
    for item in cast(list[object], raw_entries):
        if not isinstance(item, dict):
            raise RolloutError("STOP: rollback manifest entry must be an object")
        rec = {str(k): v for k, v in cast(dict[object, object], item).items()}
        raw_target, kind, existed, raw_mode = rec.get("target"), rec.get("kind"), rec.get("existed"), rec.get("mode")
        if not isinstance(raw_target, str) or not Path(raw_target).is_absolute():
            raise RolloutError(f"STOP: rollback target must be absolute path: {raw_target!r}")
        if not isinstance(kind, str) or not isinstance(existed, bool) or isinstance(raw_mode, bool) or not isinstance(raw_mode, int):
            raise RolloutError(f"STOP: malformed rollback manifest entry for {raw_target}")
        target = Path(raw_target)
        if is_protected_ledger_path(target, protected_ledgers):
            raise RolloutError(f"STOP: refusing to mutate or delete shared SQLite ledger path: {target}")
        if target.is_symlink():
            raise RolloutError(f"STOP: refusing to restore over symlink target: {target}")
        assert_host_authorization((target,), owner_ack_path=owner_ack_path, home=home)
        mode = 0o600 if (kind == "env" or target.suffix == ".env") else (raw_mode & 0o777)
        if existed:
            backup_rel, expected_sha = rec.get("backup_rel"), rec.get("sha256")
            if not isinstance(backup_rel, str) or not isinstance(expected_sha, str) or not expected_sha:
                raise RolloutError(f"STOP: missing backup_rel or sha256 for {target}")
            data = _read_rel_nofollow(backup_dir, backup_rel)
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha != expected_sha:
                raise RolloutError(f"STOP: backup SHA-256 mismatch for {target}: expected {expected_sha}, got {actual_sha}")
            verified.append(VerifiedBackupEntry(target, kind, True, mode, expected_sha, data))
        else:
            verified.append(VerifiedBackupEntry(target, kind, False, mode, None, None))
    return tuple(verified), protected_ledgers


def _restore_entry_atomic(entry: VerifiedBackupEntry, protected_ledgers: Sequence[str]) -> None:
    if is_protected_ledger_path(entry.target, protected_ledgers):
        raise RolloutError(f"STOP: refusing to touch protected ledger path: {entry.target}")
    if entry.existed:
        assert entry.data is not None
        write_atomic_nofollow(entry.target, entry.data, entry.mode)
    elif entry.target.parent.exists():
        dir_fd = _open_dir_nofollow(entry.target.parent)
        try:
            try:
                st = os.lstat(entry.target.name, dir_fd=dir_fd)
            except FileNotFoundError:
                return
            if stat.S_ISLNK(st.st_mode):
                raise RolloutError(f"STOP: refusing to unlink symlink target: {entry.target}")
            if not stat.S_ISREG(st.st_mode):
                raise RolloutError(f"STOP: refusing to unlink non-regular target: {entry.target}")
            os.unlink(entry.target.name, dir_fd=dir_fd)
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def rollback_phase1(
    *, backup_dir: Path, phase: str = "B", apply: bool = False,
    owner_ack_path: Path | None = None, home: Path | None = None,
) -> RollbackResult:
    """Verify Phase C boundary + backup SHA-256s and atomically restore env/plist files without touching ledgers."""
    _ = enforce_recovery_boundary(phase)
    entries, protected_ledgers = load_and_verify_manifest(backup_dir, owner_ack_path=owner_ack_path, home=home)
    restored = tuple(str(e.target) for e in entries if e.existed)
    removed = tuple(str(e.target) for e in entries if not e.existed)
    if apply:
        for entry in entries:
            _restore_entry_atomic(entry, protected_ledgers)
        return RollbackResult("apply", phase, backup_dir.resolve(), restored, removed, protected_ledgers)
    return RollbackResult("plan_only", phase, backup_dir.resolve(), restored, removed, protected_ledgers)


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    p = argparse.ArgumentParser(prog="phase1_rollback", description="Phase 1 atomic rollback from backup manifest (plan-only by default).")
    _ = p.add_argument("--backup-dir", required=True)
    _ = p.add_argument("--phase", default="B", choices=("A", "B", "C"))
    _ = p.add_argument("--allow-live-host-with-owner-ack", dest="owner_ack", default=None)
    mode = p.add_mutually_exclusive_group()
    _ = mode.add_argument("--plan-only", action="store_true")
    _ = mode.add_argument("--apply", action="store_true")
    ns = p.parse_args(list(sys.argv[1:] if argv is None else argv))
    out, err = (sys.stdout if stdout is None else stdout), (sys.stderr if stderr is None else stderr)
    try:
        res = rollback_phase1(backup_dir=Path(cast(str, ns.backup_dir)), phase=cast(str, ns.phase), apply=bool(cast(bool, ns.apply)), owner_ack_path=Path(cast(str, ns.owner_ack)) if cast(str | None, ns.owner_ack) else None)
        _ = out.write(json.dumps(res.to_payload(), indent=2, sort_keys=True) + "\n")
        return 0
    except RolloutError as exc:
        _ = err.write(f"{exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
