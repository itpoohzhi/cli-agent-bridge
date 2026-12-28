"""Проверки фактических окружений на границах запуска agy."""

from __future__ import annotations

# pyright: strict

import json
import os
import plistlib
import subprocess
import sys
from collections.abc import Mapping, Sequence
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Final, NoReturn, Protocol, cast
from unittest.mock import Mock

import pytest

from core.agy_egress_env import EGRESS_ENV_BIN_ENV, apply_agy_egress_env
from core.agy_models_stream_runner import default_agy_models_runner
from core.agy_storage_policy import check_launchd_plist_agy_storage
from deploy import generation_invariants as generation
from deploy import rollout_checks, rollout_model

_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
_BRIDGE: Final[Path] = _ROOT / "bridges" / "agy-bridge"
_KEY: Final[str] = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
_INPUTS: Final[tuple[str | None, ...]] = (None, "", "0", "1", "false")
class _SpawnCaptured(Exception):
    """Остановить тест непосредственно на границе Popen или execve."""


class _DirectConfig(Protocol):
    def apply_direct_mode_policy(
        self, env: dict[str, str], *, config_path: Path
    ) -> dict[str, str]: ...


class _DecisionKinds(Protocol):
    HOST: object


class _Dispatch(Protocol):
    DecisionKind: _DecisionKinds

    def run_dispatch(
        self, argv: Sequence[str], *, cwd: Path, env: Mapping[str, str]
    ) -> int: ...


def _env(initial: str | None) -> dict[str, str]:
    env = {"HOME": "/isolated/home"}
    if initial is not None:
        env[_KEY] = initial
    return env


def _resolver(tmp_path: Path) -> Path:
    payload = {
        "front_alive": True,
        "georouter_alive": True,
        "front_host": "127.0.0.1",
        "front_port": 18080,
        "georouter_host": "127.0.0.1",
        "georouter_port": 18081,
        "proxy_url": "http://127.0.0.1:18080",
    }
    script = tmp_path / "agy-egress-env"
    _ = script.write_text(
        "#!/bin/sh\n"
        'test "$1" = "--json" || exit 2\n'
        'test "$AGY_EGRESS_NO_FALLBACK" = "1" || exit 3\n'
        f"printf '%s\\n' '{json.dumps(payload)}'\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    return script


@pytest.mark.parametrize("initial", _INPUTS)
def test_egress_child_env(tmp_path: Path, initial: str | None) -> None:
    source = _env(initial)
    original = source.copy()
    resolver_env = {EGRESS_ENV_BIN_ENV: str(_resolver(tmp_path)), _KEY: "0"}
    child = apply_agy_egress_env(source, source_env=resolver_env)
    assert child[_KEY] == "1"
    assert child["HOME"] == original["HOME"]
    assert child["HTTPS_PROXY"] == "http://127.0.0.1:18080"
    assert child["CLOUD_CODE_URL"] == "http://127.0.0.1:18081/cloudcode"
    assert EGRESS_ENV_BIN_ENV not in child
    assert source == original
    assert resolver_env[_KEY] == "0"


@pytest.mark.parametrize("initial", _INPUTS)
def test_models_popen_child_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: str | None
) -> None:
    binary = tmp_path / "agy.real"
    _ = binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o700)
    monkeypatch.setenv("AGY_BIN", str(binary))
    if initial is None:
        monkeypatch.delenv(_KEY, raising=False)
    else:
        monkeypatch.setenv(_KEY, initial)

    def capture(
        argv: list[str], *, env: Mapping[str, str], **_kwargs: object
    ) -> NoReturn:
        assert argv == [str(binary), "models"]
        assert env is not os.environ
        assert env.get(_KEY) == "1"
        assert env.get("AGY_BIN") == str(binary)
        raise _SpawnCaptured

    monkeypatch.setattr(subprocess, "Popen", capture)
    with pytest.raises(_SpawnCaptured):
        _ = default_agy_models_runner(timeout_s=2.0, max_output_bytes=1024)
    assert os.environ.get(_KEY) == initial


@pytest.mark.parametrize("initial", _INPUTS)
@pytest.mark.parametrize(
    ("mode", "expected_direct"),
    (("inherit", "original"), ("direct", "1"), ("georouter", "0")),
)
def test_standalone_direct_mode_child_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial: str | None,
    mode: str,
    expected_direct: str,
) -> None:
    monkeypatch.setattr(sys, "path", [str(_BRIDGE), *sys.path])
    config = cast(_DirectConfig, cast(object, import_module("agy_runtime.long_session_config")))
    monkeypatch.setenv("AGY_BRIDGE_DIRECT_MODE", mode)
    path = tmp_path / "dynamic_config.json"
    _ = path.write_text("{}", encoding="utf-8")
    env = _env(initial)
    env["AGY_DIRECT"] = "original"
    child = config.apply_direct_mode_policy(env, config_path=path)
    assert child[_KEY] == "1"
    assert env[_KEY] == "1"
    assert child["HOME"] == "/isolated/home"
    assert child["AGY_DIRECT"] == expected_direct


def _host_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[_Dispatch, Mock]:
    monkeypatch.setattr(sys, "path", [str(_BRIDGE / "docker_launcher"), *sys.path])
    dispatch = cast(_Dispatch, cast(object, import_module("agy_docker.dispatch")))
    cfg = SimpleNamespace(
        host_cli=tmp_path / "agy.real", dispatch_log=tmp_path / "audit.log", require_slot=False
    )
    decision = SimpleNamespace(
        kind=dispatch.DecisionKind.HOST,
        reason="test-fallback",
        identity=SimpleNamespace(slot="test-slot", digest="test-digest"),
    )
    audit = Mock()
    monkeypatch.setattr(dispatch, "load_docker_config", Mock(return_value=cfg))
    monkeypatch.setattr(dispatch, "evaluate_policy", Mock(return_value=decision))
    monkeypatch.setattr(dispatch, "append_fallback_log", audit)
    return dispatch, audit


@pytest.mark.parametrize("initial", _INPUTS)
def test_host_execve_uses_effective_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: str | None
) -> None:
    dispatch, audit = _host_dispatch(tmp_path, monkeypatch)
    if initial is None:
        monkeypatch.delenv(_KEY, raising=False)
    else:
        monkeypatch.setenv(_KEY, initial)
    monkeypatch.setenv("HOME", "/parent/home")
    monkeypatch.setenv("PATH", "/parent/bin")
    monkeypatch.setenv("AGY_REQUEST_ID", "parent-request")
    env = {"AGY_REQUEST_ID": "test-request"}
    original = env.copy()

    def capture(path: str, argv: list[str], child: Mapping[str, str]) -> NoReturn:
        audit.assert_called_once_with(
            tmp_path / "audit.log", reason="test-fallback", slot="test-slot",
            cwd=str(tmp_path.resolve()), req_id="test-request",
        )
        assert path == str(tmp_path / "agy.real")
        assert argv == [path, "models"]
        assert child is not os.environ
        assert child == {**os.environ, _KEY: "1"}
        raise _SpawnCaptured

    monkeypatch.setattr(os, "execve", capture)
    with pytest.raises(_SpawnCaptured):
        _ = dispatch.run_dispatch(["models"], cwd=tmp_path, env=env)
    assert env == original
    assert os.environ.get(_KEY) == initial


def test_launchd_template_storage() -> None:
    template = _ROOT / "deploy" / "launchd" / "com.user.dsh-hub-generation.plist.in"
    plist = cast(dict[str, object], plistlib.loads(template.read_bytes()))
    env = cast(dict[str, str], plist["EnvironmentVariables"])
    assert env[_KEY] == "1"
    assert check_launchd_plist_agy_storage(env) == []


def _side(initial: str | None) -> generation.GenerationPairSide:
    side = Mock(
        spec=generation.GenerationPairSide,
        profile="hub",
        effective=SimpleNamespace(managed=False, env_dict=lambda: _env(initial)),
    )
    return cast(generation.GenerationPairSide, side)


@pytest.mark.parametrize("initial", _INPUTS)
def test_generation_plist_storage(initial: str | None) -> None:
    side = _side(initial)
    if initial == "1":
        generation.validate_agy_storage_plist_env(side)
        return
    with pytest.raises(generation.PairInvariantError) as caught:
        generation.validate_agy_storage_plist_env(side)
    assert caught.value.code == "AGY_FILE_STORAGE_MISSING"


@pytest.mark.parametrize("blue_value,green_value", ((None, "1"), ("1", "0"), ("1", "1")))
def test_generation_pair_storage_is_opt_in(
    monkeypatch: pytest.MonkeyPatch, blue_value: str | None, green_value: str
) -> None:
    monkeypatch.setattr(generation, "_validate_generation_layout", Mock())
    monkeypatch.setattr(generation, "validate_sq_generation_isolation", Mock())
    blue, green = _side(blue_value), _side(green_value)
    generation.validate_generation_pair(blue, green)
    if blue_value == green_value == "1":
        generation.validate_generation_pair(blue, green, require_agy_storage=True)
        return
    with pytest.raises(generation.PairInvariantError) as caught:
        generation.validate_generation_pair(blue, green, require_agy_storage=True)
    assert caught.value.code == "AGY_FILE_STORAGE_MISSING"


def _hub_generation(
    tmp_path: Path, common: Path | None, color: str, port: int, storage: str | None
) -> rollout_model.Generation:
    base = tmp_path / color
    base.mkdir()
    entry = base / "entry.sh"
    _ = entry.write_text("#!/bin/bash\n", encoding="utf-8")
    entry.chmod(0o755)
    work, state, cwd = base / "workspace", base / "state", base / "cwd"
    for directory in (work, state, cwd):
        directory.mkdir()
    env: dict[str, str] = {
        rollout_model.HUB_PROFILE.port_env: str(port),
        "BRIDGE_WORKSPACE": str(work),
        "BRIDGE_STATE_DIR": str(state),
    }
    if common is not None:
        env["BRIDGE_COMMON_ENV_FILE"] = str(common)
    if storage is not None:
        env[_KEY] = storage
    plist = tmp_path / f"{color}.plist"
    payload: dict[str, object] = {
        "Label": f"local.{color}",
        "ProgramArguments": ["/bin/bash", str(entry)],
        "WorkingDirectory": str(cwd),
        "ExitTimeOut": 45,
        "EnvironmentVariables": env,
    }
    _ = plist.write_bytes(plistlib.dumps(payload))
    return rollout_model.generation(plist, rollout_model.HUB_PROFILE)


@pytest.mark.parametrize("managed,green_storage", ((True, None), (True, ""), (True, "0"), (True, "1"), (False, None), (False, ""), (False, "0")))
def test_rollout_preflight_blocks_staged_green_without_agy_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: bool, green_storage: str | None
) -> None:
    from dataclasses import replace as _replace
    monkeypatch.setenv(_KEY, "1")
    monkeypatch.delenv("BRIDGE_DOTENV_PARITY_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    common = tmp_path / "common.env" if managed else None
    if common is not None:
        ledger = tmp_path / "shared" / "ledger.sqlite3"
        _ = common.write_text(f'BRIDGE_OPERATION_LEDGER_PATH="{ledger}"\nBRIDGE_DURABLE_RETRY_LEDGER="false"\n', encoding="utf-8")
        common.chmod(0o600)
    profile = rollout_model.HUB_PROFILE if managed else _replace(rollout_model.HUB_PROFILE, strict=True)
    blue = _hub_generation(tmp_path, common, "blue", 19882, None)
    green = _hub_generation(tmp_path, common, "green", 19883, green_storage)
    def _runner(_argv: Sequence[str], _timeout: float) -> str: return ""
    if green_storage == "1":
        rollout_checks.preflight(profile, blue, green, _runner, 5.0, 0)
        return
    with pytest.raises(rollout_model.RolloutError, match="AGY_FILE_STORAGE_MISSING"):
        rollout_checks.preflight(profile, blue, green, _runner, 5.0, 0)
