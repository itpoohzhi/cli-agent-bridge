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

from adapters.bridge_env_io import read_dotenv_for_parity

from core.bridge_env_parity import (
    CRITICAL_HUB_NONSECRET_FLAGS, check_common_env_dotenv_parity,
    extract_nonsecret_dotenv_keys, parse_ack_dropped_keys,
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
            env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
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
    with pytest.raises(RolloutError, match="STOP: DOTENV_PARITY_SOURCE_INVALID"):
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


def test_pytest_production_path_checks_default_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve() / "pytest-production"
    root.mkdir()
    (root / ".dsh").mkdir()
    (root / ".dsh" / ".env").write_text(DOTENV)
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.delenv("BRIDGE_DOTENV_PARITY_PATH")
    pair = _pair(root, _common(root, {}))
    with pytest.raises(RolloutError, match="MISSING_CRITICAL_COMMON_ENV_FLAGS"):
        preflight(HUB_PROFILE, *pair, _runner, 5, 0)


def test_optional_default_missing_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.delenv("BRIDGE_DOTENV_PARITY_PATH")
    preflight(HUB_PROFILE, *_pair(root, _common(root, {})), _runner, 5, 0)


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


@pytest.mark.parametrize("source", ["argument", "environment", "default"])
@pytest.mark.parametrize("kind", ["symlink", "directory", "missing"])
def test_invalid_parity_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, kind: str) -> None:
    root = tmp_path.resolve()
    pair = _pair(root, _common(root, {}))
    (root / ".dsh").mkdir()
    path = root / ".dsh" / ".env"
    if kind == "symlink":
        target = root / "target.env"
        target.write_text(DOTENV)
        path.symlink_to(target)
    elif kind == "directory":
        path.mkdir()
    monkeypatch.setenv("HOME", str(root))
    if source == "default":
        monkeypatch.delenv("BRIDGE_DOTENV_PARITY_PATH")
    else:
        monkeypatch.setenv("BRIDGE_DOTENV_PARITY_PATH", str(path))
    if kind == "missing" and source == "default":
        preflight(HUB_PROFILE, *pair, _runner, 5, 0)
        return
    code = "MISSING" if kind == "missing" else "INVALID"
    with pytest.raises(RolloutError, match=f"STOP: DOTENV_PARITY_SOURCE_{code}"):
        preflight(HUB_PROFILE, *pair, _runner, 5, 0, dotenv_path=path if source == "argument" else None)


@pytest.mark.parametrize("raw", ["", " \t "])
def test_empty_override_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    root = tmp_path.resolve()
    pair = _pair(root, _common(root, {}))
    monkeypatch.setenv("BRIDGE_DOTENV_PARITY_PATH", raw)
    with pytest.raises(RolloutError, match="STOP: DOTENV_PARITY_SOURCE_INVALID"):
        preflight(HUB_PROFILE, *pair, _runner, 5, 0)


@pytest.mark.parametrize("source", ["argument", "environment"])
def test_tilde_and_bom_block_missing_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    root = tmp_path.resolve()
    (root / ".env").write_text("\ufeffBRIDGE_MODEL_FALLBACK_ENABLED=true\n")
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("BRIDGE_DOTENV_PARITY_PATH", "  ~/.env  ")
    assert extract_nonsecret_dotenv_keys("\ufeffBRIDGE_MODEL_FALLBACK_ENABLED=true", profile="hub") == (
        "BRIDGE_MODEL_FALLBACK_ENABLED",
    )
    with pytest.raises(RolloutError, match="MISSING_CRITICAL_COMMON_ENV_FLAGS"):
        preflight(HUB_PROFILE, *_pair(root, _common(root, {})), _runner, 5, 0,
                  dotenv_path=Path("~/.env") if source == "argument" else None)


def test_permission_error_wrapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    pair = _pair(root, _common(root, {}))
    path = root / ".env"
    path.write_text(DOTENV)

    def denied(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("adapters.bridge_env_io.os.fdopen", denied)
    with pytest.raises(RolloutError, match="STOP: DOTENV_PARITY_READ_ERROR"):
        preflight(HUB_PROFILE, *pair, _runner, 5, 0, dotenv_path=path)


@pytest.mark.parametrize("color", ["blue", "green"])
def test_either_side_missing_flag_blocks(tmp_path: Path, color: str) -> None:
    root = tmp_path.resolve()
    pair = list(_pair(root, _common(root, FLAGS)))
    index = 0 if color == "blue" else 1
    effective = pair[index].effective
    assert effective is not None
    pair[index] = pair[index]._replace(effective=replace(
        effective, merged_env=tuple((key, value) for key, value in effective.merged_env if key not in FLAGS),
    ))
    dotenv = root / ".env"
    dotenv.write_text(DOTENV)
    with pytest.raises(RolloutError, match="MISSING_CRITICAL_COMMON_ENV_FLAGS"):
        preflight(HUB_PROFILE, *pair, _runner, 5, 0, dotenv_path=dotenv)


def test_reader_replaces_invalid_utf8(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_bytes(b"\xef\xbb\xbfBRIDGE_OTHER=\xff\n")
    assert read_dotenv_for_parity(path, required=True) == "BRIDGE_OTHER=\ufffd\n"


@pytest.mark.parametrize("key", sorted(CRITICAL_HUB_NONSECRET_FLAGS))
def test_each_critical_flag_and_ack(key: str) -> None:
    assert extract_nonsecret_dotenv_keys(f"{key}=1\n", profile="hub") == (key,)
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
