# pyright: strict
"""Строгие инварианты пары blue/green поколений и межпрофильной изоляции ledger."""

from __future__ import annotations

from dataclasses import dataclass

from core.bridge_config_domain import EffectiveBridgeConfig
from core.bridge_env_schema import BridgeProfileName
from core.bridge_layout import normalize_posix_path, paths_overlap


class PairInvariantError(ValueError):
    """Нарушение инварианта пары поколений: машинный `.code` и описание `.message`."""

    code: str
    message: str

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class GenerationPairSide:
    """Описание одной стороны (blue или green) для проверки инвариантов пары."""

    label: str
    profile: BridgeProfileName
    release: str
    working_dir: str
    workspace: str
    state_dir: str
    writes: tuple[str, ...]
    effective: EffectiveBridgeConfig


def _normalize_optional_path(raw: str | None) -> str | None:
    """Нормализовать необязательный POSIX-путь; пустая строка трактуется как `None`."""
    if raw is None or not raw.strip():
        return None
    return normalize_posix_path(raw)


def _normalize_release(raw: str) -> str:
    """Нормализовать идентификатор или путь релиза для сравнения на равенство."""
    stripped = raw.strip()
    if not stripped:
        return ""
    return normalize_posix_path(stripped)


def _validate_managed_contract(
    blue: GenerationPairSide,
    green: GenerationPairSide,
) -> None:
    """Проверить инварианты управляемого (thin blue/green) режима пары."""
    if blue.effective.managed != green.effective.managed:
        raise PairInvariantError(
            "MANAGED_MODE_MISMATCH",
            (
                f"managed mode mismatch: {blue.label} managed={blue.effective.managed} "
                f"vs {green.label} managed={green.effective.managed}"
            ),
        )

    blue_env_path = _normalize_optional_path(blue.effective.common_env_path)
    green_env_path = _normalize_optional_path(green.effective.common_env_path)
    if not blue_env_path or not green_env_path or blue_env_path != green_env_path:
        raise PairInvariantError(
            "COMMON_ENV_PATH_MISMATCH",
            (
                f"common_env_path mismatch: {blue.effective.common_env_path!r} "
                f"vs {green.effective.common_env_path!r}"
            ),
        )

    blue_sha = blue.effective.common_env_sha256
    green_sha = green.effective.common_env_sha256
    if not blue_sha or not green_sha or blue_sha != green_sha:
        raise PairInvariantError(
            "COMMON_ENV_SHA_MISMATCH",
            f"common_env_sha256 mismatch: {blue_sha!r} vs {green_sha!r}",
        )

    if blue.effective.durable_retry_ledger != green.effective.durable_retry_ledger:
        raise PairInvariantError(
            "DURABLE_POLICY_MISMATCH",
            (
                f"durable_retry_ledger mismatch: {blue.effective.durable_retry_ledger} "
                f"vs {green.effective.durable_retry_ledger}"
            ),
        )

    if blue.profile == "agy" and blue.effective.durable_retry_ledger:
        raise PairInvariantError(
            "AGY_DURABLE_LEDGER_UNSUPPORTED_PHASE1",
            "agy durable_retry_ledger=True is not supported in Phase 1",
        )

    blue_ledger = _normalize_optional_path(blue.effective.operation_ledger_path)
    green_ledger = _normalize_optional_path(green.effective.operation_ledger_path)
    if not blue_ledger or not green_ledger:
        raise PairInvariantError(
            "LEDGER_PATH_MISSING",
            "managed generation pair requires non-empty operation_ledger_path on both sides",
        )
    if blue_ledger != green_ledger:
        raise PairInvariantError(
            "LEDGER_PATH_MISMATCH",
            f"operation_ledger_path mismatch: {blue_ledger!r} vs {green_ledger!r}",
        )

    generation_dirs = (
        ("blue.workspace", blue.workspace),
        ("green.workspace", green.workspace),
        ("blue.state_dir", blue.state_dir),
        ("green.state_dir", green.state_dir),
    )
    for dir_name, gen_dir in generation_dirs:
        if paths_overlap(blue_ledger, gen_dir):
            raise PairInvariantError(
                "LEDGER_INSIDE_GENERATION_DIR",
                f"operation_ledger_path {blue_ledger!r} overlaps {dir_name} {gen_dir!r}",
            )


def validate_generation_pair(
    blue: GenerationPairSide,
    green: GenerationPairSide,
) -> None:
    """Проверить все инварианты изоляции и конфигурации пары blue/green."""
    if blue.profile != green.profile:
        raise PairInvariantError(
            "PROFILE_MISMATCH",
            f"blue profile {blue.profile!r} != green profile {green.profile!r}",
        )
    if blue.effective.profile != blue.profile or green.effective.profile != green.profile:
        raise PairInvariantError(
            "PROFILE_MISMATCH",
            "effective config profile does not match generation side profile",
        )

    if _normalize_release(blue.release) == _normalize_release(green.release):
        raise PairInvariantError(
            "SHARED_RELEASE",
            f"blue and green share release {blue.release!r}",
        )

    if paths_overlap(blue.workspace, green.workspace):
        raise PairInvariantError(
            "WORKSPACE_COLLISION",
            f"blue workspace {blue.workspace!r} overlaps green workspace {green.workspace!r}",
        )

    if paths_overlap(blue.state_dir, green.state_dir):
        raise PairInvariantError(
            "STATE_DIR_COLLISION",
            f"blue state_dir {blue.state_dir!r} overlaps green state_dir {green.state_dir!r}",
        )

    if paths_overlap(blue.working_dir, green.working_dir):
        raise PairInvariantError(
            "WORKING_DIR_COLLISION",
            f"blue working_dir {blue.working_dir!r} overlaps green working_dir {green.working_dir!r}",
        )

    for blue_write in blue.writes:
        for green_write in green.writes:
            if paths_overlap(blue_write, green_write):
                raise PairInvariantError(
                    "WRITE_SET_COLLISION",
                    f"blue write path {blue_write!r} overlaps green write path {green_write!r}",
                )

    if blue.effective.managed or green.effective.managed:
        _validate_managed_contract(blue, green)
    elif blue.profile == "agy" and (
        blue.effective.durable_retry_ledger or green.effective.durable_retry_ledger
    ):
        raise PairInvariantError(
            "AGY_DURABLE_LEDGER_UNSUPPORTED_PHASE1",
            "agy durable_retry_ledger=True is not supported in Phase 1",
        )


def validate_cross_profile_ledgers(hub_ledger: str, agy_ledger: str) -> None:
    """Проверить, что пути ledger профилей `hub` и `agy` не совпадают и не перекрываются."""
    norm_hub = _normalize_optional_path(hub_ledger)
    norm_agy = _normalize_optional_path(agy_ledger)
    if not norm_hub or not norm_agy:
        raise PairInvariantError(
            "LEDGER_PATH_MISSING",
            "both hub_ledger and agy_ledger must be non-empty",
        )
    if norm_hub == norm_agy or paths_overlap(norm_hub, norm_agy):
        raise PairInvariantError(
            "CROSS_PROFILE_LEDGER_COLLISION",
            f"hub ledger {norm_hub!r} collides with agy ledger {norm_agy!r}",
        )
