"""Regression for 76723e65: managed rollout must preserve critical dotenv flags."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys

import pytest

from core.bridge_env_parity import (
    CRITICAL_HUB_NONSECRET_FLAGS, check_common_env_dotenv_parity,
    check_managed_dotenv_file_parity, extract_nonsecret_dotenv_keys, parse_ack_dropped_keys,
)
from core.bridge_env_schema import BridgeProfileName, FORBIDDEN_COMMON_KEYS, GENERATION_ONLY_KEYS
from deploy.rollout_checks import preflight
from deploy.rollout_model import AGY_PROFILE, HUB_PROFILE, Generation, RolloutError, generation

REPO = Path(__file__).resolve().parents[1]
FLAGS = {"BRIDGE_MODEL_FALLBACK_ENABLED": "true", "BRIDGE_NONSTREAM_FIRST_PROGRESS_TIMEOUT_S": "1500"}
DOTENV = "\n".join(f"{key}={value}" for key, value in FLAGS.items()) + (
    "\nBRIDGE_KEY=super-secret-value-123\nNEURALWATT_API_KEY=sk-secret-999\n"
)


@pytest.fixture(autouse=True)
def isolated_parity_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_DOTENV_PARITY_PATH", raising=False)
    monkeypatch.delenv("BRIDGE_ENV_PARITY_ACK_DROPPED", raising=False)


def _common(root: Path, flags: dict[str, str]) -> Path:
    path = root / "hub.common.env"
    entries = {"BRIDGE_OPERATION_LEDGER_PATH": str(root / "shared" / "ledger.sqlite3"),
               "BRIDGE_DURABLE_RETRY_LEDGER": "false", **flags}
    path.write_text("\n".join(f"{key}={json.dumps(value)}" for key, value in entries.items()) + "\n")
    path.chmod(0o600)
    return path


def _pair(root: Path, common: Path, profile: BridgeProfileName = "hub") -> tuple[Generation, Generation]:
    service = HUB_PROFILE if profile == "hub" else AGY_PROFILE
    items: list[Generation] = []
    for color, port in (("blue", 19882), ("green", 19883)):
        base = root / color
        release = base / "release"
        bridge_root = release / service.release_subpath
        bridge_root.mkdir(parents=True)
        entry = bridge_root / "start.sh"
        entry.write_text("#!/bin/bash\n")
        work, state, cwd = base / "workspace", base / "state", base / "cwd"
        for directory in (work, state, cwd):
            directory.mkdir()
        env = {"BRIDGE_COMMON_ENV_FILE": str(common), service.port_env: str(port)}
        if profile == "hub":
            env.update(BRIDGE_WORKSPACE=str(work), BRIDGE_STATE_DIR=str(state))
        else:
            clean = base / "clean-home"
            clean.mkdir()
            env.update(AGY_BRIDGE_ROOT=str(bridge_root), AGY_BRIDGE_WORKSPACE=str(work),
                       AGY_WORKSPACE=str(work), AGY_BRIDGE_CLEAN_HOME=str(clean))
        plist = root / f"{color}.plist"
        plist.write_bytes(plistlib.dumps({"Label": f"local.{color}", "ProgramArguments": ["/bin/bash", str(entry)],
                                         "WorkingDirectory": str(cwd), "ExitTimeOut": 45, "EnvironmentVariables": env}))
        items.append(generation(plist, service))
    return items[0], items[1]


def _runner(argv: Sequence[str], timeout: float) -> str:
    assert timeout > 0 and argv[0] == "git"
    return argv[2]


def test_76723e65_missing_flags_stop_before_commands_without_secrets(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    dotenv = root / ".env"
    dotenv.write_text(DOTENV)
    blue, green = _pair(root, _common(root, {}))
    calls: list[tuple[str, ...]] = []

    def runner(argv: Sequence[str], timeout: float) -> str:
        calls.append(tuple(argv))
        return _runner(argv, timeout)

    with pytest.raises(RolloutError) as exc:
        preflight(HUB_PROFILE, blue, green, runner, 5, 0, dotenv_path=dotenv)
    message = str(exc.value)
    assert "MISSING_CRITICAL_COMMON_ENV_FLAGS" in message
    assert all(key in message for key in FLAGS)
    assert all(secret not in message for secret in (
        "super-secret-value-123", "sk-secret-999", "BRIDGE_KEY", "NEURALWATT_API_KEY", "1500", "true",
    ))
    assert calls == []


def test_restored_common_flags_pass(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    dotenv = root / ".env"
    dotenv.write_text(DOTENV)
    blue, green = _pair(root, _common(root, FLAGS))
    preflight(HUB_PROFILE, blue, green, _runner, 5, 0, dotenv_path=dotenv)


def test_env_override_ack_and_explicit_path_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    dotenv = root / ".env"
    dotenv.write_text(DOTENV)
    blue, green = _pair(root, _common(root, {}))
    monkeypatch.setenv("BRIDGE_DOTENV_PARITY_PATH", str(dotenv))
    with pytest.raises(RolloutError, match="MISSING_CRITICAL_COMMON_ENV_FLAGS"):
        preflight(HUB_PROFILE, blue, green, _runner, 5, 0)
    monkeypatch.setenv("BRIDGE_ENV_PARITY_ACK_DROPPED", ", ".join(FLAGS))
    preflight(HUB_PROFILE, blue, green, _runner, 5, 0)
    monkeypatch.delenv("BRIDGE_ENV_PARITY_ACK_DROPPED")
    monkeypatch.setenv("BRIDGE_DOTENV_PARITY_PATH", "")
    preflight(HUB_PROFILE, blue, green, _runner, 5, 0)
    with pytest.raises(RolloutError, match="MISSING_CRITICAL_COMMON_ENV_FLAGS"):
        preflight(HUB_PROFILE, blue, green, _runner, 5, 0, dotenv_path=dotenv)


def test_agy_never_loaded_hub_dotenv_flags(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    dotenv = root / ".env"
    dotenv.write_text(DOTENV)
    blue, green = _pair(root, _common(root, {}), "agy")
    preflight(AGY_PROFILE, blue, green, _runner, 5, 0, dotenv_path=dotenv)
    assert extract_nonsecret_dotenv_keys(DOTENV, profile="agy") == ()


def test_default_home_path_and_synthetic_pair_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    (root / ".dsh").mkdir()
    (root / ".dsh" / ".env").write_text(DOTENV)
    monkeypatch.setattr(Path, "home", lambda: root)
    pair = _pair(root, _common(root, {}))
    # Synthetic pytest paths must not accidentally read the host's live dotenv.
    synthetic: list[Generation] = []
    deployed: list[Generation] = []
    for item in pair:
        assert item.effective is not None
        synthetic.append(item._replace(effective=replace(item.effective, common_env_path="/pytest-isolated/hub.env")))
        deployed.append(item._replace(effective=replace(item.effective, common_env_path="/shared/hub.env")))
    preflight(HUB_PROFILE, *synthetic, _runner, 5, 0)
    with pytest.raises(RolloutError, match="MISSING_CRITICAL_COMMON_ENV_FLAGS"):
        preflight(HUB_PROFILE, *deployed, _runner, 5, 0)


def test_extract_names_only_filters_secrets_and_generation_keys() -> None:
    secret_parts = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "AUTH", "CRED", "COOKIE",
                    "SALT", "PRIVATE", "CERT", "BEARER")
    unsafe = FORBIDDEN_COMMON_KEYS | GENERATION_ONLY_KEYS | {
        f"BRIDGE_{part}{suffix}" for part in secret_parts for suffix in ("", "_ENABLED")
    } | {"BRIDGE_auth_ENABLED"}
    raw = "\n".join(f"{key}=sensitive-value" for key in unsafe)
    raw += ("\n# BRIDGE_COMMENT=true\n export\tBRIDGE_MODEL_FALLBACK_ENABLED=true\n"
            "BRIDGE_MODEL_FALLBACK_ENABLED=false\n\tBRIDGE_Z_SAFE=arbitrary=value\n"
            "BRIDGE_A_SAFE=\nBRIDGE_BAD =true\nexport BRIDGE_NO_ASSIGN\n")
    assert extract_nonsecret_dotenv_keys(raw, profile="hub") == (
        "BRIDGE_A_SAFE", "BRIDGE_MODEL_FALLBACK_ENABLED", "BRIDGE_Z_SAFE",
    )


def test_file_helper_skips_symlink_missing_and_directory(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(DOTENV)
    link = tmp_path / "linked.env"
    link.symlink_to(dotenv)
    for path in (link, tmp_path / "missing", tmp_path):
        report = check_managed_dotenv_file_parity(profile="hub", effective_keys=(), dotenv_path=path)
        assert report.ok and report.dropped_critical == report.dropped_other == ()
    dotenv.write_bytes(DOTENV.encode() + b"\xff\nBRIDGE_OTHER=true\n")
    report = check_managed_dotenv_file_parity(profile="hub", effective_keys=FLAGS, dotenv_path=dotenv)
    assert report.ok and report.dropped_other == ("BRIDGE_OTHER",)


@pytest.mark.parametrize("key", sorted(CRITICAL_HUB_NONSECRET_FLAGS))
def test_each_critical_flag_and_ack(key: str) -> None:
    report = check_common_env_dotenv_parity(profile="hub", dotenv_nonsecret_keys=(key, "BRIDGE_OTHER", key),
                                          effective_keys=())
    assert not report.ok and report.dropped_critical == (key,) and report.dropped_other == ("BRIDGE_OTHER",)
    assert check_common_env_dotenv_parity(profile="hub", dotenv_nonsecret_keys=(key,), effective_keys=(key,)).ok
    assert check_common_env_dotenv_parity(profile="hub", dotenv_nonsecret_keys=(key,), effective_keys=(),
                                         acknowledged_dropped_keys=(key,)).ok


def test_ack_parser() -> None:
    assert parse_ack_dropped_keys(None) == parse_ack_dropped_keys("") == frozenset()
    assert parse_ack_dropped_keys(" BRIDGE_ONE, ,BRIDGE_TWO,BRIDGE_ONE,bad-key,LOWER_case,X,3BAD,A=B") == {
        "BRIDGE_ONE", "BRIDGE_TWO",
    }


def test_start_sh_common_flag_reaches_child_and_secret_free_receipt(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / ".dsh").mkdir()
    (root / ".dsh" / ".env").write_text(DOTENV)
    common = _common(root, FLAGS)
    receipt = root / "runtime-receipt.json"
    child = root / "dump.py"
    child.write_text("import json, os; print(json.dumps({k: os.environ[k] for k in "
                     "('BRIDGE_MODEL_FALLBACK_ENABLED', 'BRIDGE_NONSTREAM_FIRST_PROGRESS_TIMEOUT_S')}))\n")
    env = {"HOME": str(root), "PATH": os.defpath, "PYTHON_BIN": sys.executable,
           "BRIDGE_COMMON_ENV_FILE": str(common), "BRIDGE_RUNTIME_RECEIPT_PATH": str(receipt)}
    result = subprocess.run(["/bin/bash", str(REPO / "start.sh"), "--", "--server-cmd", sys.executable, str(child)],
                            cwd=root, env=env, capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == FLAGS
    payload = receipt.read_text()
    assert json.loads(payload)["non_secret_env"]["BRIDGE_MODEL_FALLBACK_ENABLED"] == "true"
    assert "BRIDGE_KEY" not in payload and "super-secret-value-123" not in payload
