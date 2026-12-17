"""Live reload каталога: `_refresh_fleet`, перекомпиляция `providers.d/` и информационный аудит policy_ref."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fleet_check  # noqa: E402
import server  # noqa: E402
from core import fleet_live_reload as flr  # noqa: E402


@pytest.fixture()
def staged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Копия каталога во временной папке; `server.FLEET*` подменены и восстановятся сами."""
    fleet = tmp_path / "fleet.json"
    shutil.copy(ROOT / "fleet.json", fleet)
    monkeypatch.setenv("DROID_DSH_BRIDGE_FLEET", str(fleet))
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(server, "FLEET_PATH", fleet)
    monkeypatch.setattr(server, "FLEET", server._load_fleet())
    monkeypatch.setattr(server, "_MODELS_CACHE", {"*": {"data": {}, "ts": 0.0}})
    return SimpleNamespace(fleet=fleet, tmp=tmp_path)


def test_refresh_fleet_swaps_updated_fleet_and_clears_models_cache(staged: SimpleNamespace) -> None:
    before = server.FLEET["sha256"]
    staged.fleet.write_bytes(staged.fleet.read_bytes() + b"\n")
    assert server._refresh_fleet() == []
    assert server.FLEET["sha256"] == hashlib.sha256(staged.fleet.read_bytes()).hexdigest() != before
    assert server._MODELS_CACHE == {}


def test_refresh_fleet_unchanged_keeps_cache(staged: SimpleNamespace) -> None:
    current = server.FLEET
    assert server._refresh_fleet() == []
    assert server.FLEET is current
    assert "*" in server._MODELS_CACHE


@pytest.mark.parametrize("payload", [b"{not-json", b"[]", b""])
def test_refresh_fleet_keeps_previous_fleet_on_malformed_input(staged: SimpleNamespace, payload: bytes) -> None:
    current = server.FLEET
    staged.fleet.write_bytes(payload)
    assert server._refresh_fleet() == ["fleet"]
    assert server.FLEET is current
    assert "*" in server._MODELS_CACHE


def test_refresh_recompiles_managed_catalog_from_providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    providers = tmp_path / "providers.d"
    shutil.copytree(ROOT / "providers.d", providers)
    fleet, lock = tmp_path / "fleet.json", tmp_path / "catalog.lock.json"
    monkeypatch.delenv(flr.EXPLICIT_FLEET_ENV, raising=False)
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    seen: list[bytes] = []
    load = lambda: seen.append(fleet.read_bytes()) or {"sha256": hashlib.sha256(seen[-1]).hexdigest()}  # noqa: E731
    new, failed = flr.refresh(load, {"sha256": "old"}, fleet, providers)
    assert failed == [] and fleet.is_file() and lock.is_file() and new["sha256"] != "old"
    stamp = lock.read_bytes()
    assert flr.refresh(load, new, fleet, providers)[1] == []
    assert lock.read_bytes() == stamp  # без дрейфа артефакты не переписываются
    (providers / "_fleet.yaml").write_text("schema_version: [broken\n", encoding="utf-8")
    keep, failed = flr.refresh(load, new, fleet, providers)
    assert failed == ["fleet"] and keep is new


def _policy_cat(sha: str) -> dict:
    return {"policy_ref": {"sha256": sha}}


def test_check_policy_drift_is_informational(tmp_path: Path) -> None:
    models = tmp_path / "models.md"
    models.write_text("live policy\n", encoding="utf-8")
    report = fleet_check.Report()
    fleet_check.check_policy(_policy_cat("0" * 64), models, report)
    assert report.ok
    check = report.checks[-1]
    assert check["errors"] == []
    assert check["details"]["sha_match"] is False
    assert check["details"]["policy_drift_warning"] is True
    assert check["details"]["mode"] == "live_reload_informational"
    assert check["details"]["sha256"] == hashlib.sha256(models.read_bytes()).hexdigest()


def test_check_policy_match_has_no_warning(tmp_path: Path) -> None:
    models = tmp_path / "models.md"
    models.write_text("policy\n", encoding="utf-8")
    report = fleet_check.Report()
    fleet_check.check_policy(_policy_cat(hashlib.sha256(models.read_bytes()).hexdigest()), models, report)
    assert report.ok and report.checks[-1]["details"]["sha_match"] is True
    assert "policy_drift_warning" not in report.checks[-1]["details"]


def test_check_policy_unreadable_models_md_still_fails(tmp_path: Path) -> None:
    report = fleet_check.Report()
    fleet_check.check_policy(_policy_cat("0" * 64), tmp_path / "missing.md", report)
    assert not report.ok
    assert "policy-файл не читается" in report.checks[-1]["errors"][0]


# ---- Cycle 2: RW-001/RW-003 (F-001, F-003, F-004, F-016, F-022) ----

@pytest.fixture()
def managed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Управляемый каталог: свежая компиляция `providers.d/` во временную папку, `server.FLEET*` подменены."""
    providers = tmp_path / "providers.d"
    shutil.copytree(ROOT / "providers.d", providers)
    fleet, lock = tmp_path / "fleet.json", tmp_path / "catalog.lock.json"
    monkeypatch.delenv(flr.EXPLICIT_FLEET_ENV, raising=False)
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    assert flr.recompile(providers, fleet, lock)
    monkeypatch.setattr(server, "FLEET_PATH", fleet)
    monkeypatch.setattr(server, "ENV_MODEL", "")
    monkeypatch.setattr(server, "FLEET", server._load_fleet())
    monkeypatch.setattr(server, "MODEL_ID", server.FLEET["default_model"])
    monkeypatch.setattr(server, "BACKENDS", server.BACKENDS)
    monkeypatch.setattr(server, "_MODELS_CACHE", {"*": {"data": {}, "ts": 0.0}})
    return SimpleNamespace(providers=providers, fleet=fleet, lock=lock)


def test_startup_enforce_recompile_reloads_fleet_and_model_id(managed_env: SimpleNamespace) -> None:
    """F-001: после автоперекомпиляции FLEET/MODEL_ID в памяти совпадают с новым fleet.json на диске."""
    from core import config_lock

    compiled = managed_env.fleet.read_bytes()
    compiled_default = server.FLEET["default_model"]
    # дрейф: fleet.json подменён (другой байтовый sha), in-memory каталог «старый» с чужим default_model
    managed_env.fleet.write_bytes(compiled + b"\n")
    server.FLEET = server._load_fleet()
    server.MODEL_ID = "stale-model-id"
    report = config_lock.startup(managed_env.fleet, managed_env.lock, managed_env.providers, mode="enforce")
    assert report.status == "ok"
    assert managed_env.fleet.read_bytes() == compiled  # пересобрано из providers.d
    flr.sync_loaded(server)
    assert server.FLEET["sha256"] == hashlib.sha256(managed_env.fleet.read_bytes()).hexdigest()
    assert server.MODEL_ID == compiled_default == server.FLEET["default_model"]
    assert server._MODELS_CACHE == {}


def test_sync_loaded_keeps_env_model_override(managed_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    other = next(m for m in server.FLEET["order"] if m != server.FLEET["default_model"])
    monkeypatch.setenv("DROID_DSH_BRIDGE_MODEL", other)
    monkeypatch.setattr(server, "ENV_MODEL", other)
    monkeypatch.setattr(server, "MODEL_ID", other)
    managed_env.fleet.write_bytes(managed_env.fleet.read_bytes() + b"\n")
    flr.sync_loaded(server)
    assert server.MODEL_ID == other
    assert server.FLEET["sha256"] == hashlib.sha256(managed_env.fleet.read_bytes()).hexdigest()


def test_sync_loaded_fails_closed_when_disk_catalog_unreadable(managed_env: SimpleNamespace) -> None:
    managed_env.fleet.write_bytes(b"{not-json")
    with pytest.raises(SystemExit) as raised:
        flr.sync_loaded(server)
    assert raised.value.code == 1


def test_refresh_updates_model_id_on_default_model_change(managed_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """F-004: live-refresh переключает MODEL_ID вместе с FLEET (если не задан ENV_MODEL)."""
    managed_env.fleet.write_bytes(managed_env.fleet.read_bytes() + b"\n")  # дрейф; память держит дрейфнутый каталог
    monkeypatch.setattr(server, "FLEET", server._load_fleet())
    monkeypatch.setattr(server, "MODEL_ID", "stale-model-id")
    assert server._refresh_fleet() == []
    assert server.MODEL_ID == server.FLEET["default_model"]


def test_refresh_rolls_back_both_files_when_load_rejects_candidate(managed_env: SimpleNamespace) -> None:
    """F-003: compile принял, load отверг — fleet.json и catalog.lock.json побайтно прежние."""
    managed_env.fleet.write_bytes(managed_env.fleet.read_bytes() + b"\n")  # дрейф -> recompile перепишет оба
    old_fleet, old_lock = managed_env.fleet.read_bytes(), managed_env.lock.read_bytes()
    current = {"sha256": "old"}

    def reject() -> dict:
        raise server.FleetViolation("m", "x")

    new, failed = flr.refresh(reject, current, managed_env.fleet, managed_env.providers)
    assert failed == ["fleet"] and new is current
    assert managed_env.fleet.read_bytes() == old_fleet and managed_env.lock.read_bytes() == old_lock

    def die() -> dict:
        raise SystemExit(1)

    assert flr.refresh(die, current, managed_env.fleet, managed_env.providers)[1] == ["fleet"]
    assert managed_env.fleet.read_bytes() == old_fleet and managed_env.lock.read_bytes() == old_lock


def test_refresh_rolls_back_when_post_recompile_check_lock_fails(
    managed_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-022: повторный check_lock не ok — диск возвращён к исходным байтам, load не вызывался."""
    from core import config_lock

    managed_env.fleet.write_bytes(managed_env.fleet.read_bytes() + b"\n")
    old_fleet, old_lock = managed_env.fleet.read_bytes(), managed_env.lock.read_bytes()
    monkeypatch.setattr(config_lock, "check_lock", lambda *a, **k: config_lock.LockReport(status="invalid", reason="x"))
    loaded: list[int] = []
    _, failed = flr.refresh(lambda: loaded.append(1) or {}, {"sha256": "old"}, managed_env.fleet, managed_env.providers)
    assert failed == ["fleet"] and not loaded
    assert managed_env.fleet.read_bytes() == old_fleet and managed_env.lock.read_bytes() == old_lock


def test_recompile_only_if_changed_rewrites_stale_lock(
    managed_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-016: fleet.json актуален, но lock устарел/отсутствует — перезаписываются оба согласованных артефакта."""
    good_lock = json.loads(managed_env.lock.read_bytes())
    good_fleet = managed_env.fleet.read_bytes()
    rebuilt_at = datetime.fromisoformat(good_lock["compiled_at"]) + timedelta(seconds=1)
    monkeypatch.setattr(flr, "datetime", SimpleNamespace(now=lambda _tz: rebuilt_at))
    managed_env.lock.write_bytes(b'{"stale": true}\n')
    assert flr.recompile(managed_env.providers, managed_env.fleet, managed_env.lock, only_if_changed=True)
    rebuilt_lock = json.loads(managed_env.lock.read_bytes())
    assert rebuilt_lock.pop("compiled_at") == rebuilt_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    good_lock.pop("compiled_at")
    assert rebuilt_lock == good_lock
    assert managed_env.fleet.read_bytes() == good_fleet
    stamp = managed_env.lock.read_bytes()
    assert flr.recompile(managed_env.providers, managed_env.fleet, managed_env.lock, only_if_changed=True)
    assert managed_env.lock.read_bytes() == stamp
