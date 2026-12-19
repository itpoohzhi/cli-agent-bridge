"""Совместимость тонкого фасада `deploy.blue_green_rollout` (M-MOD-I2, CLM-11, CLM-12).

Фасад обязан: реэкспортировать весь прежний публичный контракт без собственной логики,
сохранить CLI `--dry-run` для профилей `hub` и `agy` и ужать baseline-монолит (304 LOC)
до бюджета <= 5 физических строк, то есть с отрицательным `legacy_delta_loc`.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import ModuleType

import plistlib
import pytest

from deploy import blue_green_rollout as legacy
from deploy import rollout_checks, rollout_driver, rollout_model, rollout_transaction

REPO = Path(__file__).resolve().parents[1]
FACADE = REPO / "deploy" / "blue_green_rollout.py"
BASELINE_MANIFEST = REPO / ".planning" / "architecture" / "baseline-monoliths.json"
BASELINE_LOC = 304
FACADE_MAX_LOC = 5

# Публичный контракт фасада: имя -> канонический модуль-источник (без дублей логики).
EXPORTS: dict[str, ModuleType] = {
    "Config": rollout_transaction,
    "Identity": rollout_transaction,
    "Opener": rollout_transaction,
    "Runner": rollout_transaction,
    "Snapshot": rollout_transaction,
    "active_generation": rollout_transaction,
    "argument_index": rollout_transaction,
    "check_exit_timeout": rollout_transaction,
    "choose_generation": rollout_transaction,
    "decide_recovery": rollout_transaction,
    "open_local": rollout_transaction,
    "publish": rollout_transaction,
    "replace": rollout_transaction,
    "run_command": rollout_transaction,
    "validate_numbers": rollout_transaction,
    "Rollout": rollout_driver,
    "main": rollout_driver,
    "rollout": rollout_driver,
    "HUB_PROFILE": rollout_model,
    "PROFILES": rollout_model,
    "Generation": rollout_model,
    "NotReady": rollout_model,
    "RolloutError": rollout_model,
    "ServiceProfile": rollout_model,
    "auth_token": rollout_model,
    "generation": rollout_model,
    "validate_finite_float": rollout_model,
    "pre_drain": rollout_checks,
    "preflight": rollout_checks,
}


def _facade_loc() -> int:
    return len(FACADE.read_bytes().splitlines())


def _baseline_loc() -> int:
    """Строки baseline-монолита из манифеста; фолбэк — зафиксированное значение 304."""
    if not BASELINE_MANIFEST.exists():
        return BASELINE_LOC
    entries = json.loads(BASELINE_MANIFEST.read_text(encoding="utf-8")).get("files", [])
    for entry in entries:
        if entry.get("path") == "deploy/blue_green_rollout.py":
            return int(entry["lines"])
    return BASELINE_LOC


@pytest.mark.parametrize(("name", "source"), sorted(EXPORTS.items()))
def test_facade_reexports_canonical_public_symbols(name: str, source: ModuleType) -> None:
    assert hasattr(legacy, name), f"фасад потерял публичный символ {name}"
    assert getattr(legacy, name) is getattr(source, name), f"{name} не из {source.__name__}"


def test_facade_all_matches_the_public_contract() -> None:
    assert set(legacy.__all__) == set(EXPORTS), "круг __all__ разошёлся с публичным контрактом"
    assert len(set(legacy.__all__)) == len(legacy.__all__), "дубли в __all__"


def test_facade_keeps_monkeypatch_module_seams() -> None:
    """Прежние тесты патчат `bg.os` / `bg.time`; это должны быть те же объекты модулей."""
    assert legacy.os is rollout_transaction.os
    assert legacy.time is rollout_driver.time


def test_facade_declares_no_logic_of_its_own() -> None:
    tree = ast.parse(FACADE.read_text(encoding="utf-8"), filename=str(FACADE))
    defined = {
        node.name for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert defined == set(), f"в фасаде снова появилась своя логика: {sorted(defined)}"


def test_facade_loc_is_thin_and_legacy_delta_is_negative() -> None:
    loc, baseline = _facade_loc(), _baseline_loc()
    assert len(FACADE.read_bytes().splitlines()) <= FACADE_MAX_LOC, (
        f"фасад {loc} строк > бюджета {FACADE_MAX_LOC} (CLM-12)"
    )
    assert baseline > FACADE_MAX_LOC, f"baseline {baseline} LOC должен превышать бюджет фасада"
    assert loc - baseline < 0, "legacy_delta_loc обязан быть отрицательным"


def write_plist(path: Path, data: dict[str, object]) -> None:
    path.write_bytes(plistlib.dumps(data))


def generation_plist(root: Path, label: str, port: int, profile: str) -> Path:
    """Минимальный plist поколения, который принимает `generation()` для профиля."""
    release = root / label
    subdir = "bridges/agy-bridge" if profile == "agy" else ""
    entry = release / subdir / "start.sh" if subdir else release / "start.sh"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("#!/bin/bash\n", encoding="utf-8")
    workspace = release / "ws"
    if profile == "agy":
        env = {
            "AGY_BRIDGE_PORT": str(port), "AGY_BRIDGE_WORKSPACE": str(workspace),
            "AGY_WORKSPACE": str(workspace), "AGY_BRIDGE_ROOT": str(entry.parent),
            "AGY_BRIDGE_CLEAN_HOME": str(release / "clean"),
            "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(release / "dynamic_config.json"),
            "BRIDGE_EXIT_TIMEOUT_S": "180",
        }
        timeout = 180
    else:
        env = {"BRIDGE_PORT": str(port), "BRIDGE_STATE_DIR": str(release / "state")}
        timeout = 300
    path = root / f"{label}.plist"
    write_plist(path, {
        "Label": label, "ExitTimeOut": timeout, "EnvironmentVariables": env,
        "WorkingDirectory": str(workspace), "ProgramArguments": ["/bin/bash", str(entry)],
    })
    return path


# Профиль -> (публичный порт, порт blue, порт green).
PORTS: dict[str, tuple[int, int, int]] = {"hub": (9882, 19882, 19883), "agy": (9887, 19887, 19888)}


def host_layout(tmp_path: Path, profile: str) -> dict[str, Path]:
    public_port, blue_port, green_port = PORTS[profile]
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    control = tmp_path / "port.txt"
    control.write_bytes(f"{blue_port}\n".encode("ascii"))
    proxy = agents / "proxy.plist"
    write_plist(proxy, {
        "Label": "proxy", "KeepAlive": True,
        "ProgramArguments": [
            "python3", "accept_proxy.py", "--listen-port", str(public_port),
            "--backend-port", str(blue_port), "--control-file", str(control),
        ],
    })
    generation_plist(tmp_path, f"{profile}-blue", blue_port, profile)
    generation_plist(tmp_path, f"{profile}-green", green_port, profile)
    return {
        "blue_plist": tmp_path / f"{profile}-blue.plist",
        "green_plist": tmp_path / f"{profile}-green.plist",
        "proxy_plist": proxy, "launch_agents": agents, "control_file": control,
    }


@pytest.mark.parametrize(("profile", "plan"), [
    ("hub", "dry-run: hub-blue (19882) -> hub-green (19883)"),
    ("agy", "dry-run: agy-blue (19887) -> agy-green (19888)"),
])
def test_cli_dry_run_keeps_hub_and_agy_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    profile: str, plan: str,
) -> None:
    for option, path in host_layout(tmp_path, profile).items():
        monkeypatch.setenv("BRIDGE_ROLLOUT_" + option.upper(), str(path))
    assert legacy.main(["--dry-run", "--profile", profile]) == 0
    assert plan in capsys.readouterr().out


def test_direct_script_entrypoint_prints_usage(tmp_path: Path) -> None:
    """`python3 deploy/blue_green_rollout.py` остаётся рабочим entrypoint без PYTHONPATH."""
    import os
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, str(FACADE), "--help"], cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": ""}, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "usage:" in done.stdout
