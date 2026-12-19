"""E2E-тесты эффективного env при запуске через bridge_start.py, start.sh и agy start.sh."""

from __future__ import annotations

import json
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from core.bridge_env_schema import SHARED_ONLY_KEYS
from deploy import rollout_model
from deploy.bridge_start import EX_CONFIG

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_START = REPO_ROOT / "deploy" / "bridge_start.py"
HUB_START_SH = REPO_ROOT / "start.sh"
AGY_START_SH = REPO_ROOT / "bridges" / "agy-bridge" / "start.sh"


def _write_common_env(path: Path, lines: list[str], *, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _write_dump_script(base: Path) -> Path:
    script = base / "dump_env.py"
    body = "import json, os\nprint(json.dumps({'pid': os.getpid(), 'env': dict(os.environ)}, sort_keys=True))\n"
    _ = script.write_text(body, encoding="utf-8")
    return script


def _write_plist(
    path: Path,
    *,
    label: str,
    start_sh: Path,
    work_dir: Path,
    env_vars: dict[str, str],
    exit_timeout: int = 45,
) -> Path:
    payload: dict[str, object] = {
        "Label": label,
        "ProgramArguments": ["/bin/bash", str(start_sh)],
        "WorkingDirectory": str(work_dir),
        "ExitTimeOut": exit_timeout,
        "EnvironmentVariables": env_vars,
        "StandardOutPath": str(work_dir / "logs" / "out.log"),
        "StandardErrorPath": str(work_dir / "logs" / "err.log"),
    }
    _ = path.write_bytes(plistlib.dumps(payload))
    return path


def _isolated_env(home_dir: Path, extra: dict[str, str]) -> dict[str, str]:
    home_dir.mkdir(parents=True, exist_ok=True)
    env = {"HOME": str(home_dir), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PYTHON_BIN": sys.executable}
    env.update(extra)
    return env


def _run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=False, timeout=20)


def _bootstrap_cmd(profile: str, *extra: str) -> list[str]:
    return [sys.executable, str(BRIDGE_START), "--profile", profile, "--root", str(REPO_ROOT), "--python", sys.executable, *extra]


def test_hub_common_env_matches_rollout_model_via_bootstrap_and_start_sh(tmp_path: Path) -> None:
    """Common env доходит до child (bridge_start --dry-run-json/--exec и bash start.sh) с 0 mismatch."""
    root = tmp_path.resolve()
    dump_script = _write_dump_script(root)
    ledger = root / "shared" / "ops.sqlite"
    common_env = _write_common_env(
        root / "common-hub.env",
        [
            f'BRIDGE_OPERATION_LEDGER_PATH="{ledger}"',
            'BRIDGE_DURABLE_RETRY_LEDGER="true"',
            'BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB="1024"',
            'BRIDGE_EXIT_TIMEOUT_S="45"',
            'BRIDGE_MAX_CONCURRENT="64"',
        ],
    )
    state_dir, work_dir = root / "hub-blue" / "state", root / "hub-blue" / "work"
    state_dir.mkdir(parents=True)
    work_dir.mkdir(parents=True)
    gen_env = {
        "BRIDGE_COMMON_ENV_FILE": str(common_env),
        "BRIDGE_HOST": "127.0.0.1",
        "BRIDGE_PORT": "19882",
        "BRIDGE_STATE_DIR": str(state_dir),
        "BRIDGE_WORKSPACE": str(work_dir),
        "BRIDGE_GENERATION": "blue",
        "BRIDGE_KEY": "synthetic-hub-key",
    }
    plist = _write_plist(
        root / "hub-blue.plist", label="local.hub.blue", start_sh=HUB_START_SH, work_dir=work_dir, env_vars=gen_env, exit_timeout=45
    )
    gen = rollout_model.generation(plist, rollout_model.HUB_PROFILE)
    assert gen.effective is not None
    expected = gen.effective.env_dict()
    proc_env = _isolated_env(root / "home", gen_env)

    dry = _run(_bootstrap_cmd("hub", "--dry-run-json"), proc_env)
    assert dry.returncode == 0, dry.stderr
    dry_payload = cast(dict[str, object], json.loads(dry.stdout))
    dry_env = cast(dict[str, str], dry_payload["non_secret_env"])
    assert dry_payload["common_env_sha256"] == gen.effective.common_env_sha256
    assert dry_payload["operation_ledger_path"] == str(ledger)
    assert dry_env["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB"] == "1024"

    for cmd in (
        _bootstrap_cmd("hub", "--exec", "--server-cmd", sys.executable, str(dump_script)),
        ["bash", str(HUB_START_SH), "--server-cmd", sys.executable, str(dump_script)],
    ):
        res = _run(cmd, proc_env)
        assert res.returncode == 0, res.stderr
        child_env = cast(dict[str, str], json.loads(res.stdout)["env"])
        mismatches = {k: (expected[k], child_env.get(k)) for k in expected if child_env.get(k) != expected[k]}
        assert mismatches == {}
        assert child_env["BRIDGE_OPERATION_LEDGER_PATH"] == str(ledger)
        assert child_env["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB"] == "1024"


def test_agy_start_sh_effective_env_matches_rollout_model(tmp_path: Path) -> None:
    """bridges/agy-bridge/start.sh доставляет common env и совпадает с rollout_model.generation(AGY_PROFILE)."""
    root = tmp_path.resolve()
    dump_script = _write_dump_script(root)
    ledger = root / "shared" / "agy-ops.sqlite"
    common_env = _write_common_env(
        root / "common-agy.env",
        [
            f'BRIDGE_OPERATION_LEDGER_PATH="{ledger}"',
            'BRIDGE_DURABLE_RETRY_LEDGER="false"',
            'BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB="2048"',
            'AGY_RESIDENT_MAX_RSS_MB="768"',
            'BRIDGE_EXIT_TIMEOUT_S="30"',
        ],
    )
    work_dir, clean_home = root / "agy-green" / "work", root / "agy-green" / "clean-home"
    work_dir.mkdir(parents=True)
    clean_home.mkdir(parents=True)
    gen_env = {
        "BRIDGE_COMMON_ENV_FILE": str(common_env),
        "AGY_BRIDGE_HOST": "127.0.0.1",
        "AGY_BRIDGE_PORT": "19887",
        "AGY_BRIDGE_WORKSPACE": str(work_dir),
        "AGY_WORKSPACE": str(work_dir),
        "AGY_BRIDGE_ROOT": str(REPO_ROOT / "bridges" / "agy-bridge"),
        "AGY_BRIDGE_CLEAN_HOME": str(clean_home),
        "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(root / "agy-dynamic_config.json"),
        "AGY_BRIDGE_KEY": "synthetic-agy-key",
    }
    plist = _write_plist(
        root / "agy-green.plist", label="local.agy.green", start_sh=AGY_START_SH, work_dir=work_dir, env_vars=gen_env, exit_timeout=30
    )
    gen = rollout_model.generation(plist, rollout_model.AGY_PROFILE)
    assert gen.effective is not None
    expected = gen.effective.env_dict()

    res = _run(["bash", str(AGY_START_SH), "--server-cmd", sys.executable, str(dump_script)], _isolated_env(root / "home", gen_env))
    assert res.returncode == 0, res.stderr
    child_env = cast(dict[str, str], json.loads(res.stdout)["env"])
    mismatches = {k: (expected[k], child_env.get(k)) for k in expected if child_env.get(k) != expected[k]}
    assert mismatches == {}
    assert child_env["AGY_RESIDENT_MAX_RSS_MB"] == "768"
    assert child_env["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB"] == "2048"


def test_generation_override_allowed_for_non_shared_keys(tmp_path: Path) -> None:
    """Поколенческий env переопределяет common/default значения (не из SHARED_ONLY_KEYS)."""
    root = tmp_path.resolve()
    dump_script = _write_dump_script(root)
    common_env = _write_common_env(root / "common.env", ['BRIDGE_MAX_CONCURRENT="32"', 'BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB="512"'])
    proc_env = _isolated_env(
        root / "home",
        {"BRIDGE_COMMON_ENV_FILE": str(common_env), "BRIDGE_PORT": "29882", "BRIDGE_MAX_CONCURRENT": "96", "BRIDGE_KEY": "synthetic-hub-key"},
    )
    res = _run(["bash", str(HUB_START_SH), "--server-cmd", sys.executable, str(dump_script)], proc_env)
    assert res.returncode == 0, res.stderr
    child_env = cast(dict[str, str], json.loads(res.stdout)["env"])
    assert child_env["BRIDGE_PORT"] == "29882"
    assert child_env["BRIDGE_MAX_CONCURRENT"] == "96"
    assert child_env["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB"] == "512"


@pytest.mark.parametrize("shared_key", sorted(SHARED_ONLY_KEYS))
def test_generation_override_of_shared_only_key_fails_closed_78(tmp_path: Path, shared_key: str) -> None:
    """Переопределение SHARED_ONLY_KEYS поколением завершается fail-closed с кодом 78."""
    root = tmp_path.resolve()
    dump_script = _write_dump_script(root)
    common_env = _write_common_env(
        root / "common.env", ['BRIDGE_OPERATION_LEDGER_PATH="/tmp/shared.sqlite"', 'BRIDGE_DURABLE_RETRY_LEDGER="true"']
    )
    override_val = "/tmp/override.sqlite" if shared_key == "BRIDGE_OPERATION_LEDGER_PATH" else "false"
    proc_env = _isolated_env(
        root / "home", {"BRIDGE_COMMON_ENV_FILE": str(common_env), "BRIDGE_KEY": "synthetic-hub-key", shared_key: override_val}
    )
    for cmd in (_bootstrap_cmd("hub", "--dry-run-json"), ["bash", str(HUB_START_SH), "--server-cmd", sys.executable, str(dump_script)]):
        res = _run(cmd, proc_env)
        assert res.returncode == EX_CONFIG
        assert "GENERATION_OVERRIDE_FORBIDDEN" in res.stderr


@pytest.mark.parametrize("payload_tpl", ["$(touch {s})", "`touch {s}`", '16"; touch {s} #'])
def test_injection_payload_in_common_env_exits_78_without_side_effects(tmp_path: Path, payload_tpl: str) -> None:
    """Shell-инъекции $(...), backticks и ';' в common env отвергаются с 78 и не создают sentinel."""
    root = tmp_path.resolve()
    dump_script = _write_dump_script(root)
    sentinel = root / "pwned.sentinel"
    common_env = _write_common_env(root / "poison.env", [f'BRIDGE_MAX_CONCURRENT="{payload_tpl.format(s=sentinel)}"'])
    hub_env = _isolated_env(root / "home", {"BRIDGE_COMMON_ENV_FILE": str(common_env), "BRIDGE_KEY": "synthetic-hub-key"})
    agy_env = _isolated_env(root / "home", {"BRIDGE_COMMON_ENV_FILE": str(common_env), "AGY_BRIDGE_KEY": "synthetic-agy-key"})

    for cmd, env in (
        (_bootstrap_cmd("hub", "--exec", "--server-cmd", sys.executable, str(dump_script)), hub_env),
        (["bash", str(HUB_START_SH), "--server-cmd", sys.executable, str(dump_script)], hub_env),
        (["bash", str(AGY_START_SH), "--server-cmd", sys.executable, str(dump_script)], agy_env),
    ):
        res = _run(cmd, env)
        assert res.returncode == EX_CONFIG
        assert not sentinel.exists()


@pytest.mark.parametrize("case", ["mode_0644", "symlink"])
def test_insecure_mode_or_symlink_common_env_exits_78(tmp_path: Path, case: str) -> None:
    """Файл common env с правами 0644 или symlink отвергается с кодом 78."""
    root = tmp_path.resolve()
    dump_script = _write_dump_script(root)
    if case == "mode_0644":
        target = _write_common_env(root / "world.env", ['BRIDGE_MAX_CONCURRENT="32"'], mode=0o644)
        expected_code = "INSECURE_PERMISSIONS"
    else:
        real_file = _write_common_env(root / "real.env", ['BRIDGE_MAX_CONCURRENT="32"'], mode=0o600)
        target = root / "link.env"
        target.symlink_to(real_file)
        expected_code = "SYMLINK_FORBIDDEN"

    proc_env = _isolated_env(root / "home", {"BRIDGE_COMMON_ENV_FILE": str(target), "BRIDGE_KEY": "synthetic-hub-key"})
    for cmd in (_bootstrap_cmd("hub", "--dry-run-json"), ["bash", str(HUB_START_SH), "--server-cmd", sys.executable, str(dump_script)]):
        res = _run(cmd, proc_env)
        assert res.returncode == EX_CONFIG
        assert expected_code in res.stderr
