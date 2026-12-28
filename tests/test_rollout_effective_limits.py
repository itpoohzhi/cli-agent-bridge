"""Эффективные лимиты памяти managed-поколения и STOP до мутаций (CLM-06, CLM-07, OPEN-07, OPEN-08).

Синтетические `.plist` + `common.env` (0600) в `tmp_path.resolve()` доказывают, что:
- `rollout_model.generation()` поднимает лимиты RSS из `BRIDGE_COMMON_ENV_FILE`, поэтому
  `required_memory_mb(dict(gen.env), None)` строго положителен (никогда `0.0`);
- расхождение `BRIDGE_EXIT_TIMEOUT_S` и plist `ExitTimeOut` — STOP;
- `preflight()` блокирует коллизию workspace у managed `hub` и нехватку памяти до мутаций;
- legacy plist без `BRIDGE_COMMON_ENV_FILE` сохраняет прежнее поведение.
"""

from __future__ import annotations

import json
import plistlib
from collections.abc import Sequence
from pathlib import Path

import pytest

from deploy.rollout_checks import preflight, required_memory_mb
from deploy.rollout_model import AGY_PROFILE, HUB_PROFILE, RolloutError, generation

_PAGE_SIZE: int = 16384
_TIMEOUT_MSG: str = "BRIDGE_EXIT_TIMEOUT_S must match ExitTimeOut"


def _vm_stat(pages: int) -> str:
    """Синтетический вывод `vm_stat` с заданным числом свободных страниц."""
    return (
        f"Mach Virtual Memory Statistics: (page size of {_PAGE_SIZE} bytes)\n"
        f"Pages free:  {pages}.\nPages inactive:  1.\nPages speculative:  1.\n"
    )


class Commands:
    """Заглушка runner: фиксирует фактические вызовы до любых потенциальных мутаций."""

    def __init__(self, pages: int = 200000, toplevel: str = "") -> None:
        self.pages, self.toplevel, self.events = pages, toplevel, []

    def __call__(self, argv: Sequence[str], timeout: float) -> str:
        _ = timeout
        self.events.append(tuple(argv))
        if argv[0] == "vm_stat":
            return _vm_stat(self.pages)
        if argv[0] == "git":
            return (self.toplevel or argv[2]) + "\n"
        return ""


def _write_common_env(path: Path, entries: dict[str, str]) -> Path:
    """Строгий общий env-файл `KEY=<JSON-string>` с режимом 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key}={json.dumps(value)}" for key, value in sorted(entries.items())]
    _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_plist(path: Path, *, label: str, entry: Path, work_dir: Path, env: dict[str, str],
                 exit_timeout: int = 45, logs: Path | None = None) -> Path:
    payload: dict[str, object] = {
        "Label": label, "ProgramArguments": ["/bin/bash", str(entry)],
        "WorkingDirectory": str(work_dir), "ExitTimeOut": exit_timeout, "EnvironmentVariables": env,
    }
    if logs is not None:
        payload["StandardOutPath"], payload["StandardErrorPath"] = str(logs / "bridge.out"), str(logs / "bridge.err")
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(plistlib.dumps(payload))
    return path


def _hub_common_env(root: Path, *, standby_mb: str = "1024", exit_timeout: str = "45") -> Path:
    """Managed `common.env` профиля `hub`: ledger, durable=false, бюджет standby и exit timeout."""
    return _write_common_env(root / "shared" / "hub" / "common.env", {
        "BRIDGE_OPERATION_LEDGER_PATH": str(root / "shared" / "hub" / "operation_ledger.sqlite3"),
        "BRIDGE_DURABLE_RETRY_LEDGER": "false",
        "BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB": standby_mb,
        "BRIDGE_EXIT_TIMEOUT_S": exit_timeout,
    })


def _hub_plist(root: Path, color: str, port: int, *, common: Path | None, workspace: Path | None = None,
               exit_timeout: int = 45) -> Path:
    """Собрать plist поколения профиля `hub` (managed при заданном `common`, иначе legacy)."""
    base, release = root / f"hub-{color}", root / f"hub-{color}" / "release"
    work, state = base / "work", base / "state"
    ws = workspace if workspace is not None else base / "workspace"
    for directory in (release, ws, work, state):
        directory.mkdir(parents=True, exist_ok=True)
    env = {"BRIDGE_PORT": str(port), "BRIDGE_STATE_DIR": str(state), "BRIDGE_WORKSPACE": str(ws)}
    if common is not None:
        env["BRIDGE_COMMON_ENV_FILE"] = str(common)
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    return _write_plist(root / f"{color}.plist", label=f"hub-{color}", entry=release / "start.sh",
                        work_dir=work, env=env, exit_timeout=exit_timeout, logs=release / "logs")


def _agy_plist(root: Path, color: str, port: int, *, common: Path, exit_timeout: int = 45) -> Path:
    """Собрать managed plist поколения профиля `agy` с полным набором обязательных env."""
    base = root / f"agy-{color}"
    _release, root_dir = base / "release", base / "release" / "bridges" / "agy-bridge"
    work, clean = base / "workspace", base / "clean_home"
    for directory in (root_dir, work, clean):
        directory.mkdir(parents=True, exist_ok=True)
    env = {
        "BRIDGE_COMMON_ENV_FILE": str(common), "AGY_BRIDGE_PORT": str(port),
        "AGY_BRIDGE_WORKSPACE": str(work), "AGY_WORKSPACE": str(work),
        "AGY_BRIDGE_ROOT": str(root_dir), "AGY_BRIDGE_CLEAN_HOME": str(clean),
        "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(base / "dynamic_config.json"),
    }
    return _write_plist(root / f"{color}.plist", label=f"agy-{color}", entry=root_dir / "start.sh",
                        work_dir=work, env=env, exit_timeout=exit_timeout)


def _pair(root: Path, *, common: Path | None, workspace: Path | None = None) -> tuple[Path, Path]:
    """Пара plist-ов `hub` blue/green (порты 19882/19883)."""
    return (
        _hub_plist(root, "blue", 19882, common=common, workspace=workspace),
        _hub_plist(root, "green", 19883, common=common, workspace=workspace),
    )


def test_hub_generation_reads_standby_budget_from_common_env(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    blue, green = _pair(root, common=_hub_common_env(root))
    for plist in (blue, green):
        item = generation(plist, HUB_PROFILE)
        assert item.effective is not None and item.effective.managed
        assert dict(item.env)["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB"] == "1024"
        need = required_memory_mb(dict(item.env), None)
        assert need == pytest.approx(1024.0) and need > 0


def test_agy_generation_reads_resident_budget_from_common_env(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    common = _write_common_env(root / "shared" / "agy" / "common.env", {
        "BRIDGE_OPERATION_LEDGER_PATH": str(root / "shared" / "agy" / "operation_ledger.sqlite3"),
        "BRIDGE_DURABLE_RETRY_LEDGER": "false",
        "AGY_RESIDENT_MAX_RSS_MB": "512", "BRIDGE_EXIT_TIMEOUT_S": "45",
    })
    item = generation(_agy_plist(root, "blue", 19887, common=common), AGY_PROFILE)
    assert item.effective is not None and item.effective.managed
    assert dict(item.env)["AGY_RESIDENT_MAX_RSS_MB"] == "512"
    assert "BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB" not in dict(item.env)
    need = required_memory_mb(dict(item.env), None)
    assert need == pytest.approx(512.0) and need > 0


def test_common_env_exit_timeout_mismatch_against_plist_is_stop(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    common = _hub_common_env(root, exit_timeout="90")
    blue = _hub_plist(root, "blue", 19882, common=common, exit_timeout=45)
    with pytest.raises(RolloutError) as excinfo:
        generation(blue, HUB_PROFILE)
    assert _TIMEOUT_MSG in str(excinfo.value)


def test_legacy_plist_exit_timeout_mismatch_is_stop(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    plist = _hub_plist(root, "blue", 19882, common=None, exit_timeout=45)
    data = plistlib.loads(plist.read_bytes())
    data["EnvironmentVariables"] = dict(data["EnvironmentVariables"]) | {"BRIDGE_EXIT_TIMEOUT_S": "90"}
    _ = plist.write_bytes(plistlib.dumps(data))
    with pytest.raises(RolloutError) as excinfo:
        generation(plist, HUB_PROFILE)
    assert _TIMEOUT_MSG in str(excinfo.value)


def test_preflight_blocks_hub_managed_workspace_collision_before_mutation(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    blue_plist, green_plist = _pair(root, common=_hub_common_env(root), workspace=root / "shared-ws" / "workspace")
    blue, green = generation(blue_plist, HUB_PROFILE), generation(green_plist, HUB_PROFILE)
    assert blue.workspace == green.workspace
    runner = Commands()
    with pytest.raises(RolloutError) as excinfo:
        preflight(HUB_PROFILE, blue, green, runner, 5.0, None)
    assert "STOP: WORKSPACE_COLLISION" in str(excinfo.value)
    assert runner.events == []  # ни vm_stat, ни git — до любых мутаций
    with pytest.raises(RolloutError) as shared:
        preflight(HUB_PROFILE, blue, blue, Commands(), 5.0, None)
    assert "STOP: SHARED_RELEASE" in str(shared.value)


def test_preflight_blocks_low_free_memory_for_managed_pair(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    blue_plist, green_plist = _pair(root, common=_hub_common_env(root))
    blue, green = generation(blue_plist, HUB_PROFILE), generation(green_plist, HUB_PROFILE)
    assert required_memory_mb(dict(green.env), None) == pytest.approx(1024.0)
    assert blue.release != green.release and blue.state != green.state

    low = Commands(pages=1000)  # ~15 MB свободно << 1024 MB
    with pytest.raises(RolloutError) as excinfo:
        preflight(HUB_PROFILE, blue, green, low, 5.0, None)
    assert "free memory" in str(excinfo.value) and "< required 1024 MB" in str(excinfo.value)
    assert [event[0] for event in low.events] == ["vm_stat"]

    plenty = Commands(pages=200000)  # ~3.1 GB — проходим
    assert preflight(HUB_PROFILE, blue, green, plenty, 5.0, None) is None
    assert [event[0] for event in plenty.events] == ["vm_stat"]


def test_legacy_plist_without_common_env_keeps_backward_compatible_behavior(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    blue_plist, green_plist = _pair(root, common=None)
    blue, green = generation(blue_plist, HUB_PROFILE), generation(green_plist, HUB_PROFILE)
    assert blue.effective is None and green.effective is None
    assert dict(blue.env) == {
        "BRIDGE_PORT": "19882",
        "BRIDGE_STATE_DIR": str(root / "hub-blue" / "state"),
        "BRIDGE_WORKSPACE": str(root / "hub-blue" / "workspace"),
    }
    assert blue.port == 19882 and blue.exit_timeout == 45
    assert blue.workspace == (root / "hub-blue" / "workspace").resolve()
    assert blue.state == (root / "hub-blue" / "state").resolve()
    assert blue.release == (root / "hub-blue" / "release").resolve()
    # legacy-порог берётся прямо из plist (нет BRIDGE_COMMON_ENV_FILE), override главнее
    assert required_memory_mb(dict(blue.env), None) == 0.0
    assert required_memory_mb({"BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB": "1024"}, None) == pytest.approx(1024.0)
    assert required_memory_mb(dict(blue.env), 256.0) == pytest.approx(256.0)
    # нестрогий legacy-профиль без common env не делает ни одного внешнего вызова
    runner = Commands(pages=1000)
    assert preflight(HUB_PROFILE, blue, green, runner, 5.0, None) is None
    assert runner.events == []
