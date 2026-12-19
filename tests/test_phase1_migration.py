"""Phase 1 preparation: read-only planning and fail-closed migration guards."""

import hashlib
import io
import json
from pathlib import Path
import plistlib
import sqlite3
import stat
from unittest.mock import Mock

import pytest

from adapters.bridge_env_io import load_common_env
from deploy import phase1_preparation as preparation


def _snapshot(root: Path) -> dict:
    return {
        str(p.relative_to(root)): (
            p.stat().st_mode, p.stat().st_mtime_ns,
            p.read_bytes() if p.is_file() else None,
        )
        for p in (root, *root.rglob("*"))
    }


@pytest.mark.parametrize("mode_args", [[], ["--plan-only"]])
def test_plan_only_is_structured_and_performs_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode_args: list[str],
) -> None:
    root = tmp_path.resolve()
    before = _snapshot(root)
    writer = Mock(side_effect=AssertionError("planning attempted a write"))
    monkeypatch.setattr(preparation, "write_atomic_nofollow", writer)
    out, err = io.StringIO(), io.StringIO()
    assert preparation.main(
        ["--sandbox-root", str(root), *mode_args], stdout=out, stderr=err,
    ) == 0
    payload = json.loads(out.getvalue())
    assert err.getvalue() == ""
    assert payload["mode"] == "plan_only"
    assert payload["manifest_path"] is None
    assert payload["sandbox_root"] == str(root)
    assert len(payload["files"]) == 6
    assert {f["kind"] for f in payload["files"]} == {"env", "plist"}
    assert set(payload["shared_ledger_paths"]) == {"hub", "agy"}
    assert all(Path(f["target"]).is_relative_to(root) for f in payload["files"])
    writer.assert_not_called()
    assert _snapshot(root) == before


def test_launchagents_requires_owner_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    # A sandbox HOME exercises ~/Library/LaunchAgents without touching host HOME.
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: root))
    before = _snapshot(root)
    writer = Mock(side_effect=AssertionError("unauthorized write"))
    monkeypatch.setattr(preparation, "write_atomic_nofollow", writer)
    with pytest.raises(preparation.PreparationError, match="HOST_AUTHORIZATION_REQUIRED") as exc:
        preparation.prepare_phase1(sandbox_root=Path.home() / "Library/LaunchAgents", apply=True)
    assert exc.value.code == "HOST_AUTHORIZATION_REQUIRED"
    writer.assert_not_called()
    assert _snapshot(root) == before


@pytest.mark.parametrize("source", ["flag", "override", "common_env", "plist"])
def test_durable_retry_ledger_stops_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    root = tmp_path.resolve()
    plan = preparation.prepare_phase1(sandbox_root=root)
    if source in {"common_env", "plist"}:
        item = next(f for f in reversed(plan.planned_files)
                    if f.profile == "agy" and f.kind == ("env" if source == "common_env" else "plist"))
        item.target.parent.mkdir(parents=True, exist_ok=True)
        if source == "common_env":
            item.target.write_bytes(b'BRIDGE_DURABLE_RETRY_LEDGER="true"\n')
        else:
            data = plistlib.loads(item.content)
            data["EnvironmentVariables"]["BRIDGE_DURABLE_RETRY_LEDGER"] = "true"
            item.target.write_bytes(plistlib.dumps(data))
    before = _snapshot(root)
    writer = Mock(side_effect=AssertionError("write before migration guard"))
    monkeypatch.setattr(preparation, "write_atomic_nofollow", writer)
    with pytest.raises(preparation.PreparationError, match="STOP: LEDGER_MIGRATION_REQUIRED") as exc:
        preparation.prepare_phase1(
            sandbox_root=root, apply=True,
            durable_retry_ledger="true" if source == "flag" else False,
            extra_common_env={"agy": {"BRIDGE_DURABLE_RETRY_LEDGER": "true"}}
            if source == "override" else None,
        )
    assert exc.value.code == "LEDGER_MIGRATION_REQUIRED"
    writer.assert_not_called()
    assert _snapshot(root) == before


@pytest.mark.parametrize("profile", ["hub", "agy"])
@pytest.mark.parametrize("color", ["blue", "green"])
def test_nonempty_generation_sqlite_stops_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str, color: str,
) -> None:
    root = tmp_path.resolve()
    db = root / f"{profile}-{color}/state/nested/operation_ledger.sqlite3"
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE operations (payload TEXT)")
        conn.execute("INSERT INTO operations VALUES ('must survive')")
    conn.close()
    before = _snapshot(root)
    writer = Mock(side_effect=AssertionError("write before ledger migration"))
    monkeypatch.setattr(preparation, "write_atomic_nofollow", writer)
    with pytest.raises(preparation.PreparationError, match="STOP: LEDGER_MIGRATION_REQUIRED") as exc:
        preparation.prepare_phase1(sandbox_root=root, apply=True)
    assert exc.value.code == "LEDGER_MIGRATION_REQUIRED"
    writer.assert_not_called()
    assert _snapshot(root) == before


def test_sandbox_prepare_secure_env_backups_and_isolated_workspaces(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    plan = preparation.prepare_phase1(sandbox_root=root)
    originals = {}
    for item in plan.planned_files:
        item.target.parent.mkdir(parents=True, exist_ok=True)
        originals[str(item.target)] = item.content + b"\n"
        item.target.write_bytes(originals[str(item.target)])
        item.target.chmod(item.mode)
    result = preparation.prepare_phase1(sandbox_root=root, apply=True)
    assert result.mode == "apply"
    assert result.manifest_path is not None
    manifest = json.loads(result.manifest_path.read_bytes())
    assert len(manifest["entries"]) == 6
    for entry in manifest["entries"]:
        assert entry["existed"] is True
        backup = result.backup_dir / entry["backup_rel"]
        assert backup.read_bytes() == originals[entry["target"]]
        assert entry["sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()
    workspaces = set()
    for item in result.planned_files:
        assert item.target.read_bytes() == item.content
        if item.kind == "env":
            assert stat.S_IMODE(item.target.stat().st_mode) == 0o600
            parsed = load_common_env(item.target, profile=item.profile)
            assert dict(parsed.entries)["BRIDGE_OPERATION_LEDGER_PATH"] == result.shared_ledger_paths[item.profile]
        else:
            env = plistlib.loads(item.target.read_bytes())["EnvironmentVariables"]
            workspace = Path(env["AGY_WORKSPACE"] if "AGY_WORKSPACE" in env else env["BRIDGE_WORKSPACE"])
            assert workspace.is_relative_to(root)
            workspaces.add(workspace)
    assert workspaces == {root / f"{p}-{c}/workspace" for p in ("hub", "agy") for c in ("blue", "green")}


def test_phase1_agy_generation_plists_pin_dynamic_config_path(tmp_path: Path) -> None:
    """Генератор Phase 1 кладёт путь динамического конфига agy в каждый plist поколения."""
    root = tmp_path.resolve()
    plan = preparation.prepare_phase1(sandbox_root=root)
    dynamic_key = "AGY_BRIDGE_DYNAMIC_CONFIG_PATH"
    expected = str(root / "home" / ".dsh" / "bridges" / "agy-bridge" / "dynamic_config.json")
    agy_plists = [f for f in plan.planned_files if f.profile == "agy" and f.kind == "plist"]
    assert len(agy_plists) == 2
    for item in agy_plists:
        env = plistlib.loads(item.content)["EnvironmentVariables"]
        assert env[dynamic_key] == expected
    agy_common = next(f for f in plan.planned_files if f.profile == "agy" and f.kind == "env")
    assert dynamic_key.encode("utf-8") not in agy_common.content
