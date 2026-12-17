"""Fault injection for atomic rollback and the Phase C recovery boundary."""

import json
from pathlib import Path
import plistlib
import sqlite3
import stat
from unittest.mock import Mock

import pytest

from adapters.bridge_env_io import load_common_env
from deploy import phase1_rollback as rollback
from deploy.phase1_preparation import PreparationResult, prepare_phase1
from deploy.rollout_model import RolloutError


def _full_backup(root: Path) -> tuple[PreparationResult, dict[Path, bytes]]:
    plan = prepare_phase1(sandbox_root=root)
    originals = {}
    for item in plan.planned_files:
        data = item.content
        if item.kind == "plist":
            obj = plistlib.loads(data)
            obj["OriginalMarker"] = str(item.target)
            data = plistlib.dumps(obj)
        item.target.parent.mkdir(parents=True, exist_ok=True)
        item.target.write_bytes(data)
        # Rollback must secure old env files even if their original mode was lax.
        item.target.chmod(0o644)
        originals[item.target] = data
    result = prepare_phase1(sandbox_root=root, apply=True)
    for item in result.planned_files:
        item.target.write_bytes(b"mutated after backup\n")
        item.target.chmod(0o644)
    return result, originals


def _snapshot(root: Path) -> dict:
    result = {}
    for path in (root, *root.rglob("*")):
        st = path.lstat()
        content = path.readlink() if path.is_symlink() else (
            path.read_bytes() if path.is_file() else None
        )
        result[str(path.relative_to(root))] = (st.st_mode, st.st_ino, st.st_mtime_ns, content)
    return result


@pytest.mark.parametrize("phase", ["A", "B"])
def test_full_rollback_restores_original_bytes_and_secure_env(tmp_path: Path, phase: str) -> None:
    root = tmp_path.resolve()
    prepared, originals = _full_backup(root)
    result = rollback.rollback_phase1(backup_dir=prepared.backup_dir, phase=phase, apply=True)
    assert result.mode == "apply"
    assert set(result.restored) == {str(path) for path in originals}
    assert result.removed_new_files == ()
    for item in prepared.planned_files:
        assert item.target.read_bytes() == originals[item.target]
        if item.kind == "env":
            assert stat.S_IMODE(item.target.stat().st_mode) == 0o600
            parsed = load_common_env(item.target, profile=item.profile)
            assert dict(parsed.entries)["BRIDGE_OPERATION_LEDGER_PATH"] == prepared.shared_ledger_paths[item.profile]


@pytest.mark.parametrize("profile", ["hub", "agy"])
def test_rollback_preserves_shared_sqlite_and_live_wal(tmp_path: Path, profile: str) -> None:
    root = tmp_path.resolve()
    prepared, _ = _full_backup(root)
    db = Path(prepared.shared_ledger_paths[profile])
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE operations (payload BLOB)")
        conn.execute("INSERT INTO operations VALUES (?)", (b"committed operation",))
        conn.commit()
        wal = Path(f"{db}-wal")
        assert wal.stat().st_size > 0
        before = _snapshot(db.parent)
        # Exclude common.env, which is intentionally restored by rollback.
        before.pop("common.env")
        result = rollback.rollback_phase1(backup_dir=prepared.backup_dir, apply=True)
        after = _snapshot(db.parent)
        after.pop("common.env")
        # Restoring env changes the directory mtime, but no ledger file may change.
        before.pop(".")
        after.pop(".")
        assert after == before
        assert str(db) in result.preserved_ledgers
        assert conn.execute("SELECT payload FROM operations").fetchall() == [(b"committed operation",)]
    finally:
        conn.close()


@pytest.mark.parametrize("fault", ["sha256", "target_symlink", "backup_symlink"])
def test_corrupt_backup_or_symlink_aborts_before_any_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    root = tmp_path.resolve()
    prepared, _ = _full_backup(root)
    assert prepared.manifest_path is not None
    manifest = json.loads(prepared.manifest_path.read_bytes())
    # Corrupt the LAST entry: all earlier entries must remain unrestored too.
    entry = manifest["entries"][-1]
    backup = prepared.backup_dir / entry["backup_rel"]
    if fault == "sha256":
        backup.write_bytes(backup.read_bytes() + b"corruption")
        message = "SHA-256 mismatch"
    else:
        victim = Path(entry["target"]) if fault == "target_symlink" else backup
        outside = root / "unrelated-original"
        outside.write_bytes(victim.read_bytes())
        victim.unlink()
        victim.symlink_to(outside)
        message = "symlink target" if fault == "target_symlink" else "unsafe or missing backup file"
    before = _snapshot(root)
    restore = Mock(side_effect=AssertionError("restore before complete verification"))
    monkeypatch.setattr(rollback, "_restore_entry_atomic", restore)
    with pytest.raises(RolloutError, match=message):
        rollback.rollback_phase1(backup_dir=prepared.backup_dir, apply=True)
    restore.assert_not_called()
    assert _snapshot(root) == before


def test_phase_c_refuses_with_zero_automatic_recovery_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    prepared, _ = _full_backup(root)
    before = _snapshot(root)
    verify = Mock(side_effect=AssertionError("Phase C must stop before backup access"))
    restore = Mock(side_effect=AssertionError("Phase C automatic recovery forbidden"))
    writer = Mock(side_effect=AssertionError("Phase C write forbidden"))
    monkeypatch.setattr(rollback, "load_and_verify_manifest", verify)
    monkeypatch.setattr(rollback, "_restore_entry_atomic", restore)
    monkeypatch.setattr(rollback, "write_atomic_nofollow", writer)
    with pytest.raises(RolloutError, match="phase C:.*recovery required"):
        rollback.rollback_phase1(backup_dir=prepared.backup_dir, phase="C", apply=True)
    verify.assert_not_called()
    restore.assert_not_called()
    writer.assert_not_called()
    assert _snapshot(root) == before
