"""Единая политика файлового хранения токенов для управляемых запусков agy."""

from __future__ import annotations

# pyright: strict

from collections.abc import Mapping
from typing import Final

AGY_FORCE_FILE_STORAGE_ENV: Final[str] = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
AGY_FORCE_FILE_STORAGE_VALUE: Final[str] = "1"


def apply_agy_storage_policy(env: Mapping[str, str]) -> dict[str, str]:
    """Вернуть поверхностную копию окружения с принудительным файловым хранением."""
    child = dict(env)
    child[AGY_FORCE_FILE_STORAGE_ENV] = AGY_FORCE_FILE_STORAGE_VALUE
    return child


def validate_agy_child_env(env: Mapping[str, str]) -> list[str]:
    """Проверить инвариант, не раскрывая полученные значения окружения."""
    if env.get(AGY_FORCE_FILE_STORAGE_ENV) == AGY_FORCE_FILE_STORAGE_VALUE:
        return []
    return [f"{AGY_FORCE_FILE_STORAGE_ENV} must be set to 1"]


def check_launchd_plist_agy_storage(env_vars: Mapping[str, str]) -> list[str]:
    """Проверить EnvironmentVariables шаблона launchd по общей политике."""
    return validate_agy_child_env(env_vars)
