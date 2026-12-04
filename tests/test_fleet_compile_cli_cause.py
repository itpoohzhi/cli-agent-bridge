"""Проверяет диагностику причины ошибки компиляции и выбор интерпретатора."""

import subprocess
import sys
from pathlib import Path

import pytest

from tools import routing_weights


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_compile_error_reports_yaml_root_cause(tmp_path: Path) -> None:
    """CLI возвращает RC=1 и показывает первопричину недоступности YAML."""
    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            str(REPO_ROOT / "tools" / "fleet_compile.py"),
            "--check",
            "--state-dir",
            str(tmp_path / "state"),
            "--output",
            str(tmp_path / "fleet.json"),
            "--sidecar",
            str(tmp_path / "catalog.lock.json"),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 1
    assert "reason=header_unreadable" in completed.stderr
    assert "cause=yaml_unavailable" in completed.stderr


def test_find_compile_python_prefers_python_bin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PYTHON_BIN проверяется раньше BRIDGE_COMPILE_PYTHON."""
    python_bin = "/preferred/python"
    bridge_bin = "/secondary/python"
    monkeypatch.setenv("PYTHON_BIN", python_bin)
    monkeypatch.setenv("BRIDGE_COMPILE_PYTHON", bridge_bin)
    calls: list[list[str]] = []

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(routing_weights.subprocess, "run", fake_run)

    assert routing_weights._find_compile_python() == python_bin
    assert len(calls) == 1
    assert calls[0][0] == python_bin
