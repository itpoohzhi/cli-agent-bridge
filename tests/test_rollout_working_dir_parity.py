"""L1: паритет WorkingDirectory с релизом поколения и путь политики fleet_check."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, NoReturn, cast

import pytest

from deploy import rollout_checks
from deploy.rollout_model import Generation

_FLEET_CHECK = Path(__file__).resolve().parents[1] / "fleet_check.py"


class _ReachedAfterParityError(Exception):
    """preflight прошёл проверку WorkingDirectory и дошёл до следующего шага."""


def _generation(label: str, release: Path, working_dir: Path, *, entrypoint: Path | None = None) -> Generation:
    """Настоящий Generation с реальными полями."""
    return Generation(
        label=label,
        port=19882 if "blue" in label else 19883,
        state=release / "state",
        plist_path=release / f"{label}.plist",
        release=release,
        workspace=release / "workspace",
        exit_timeout=300,
        entrypoint=entrypoint,
        writes=(release / "state", release / "workspace", working_dir),
    )


def _aligned(tmp_path: Path, label: str = "hub-blue") -> Generation:
    release = tmp_path / "releases" / "new"
    return _generation(label, release, release)


def _drifted(tmp_path: Path, label: str = "hub-green") -> Generation:
    releases = tmp_path / "releases"
    return _generation(label, releases / "260157a0", releases / "471316b8")


def test_drifted_active_warns_and_succeeds(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rollout_checks.check_working_dir_parity(_drifted(tmp_path), _aligned(tmp_path))

    assert "WARNING: active hub-green WorkingDirectory" in capsys.readouterr().err


def test_drifted_candidate_is_blocked(tmp_path: Path) -> None:
    with pytest.raises(rollout_checks.RolloutError, match="candidate hub-green WorkingDirectory"):
        rollout_checks.check_working_dir_parity(_aligned(tmp_path), _drifted(tmp_path))


def test_nested_stale_agy_candidate_is_blocked(tmp_path: Path) -> None:
    releases = tmp_path / "releases"
    candidate = _generation("agy-green", releases / "new", releases / "stale" / "bridges" / "agy-bridge")

    with pytest.raises(rollout_checks.RolloutError, match="candidate agy-green WorkingDirectory"):
        rollout_checks.check_working_dir_parity(_aligned(tmp_path), candidate)


def test_poisoned_entrypoint_does_not_excuse_stale_working_dir(tmp_path: Path) -> None:
    releases = tmp_path / "releases"
    stale = releases / "stale"
    candidate = _generation("hub-green", releases / "new", stale, entrypoint=stale / "start.sh")

    with pytest.raises(rollout_checks.RolloutError, match="candidate hub-green WorkingDirectory"):
        rollout_checks.check_working_dir_parity(_aligned(tmp_path), candidate)


@pytest.mark.parametrize(
    ("release", "working_dir"),
    [
        ("releases/new", "releases/new"),
        ("releases/new", "releases/new/bridges/agy-bridge"),
        ("releases/new", "green/cwd"),
        ("green/release", "green/cwd"),
    ],
)
def test_allowed_working_dir_is_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], release: str, working_dir: str
) -> None:
    item = _generation("hub-green", tmp_path / release, tmp_path / working_dir)

    rollout_checks.check_working_dir_parity(item, item)

    assert capsys.readouterr().err == ""


def _stop_after_parity(*_args: object, **_kwargs: object) -> NoReturn:
    raise _ReachedAfterParityError


def _run_preflight(blue: Generation, green: Generation, candidate: Generation | None) -> None:
    profile = cast("Any", SimpleNamespace(strict=True, name="agy"))
    runner = cast("Any", object())
    rollout_checks.preflight(profile, blue, green, runner, 5.0, 0.0, candidate=candidate)


@pytest.fixture
def isolated_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отрезать preflight от памяти хоста и launchctl сразу после проверки паритета."""

    def _not_managed(*_args: object, **_kwargs: object) -> bool:
        return False

    monkeypatch.setattr(rollout_checks, "_is_managed", _not_managed)
    monkeypatch.setattr(rollout_checks, "required_memory_mb", _stop_after_parity)


@pytest.mark.usefixtures("isolated_preflight")
def test_preflight_warns_for_drifted_active(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    drifted_green = _drifted(tmp_path)
    aligned_blue = _aligned(tmp_path)

    with pytest.raises(_ReachedAfterParityError):
        _run_preflight(drifted_green, aligned_blue, aligned_blue)

    assert "WARNING: active hub-green WorkingDirectory" in capsys.readouterr().err


@pytest.mark.usefixtures("isolated_preflight")
def test_preflight_blocks_drifted_candidate(tmp_path: Path) -> None:
    drifted_green = _drifted(tmp_path)

    with pytest.raises(rollout_checks.RolloutError, match="candidate hub-green WorkingDirectory"):
        _run_preflight(_aligned(tmp_path), drifted_green, drifted_green)


@pytest.mark.usefixtures("isolated_preflight")
def test_preflight_without_candidate_only_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(_ReachedAfterParityError):
        _run_preflight(_drifted(tmp_path), _aligned(tmp_path), None)

    assert "WARNING: active hub-green WorkingDirectory" in capsys.readouterr().err


def _load_fleet_check(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Выполнить fleet_check заново под временным именем, не трогая уже импортированный модуль."""
    name = "_fleet_check_policy_probe"
    spec = importlib.util.spec_from_file_location(name, _FLEET_CHECK)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("override", [None, "", "   "])
def test_default_policy_without_override(monkeypatch: pytest.MonkeyPatch, override: str | None) -> None:
    if override is None:
        monkeypatch.delenv("BRIDGE_MODELS_POLICY_PATH", raising=False)
    else:
        monkeypatch.setenv("BRIDGE_MODELS_POLICY_PATH", override)

    module = _load_fleet_check(monkeypatch)

    home = cast("Path", module.HOME)
    assert cast("Path", module.DEFAULT_POLICY) == home / "work/ai_harness/agent-canon/models.md"


def test_default_policy_expands_user_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_MODELS_POLICY_PATH", "~/custom/models.md")

    module = _load_fleet_check(monkeypatch)

    assert cast("Path", module.DEFAULT_POLICY) == Path("~/custom/models.md").expanduser()
