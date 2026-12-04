"""Тесты preflight-проверки PyYAML и унификации $PY в start.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
START_SCRIPT = REPO_ROOT / "start.sh"

_PYTHON_STUB_BODY = """#!/usr/bin/env bash
set -euo pipefail
if [ "${1:-}" = "-c" ]; then
  code="${2:-}"
  if [ "$code" = "import yaml" ]; then
    if [ "${STUB_YAML_OK:-0}" = "1" ]; then
      exit 0
    fi
    exit 1
  fi
  echo "STUB_CONFIG_CHECK"
  exit 0
fi
if [ "${1:-}" = "server.py" ]; then
  echo "STUB_SERVER_CALLED"
  exit 0
fi
exit 0
"""


def _write_executable(path: Path, content: str) -> Path:
    """Создаёт исполняемый shell-скрипт по указанному пути."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _prepare_safe_bin(base_dir: Path) -> Path:
    """Создаёт каталог безопасных заглушек системных утилит портов и процессов."""
    bin_dir = base_dir / "safe_bin"
    stub = "#!/usr/bin/env bash\nexit 1\n"
    for tool in ("lsof", "pgrep", "pkill", "killall", "fuser", "curl", "launchctl"):
        _write_executable(bin_dir / tool, stub)
    return bin_dir


def _build_case_env(
    space_dir: Path,
    home_dir: Path,
    safe_bin: Path,
    yaml_ok: bool,
) -> dict[str, str]:
    """Собирает изолированный env для запуска start.sh с временными директориями."""
    env = os.environ.copy()
    env.pop("BRIDGE_START_YAML_PREFLIGHT", None)
    env.pop("PYTHON_BIN", None)
    env["PATH"] = f"{safe_bin}:{env.get('PATH', '/usr/bin:/bin')}"
    env["ROOT"] = str(space_dir)
    env["HOME"] = str(home_dir)
    env["BRIDGE_PORT"] = "59882"
    env["PORT"] = "59882"
    env["BRIDGE_KEY"] = "test-bridge-key"
    env["STUB_YAML_OK"] = "1" if yaml_ok else "0"
    return env


def _setup_case(
    tmp_path: Path,
    preflight_mode: str | None,
    *,
    yaml_ok: bool,
    use_home_fallback: bool = False,
) -> tuple[Path, dict[str, str], Path]:
    """Готовит изолированное окружение с пробелами в путях для запуска start.sh."""
    space_dir = tmp_path / "dir with space"
    space_dir.mkdir(parents=True, exist_ok=True)
    home_dir = tmp_path / "home with space"
    home_dir.mkdir(parents=True, exist_ok=True)
    copied_start = space_dir / "start.sh"
    shutil.copy2(START_SCRIPT, copied_start)
    copied_start.chmod(0o755)
    (space_dir / "server.py").write_text("# stub\n", encoding="utf-8")
    env = _build_case_env(space_dir, home_dir, _prepare_safe_bin(tmp_path), yaml_ok)
    if use_home_fallback:
        py_stub = _write_executable(home_dir / ".local" / "bin" / "python3", _PYTHON_STUB_BODY)
    else:
        py_stub = _write_executable(space_dir / "python3", _PYTHON_STUB_BODY)
        env["PYTHON_BIN"] = str(py_stub)
    if preflight_mode is not None:
        env["BRIDGE_START_YAML_PREFLIGHT"] = preflight_mode
    return copied_start, env, py_stub


def _run_start(
    script_path: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Запускает изолированный start.sh и возвращает результат выполнения."""
    return subprocess.run(
        ["bash", str(script_path)],
        cwd=str(script_path.parent),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


def test_start_sh_syntax_valid() -> None:
    """Проверяет валидность bash-синтаксиса актуального start.sh."""
    proc = subprocess.run(
        ["bash", "-n", str(START_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("mode", [None, "enforce"])
def test_yaml_unavailable_enforce_and_default(
    tmp_path: Path,
    mode: str | None,
) -> None:
    """В режимах default и enforce при отсутствии yaml скрипт завершается с кодом 78."""
    script, env, py_stub = _setup_case(tmp_path, mode, yaml_ok=False)
    proc = _run_start(script, env)
    assert proc.returncode == 78
    assert "start_preflight yaml_unavailable" in proc.stderr
    assert f"python={py_stub}" in proc.stderr
    assert "STUB_CONFIG_CHECK" not in proc.stdout
    assert "STUB_SERVER_CALLED" not in proc.stdout


def test_yaml_unavailable_warn(tmp_path: Path) -> None:
    """В явном режиме warn пишется предупреждение, но сервер запускается."""
    script, env, py_stub = _setup_case(tmp_path, "warn", yaml_ok=False)
    proc = _run_start(script, env)
    assert proc.returncode == 0
    assert "start_preflight yaml_unavailable" in proc.stderr
    assert f"python={py_stub}" in proc.stderr
    assert "STUB_CONFIG_CHECK" in proc.stdout
    assert "STUB_SERVER_CALLED" in proc.stdout


@pytest.mark.parametrize("mode", ["enforc", "bogus", ""])
def test_yaml_unavailable_invalid_mode_fails_closed(tmp_path: Path, mode: str) -> None:
    """Невалидное значение BRIDGE_START_YAML_PREFLIGHT отвергается fail-closed кодом 78."""
    script, env, _ = _setup_case(tmp_path, mode, yaml_ok=True)
    proc = _run_start(script, env)
    assert proc.returncode == 78
    assert f"start_preflight invalid_mode value={mode}" in proc.stderr
    assert "STUB_CONFIG_CHECK" not in proc.stdout
    assert "STUB_SERVER_CALLED" not in proc.stdout


def test_yaml_unavailable_off(tmp_path: Path) -> None:
    """В режиме off проверка yaml отключена и предупреждение не печатается."""
    script, env, _ = _setup_case(tmp_path, "off", yaml_ok=False)
    proc = _run_start(script, env)
    assert proc.returncode == 0
    assert "yaml_unavailable" not in proc.stderr
    assert "STUB_CONFIG_CHECK" in proc.stdout
    assert "STUB_SERVER_CALLED" in proc.stdout


@pytest.mark.parametrize("mode", [None, "warn", "enforce", "off"])
def test_yaml_available_no_warnings(tmp_path: Path, mode: str | None) -> None:
    """При успешном import yaml предупреждений нет ни в одном режиме."""
    script, env, _ = _setup_case(tmp_path, mode, yaml_ok=True)
    proc = _run_start(script, env)
    assert proc.returncode == 0
    assert "yaml_unavailable" not in proc.stderr
    assert "STUB_CONFIG_CHECK" in proc.stdout
    assert "STUB_SERVER_CALLED" in proc.stdout


def test_home_fallback_with_spaces(tmp_path: Path) -> None:
    """Проверяет fallback $HOME/.local/bin/python3 при пути HOME с пробелами."""
    script, env, py_stub = _setup_case(
        tmp_path,
        "warn",
        yaml_ok=False,
        use_home_fallback=True,
    )
    proc = _run_start(script, env)
    assert proc.returncode == 0
    assert "start_preflight yaml_unavailable" in proc.stderr
    assert f"python={py_stub}" in proc.stderr
    assert "STUB_CONFIG_CHECK" in proc.stdout
    assert "STUB_SERVER_CALLED" in proc.stdout
