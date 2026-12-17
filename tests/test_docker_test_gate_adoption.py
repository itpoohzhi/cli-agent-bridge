"""Docker Test Gate adoption and CLAUDE_P_BRIDGE_WORKSPACE parity tests."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import cast

import pytest

REPO = Path(__file__).resolve().parents[1]
ENV_NAME = "CLAUDE_P_BRIDGE_WORKSPACE"
AGY_ENV_NAME = "AGY_BRIDGE_WORKSPACE"
CLAUDE_DIR = REPO / "bridges" / "claude-p-bridge"
AGY_DIR = REPO / "bridges" / "agy-bridge"
BRIDGES = [
    pytest.param(ENV_NAME, CLAUDE_DIR, id="claude-p"),
    pytest.param(AGY_ENV_NAME, AGY_DIR, id="agy"),
]

PROBE = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("claude_p_bridge_server_probe", sys.argv[1])
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)
if len(sys.argv) > 2 and sys.argv[2] == "mkdir":
    mod.WORKSPACE.mkdir(parents=True, exist_ok=True)
lifecycle = getattr(mod, "_LIFECYCLE", None)
lc = getattr(lifecycle, "workspace", mod.WORKSPACE)
print(json.dumps({"ws": str(mod.WORKSPACE), "lc": str(lc)}))
"""

BASE_TESTS = (
    "tests/test_drain_policy.py",
    "tests/test_drain_contract_http.py",
    "tests/test_drain_launchd_consistency.py",
    "tests/test_drain_multistep_restart.py",
    "tests/test_graceful_shutdown_drain.py",
    "tests/test_subbridge_graceful_drain.py",
    "tests/test_subbridge_lifecycle.py",
    "tests/test_stream_drain_finish_reason.py",
    "tests/test_model_lifecycle.py",
)

DEV_NAMES = {"pytest", "pytest-asyncio", "pytest-timeout", "ruff", "basedpyright"}
PIN_RE = re.compile(r"^[A-Za-z0-9_.\-]+==[^=<>~!,\s]+$")


def _probe(
    env_name: str, bridge_dir: Path, env_value: str | None, mkdir: bool = False
) -> dict[str, str]:
    """Import the bridge server in an isolated interpreter and report workspaces."""
    managed = {ENV_NAME, AGY_ENV_NAME}
    env = {k: v for k, v in os.environ.items() if k not in managed}
    env["PYTHONPATH"] = str(REPO)
    if env_value is not None:
        env[env_name] = env_value
    cmd = [sys.executable, "-c", PROBE, str(bridge_dir / "server.py")]
    if mkdir:
        cmd.append("mkdir")
    proc = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True, timeout=50, check=False)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.strip().splitlines()
    return cast(dict[str, str], json.loads(lines[-1]))


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


@pytest.mark.parametrize(("env_name", "bridge_dir"), BRIDGES)
def test_env_override_sets_workspace_and_lifecycle(
    tmp_path: Path, env_name: str, bridge_dir: Path
) -> None:
    custom = tmp_path / "isolated" / "custom-ws"
    result = _probe(env_name, bridge_dir, str(custom), mkdir=True)
    assert Path(result["ws"]) == custom
    assert Path(result["lc"]) == custom
    assert custom.is_dir()
    assert custom != bridge_dir / "workspace"


@pytest.mark.parametrize(("env_name", "bridge_dir"), BRIDGES)
@pytest.mark.parametrize("value", [None, "", "   "])
def test_unset_or_blank_env_falls_back_to_default(
    env_name: str, bridge_dir: Path, value: str | None
) -> None:
    result = _probe(env_name, bridge_dir, value)
    assert Path(result["ws"]) == bridge_dir / "workspace"
    assert Path(result["lc"]) == bridge_dir / "workspace"


def test_docker_test_gate_marker_contract() -> None:
    path = REPO / ".docker-test-gate.json"
    assert path.is_file()
    data = cast(object, json.loads(path.read_text(encoding="utf-8")))
    assert isinstance(data, dict)
    payload = cast(dict[str, object], data)
    assert set(payload) == {"schema", "profile"}
    assert payload["schema"] == "docker-test-gate-repo/v1"
    assert payload["profile"] == "cli-agent-bridge"


@pytest.mark.parametrize("test_path", BASE_TESTS)
def test_ci_preserves_base_tests(test_path: str) -> None:
    assert test_path in _read(".github/workflows/ci.yml")


def test_ci_preserves_gates_and_macos_job() -> None:
    ci = _read(".github/workflows/ci.yml")
    assert "BRIDGE_DRAIN_POLICY_ENABLED=0" in ci
    assert "ruff check" in ci
    assert "basedpyright" in ci
    assert re.search(r"^  drain-macos:\s*$", ci, re.MULTILINE)
    assert "macos-latest" in ci


def _project() -> dict[str, object]:
    data = tomllib.loads(_read("pyproject.toml"))
    return cast(dict[str, object], data["project"])


def _names(specs: list[str]) -> set[str]:
    return {re.split(r"[=<>!~]", spec, maxsplit=1)[0].strip().lower() for spec in specs}


def test_pyproject_requires_python_313() -> None:
    assert _project()["requires-python"] == ">=3.13"


def test_pyproject_dependencies_are_exact_pins() -> None:
    project = _project()
    deps = cast(list[str], project["dependencies"])
    optional = cast(dict[str, list[str]], project["optional-dependencies"])
    dev = optional["dev"]
    for spec in [*deps, *dev]:
        assert PIN_RE.match(spec) or spec == "duckdb>=1.0.0", spec
    assert _names(deps) == {"pyyaml", "duckdb"}
    assert _names(dev) == DEV_NAMES


@pytest.mark.parametrize(
    "token",
    [
        "run_docker_test_gate.py",
        ".docker-test-gate.json",
        ENV_NAME,
        "AGY_BRIDGE_WORKSPACE",
        "drain-macos",
    ],
)
def test_agents_md_documents_adoption(token: str) -> None:
    assert token in _read("AGENTS.md")
