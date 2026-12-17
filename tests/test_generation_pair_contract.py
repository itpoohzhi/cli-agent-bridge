"""Контракт пары blue/green поколений и межпрофильной изоляции ledger (CLM-04, CLM-06, CLM-07, OPEN-07, OPEN-08).

Все негативные классы инвариантов проверяются для обоих профилей (`hub` и `agy`):
каждое нарушение обязано давать `PairInvariantError` (STOP-сигнал домена) с точным `.code`,
а валидная управляемая пара — проходить без ошибок.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Final

import pytest

from core.bridge_config_domain import EffectiveBridgeConfig, merge_bridge_env
from core.bridge_env_schema import BridgeEnvError, BridgeProfileName, ParsedCommonEnv
from core.bridge_layout import ProfileLayout, default_profile_layout
from deploy.generation_invariants import (
    GenerationPairSide,
    PairInvariantError,
    validate_cross_profile_ledgers,
    validate_generation_pair,
)

PROFILES: Final[tuple[BridgeProfileName, ...]] = ("hub", "agy")
ROOT: Final[Path] = Path("/srv/bridge")  # чистая доменная проверка: ФС не трогаем
SHA_A: Final[str] = "a" * 64
SHA_B: Final[str] = "b" * 64


def _layout(profile: BridgeProfileName) -> ProfileLayout:
    """Детерминированная раскладка профиля (shared вне поколенческих каталогов)."""
    return default_profile_layout(
        profile,
        shared_root=str(ROOT / "_shared"),
        blue_root=str(ROOT / f"{profile}-blue"),
        green_root=str(ROOT / f"{profile}-green"),
    )


def _managed(
    profile: BridgeProfileName,
    *,
    env_path: str,
    ledger: str,
    durable: str = "false",
    sha: str = SHA_A,
) -> EffectiveBridgeConfig:
    """Managed-сторона: `BRIDGE_COMMON_ENV_FILE` активен, ledger-ключи заданы только в общем файле."""
    common = ParsedCommonEnv(
        entries=(
            ("BRIDGE_DURABLE_RETRY_LEDGER", durable),
            ("BRIDGE_OPERATION_LEDGER_PATH", ledger),
        ),
        sha256=sha,
    )
    return merge_bridge_env(
        profile=profile,
        generation_env={"BRIDGE_COMMON_ENV_FILE": env_path},
        common_env=common,
        common_env_path=env_path,
    )


def _legacy(profile: BridgeProfileName, *, ledger: str) -> EffectiveBridgeConfig:
    """Unmanaged-сторона (legacy): общего env-файла нет, `managed=False`."""
    return merge_bridge_env(
        profile=profile,
        generation_env={
            "BRIDGE_OPERATION_LEDGER_PATH": ledger,
            "BRIDGE_DURABLE_RETRY_LEDGER": "false",
        },
        common_env=None,
        common_env_path=None,
    )


def _side(profile: BridgeProfileName, layout: ProfileLayout, color: str, effective: EffectiveBridgeConfig) -> GenerationPairSide:
    """Собрать сторону пары: пути поколения + его `writes` (state/workspace/work/clean_home/dynamic)."""
    workspace = layout.blue_workspace if color == "blue" else layout.green_workspace
    state_dir = layout.blue_state_dir if color == "blue" else layout.green_state_dir
    base = str(Path(workspace).parent)
    working_dir = f"{base}/work"
    writes = (state_dir, workspace, working_dir, f"{base}/clean_home", f"{base}/dynamic/bridge_dynamic.json")
    return GenerationPairSide(
        label=f"{profile}-{color}",
        profile=profile,
        release=f"{base}/release",
        working_dir=working_dir,
        workspace=workspace,
        state_dir=state_dir,
        writes=writes,
        effective=effective,
    )


def _pair(profile: BridgeProfileName) -> tuple[GenerationPairSide, GenerationPairSide]:
    """Валидная управляемая пара поколений профиля."""
    layout = _layout(profile)
    effective = _managed(profile, env_path=layout.common_env_path, ledger=layout.operation_ledger_path)
    return _side(profile, layout, "blue", effective), _side(profile, layout, "green", effective)


def _expect_stop(blue: GenerationPairSide, green: GenerationPairSide, code: str) -> PairInvariantError:
    """Пара обязана быть отвергнута (STOP) с машинным кодом `code`."""
    with pytest.raises(PairInvariantError) as excinfo:
        validate_generation_pair(blue, green)
    assert excinfo.value.code == code
    assert str(excinfo.value).startswith(f"{code}: ")
    return excinfo.value


def _expect_cross_stop(hub_ledger: str, agy_ledger: str, code: str) -> None:
    """Межпрофильная проверка ledger обязана поднять STOP с кодом `code`."""
    with pytest.raises(PairInvariantError) as excinfo:
        validate_cross_profile_ledgers(hub_ledger, agy_ledger)
    assert excinfo.value.code == code


@pytest.mark.parametrize("profile", PROFILES)
def test_valid_managed_pair_passes_and_layout_is_isolated(profile: BridgeProfileName) -> None:
    layout = _layout(profile)
    blue, green = _pair(profile)
    assert validate_generation_pair(blue, green) is None
    assert blue.effective.managed and green.effective.managed
    assert blue.effective.operation_ledger_path == layout.operation_ledger_path
    assert blue.release != green.release
    assert blue.workspace != green.workspace and blue.state_dir != green.state_dir
    assert not Path(layout.operation_ledger_path).is_relative_to(layout.blue_workspace)


@pytest.mark.parametrize("profile", PROFILES)
def test_shared_release_directory_is_stop(profile: BridgeProfileName) -> None:
    blue, green = _pair(profile)
    _expect_stop(blue, replace(green, release=blue.release), "SHARED_RELEASE")
    _expect_stop(blue, replace(green, release=f"{blue.release}/./"), "SHARED_RELEASE")


@pytest.mark.parametrize("profile", PROFILES)
def test_overlapping_workspace_is_stop(profile: BridgeProfileName) -> None:
    blue, green = _pair(profile)
    _expect_stop(blue, replace(green, workspace=blue.workspace), "WORKSPACE_COLLISION")
    _expect_stop(blue, replace(green, workspace=f"{blue.workspace}/nested"), "WORKSPACE_COLLISION")


@pytest.mark.parametrize("profile", PROFILES)
def test_overlapping_state_dir_working_dir_and_writes_are_stop(profile: BridgeProfileName) -> None:
    blue, green = _pair(profile)
    _expect_stop(blue, replace(green, state_dir=blue.state_dir), "STATE_DIR_COLLISION")
    _expect_stop(blue, replace(green, working_dir=blue.working_dir), "WORKING_DIR_COLLISION")
    for suffix in ("clean_home", "dynamic/bridge_dynamic.json"):
        shared = str(Path(blue.workspace).parent / suffix)
        _expect_stop(blue, replace(green, writes=(*green.writes, shared)), "WRITE_SET_COLLISION")


@pytest.mark.parametrize("profile", PROFILES)
def test_managed_vs_unmanaged_mismatch_is_stop(profile: BridgeProfileName) -> None:
    layout = _layout(profile)
    blue, _green = _pair(profile)
    legacy = _legacy(profile, ledger=layout.operation_ledger_path)
    green = _side(profile, layout, "green", legacy)
    _expect_stop(blue, green, "MANAGED_MODE_MISMATCH")
    _expect_stop(green, blue, "MANAGED_MODE_MISMATCH")


@pytest.mark.parametrize("profile", PROFILES)
def test_different_common_env_path_or_sha_is_stop(profile: BridgeProfileName) -> None:
    layout = _layout(profile)
    blue, green = _pair(profile)
    other_path = _side(
        profile,
        layout,
        "green",
        _managed(profile, env_path=f"{layout.common_env_path}.other", ledger=layout.operation_ledger_path),
    )
    _expect_stop(blue, other_path, "COMMON_ENV_PATH_MISMATCH")
    other_sha = _side(
        profile,
        layout,
        "green",
        _managed(profile, env_path=layout.common_env_path, ledger=layout.operation_ledger_path, sha=SHA_B),
    )
    _expect_stop(blue, other_sha, "COMMON_ENV_SHA_MISMATCH")
    _ = green


@pytest.mark.parametrize("profile", PROFILES)
def test_different_ledger_path_or_durable_policy_is_stop(profile: BridgeProfileName) -> None:
    layout = _layout(profile)
    blue, _green = _pair(profile)
    other_ledger = _side(
        profile,
        layout,
        "green",
        _managed(profile, env_path=layout.common_env_path, ledger=f"{layout.operation_ledger_path}.other"),
    )
    _expect_stop(blue, other_ledger, "LEDGER_PATH_MISMATCH")
    durable_on = (
        replace(blue.effective, durable_retry_ledger=True)
        if profile == "agy"
        else _managed(profile, env_path=layout.common_env_path, ledger=layout.operation_ledger_path, durable="true")
    )
    _expect_stop(blue, _side(profile, layout, "green", durable_on), "DURABLE_POLICY_MISMATCH")


@pytest.mark.parametrize("profile", PROFILES)
def test_ledger_inside_generation_workspace_or_state_dir_is_stop(profile: BridgeProfileName) -> None:
    layout = _layout(profile)
    generation_dirs = (
        layout.blue_workspace,
        layout.green_workspace,
        layout.blue_state_dir,
        layout.green_state_dir,
    )
    for generation_dir in generation_dirs:
        inside = f"{generation_dir}/operation_ledger.sqlite3"
        effective = _managed(profile, env_path=layout.common_env_path, ledger=inside)
        blue = _side(profile, layout, "blue", effective)
        green = _side(profile, layout, "green", effective)
        _expect_stop(blue, green, "LEDGER_INSIDE_GENERATION_DIR")


def test_agy_durable_retry_ledger_is_unsupported_in_phase1() -> None:
    layout = _layout("agy")
    with pytest.raises(BridgeEnvError) as domain_error:
        _managed("agy", env_path=layout.common_env_path, ledger=layout.operation_ledger_path, durable="true")
    assert domain_error.value.code == "AGY_DURABLE_LEDGER_UNSUPPORTED_PHASE1"

    effective = replace(
        _managed("agy", env_path=layout.common_env_path, ledger=layout.operation_ledger_path),
        durable_retry_ledger=True,
    )
    blue = _side("agy", layout, "blue", effective)
    green = _side("agy", layout, "green", effective)
    error = _expect_stop(blue, green, "AGY_DURABLE_LEDGER_UNSUPPORTED_PHASE1")
    assert "Phase 1" in error.message


def test_cross_profile_ledgers_reject_shared_or_overlapping_paths() -> None:
    hub, agy = _layout("hub"), _layout("agy")
    _expect_cross_stop(hub.operation_ledger_path, hub.operation_ledger_path, "CROSS_PROFILE_LEDGER_COLLISION")
    _expect_cross_stop(hub.operation_ledger_path, f"{hub.operation_ledger_path}/nested", "CROSS_PROFILE_LEDGER_COLLISION")
    _expect_cross_stop(agy.operation_ledger_path, f"{agy.operation_ledger_path}/nested", "CROSS_PROFILE_LEDGER_COLLISION")
    _expect_cross_stop("", agy.operation_ledger_path, "LEDGER_PATH_MISSING")
    assert validate_cross_profile_ledgers(hub.operation_ledger_path, agy.operation_ledger_path) is None
