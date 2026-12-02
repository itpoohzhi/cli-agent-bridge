"""Live reload каталога: `_refresh_fleet`, перекомпиляция `providers.d/` и информационный аудит policy_ref."""

from __future__ import annotations

import hashlib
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
