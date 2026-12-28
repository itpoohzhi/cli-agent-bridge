"""Контракт чистой политики файлового хранения токенов agy."""

from __future__ import annotations

# pyright: strict

from types import MappingProxyType
from typing import Final

import pytest

from core.agy_storage_policy import (
    AGY_FORCE_FILE_STORAGE_ENV,
    AGY_FORCE_FILE_STORAGE_VALUE,
    apply_agy_storage_policy,
    check_launchd_plist_agy_storage,
    validate_agy_child_env,
)

_KEY: Final[str] = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
_SECRET: Final[str] = "sentinel-secret-never-include-in-errors-8f419"
_INPUTS: Final[tuple[str | None, ...]] = (None, "", "0", "1", "false")


def _environment(initial: str | None) -> dict[str, str]:
    env = {"HOME": "/isolated/home", "TOKEN": _SECRET}
    if initial is not None:
        env[_KEY] = initial
    return env


def test_storage_contract_constants() -> None:
    assert AGY_FORCE_FILE_STORAGE_ENV == _KEY
    assert AGY_FORCE_FILE_STORAGE_VALUE == "1"


@pytest.mark.parametrize("initial", _INPUTS)
def test_policy_forces_storage_without_mutating_input(initial: str | None) -> None:
    source = _environment(initial)
    original = source.copy()
    child = apply_agy_storage_policy(source)
    assert child is not source
    assert source == original
    assert child == {**original, _KEY: "1"}
    assert validate_agy_child_env(child) == []
    assert check_launchd_plist_agy_storage(child) == []
    child["HOME"] = "/changed"
    assert source == original


@pytest.mark.parametrize("initial", _INPUTS)
def test_validators_accept_only_exact_string_one(initial: str | None) -> None:
    env = _environment(initial)
    original = env.copy()
    errors = validate_agy_child_env(env)
    assert check_launchd_plist_agy_storage(env) == errors
    assert env == original
    if initial == "1":
        assert errors == []
    else:
        assert len(errors) == 1
        assert _KEY in errors[0]
        assert _SECRET not in errors[0]


def test_validators_never_disclose_invalid_storage_value() -> None:
    env = {_KEY: _SECRET, "TOKEN": _SECRET}
    expected = validate_agy_child_env({})
    assert expected
    for validator in (validate_agy_child_env, check_launchd_plist_agy_storage):
        errors = validator(env)
        assert errors == expected
        assert all(_SECRET not in message for message in errors)


def test_policy_accepts_read_only_mapping_and_is_idempotent() -> None:
    source = MappingProxyType(_environment("0"))
    first = apply_agy_storage_policy(source)
    second = apply_agy_storage_policy(first)
    assert first == second
    assert first is not second
    assert first[_KEY] == "1"
    assert source[_KEY] == "0"


def test_validation_results_are_independent() -> None:
    errors = validate_agy_child_env({})
    errors.clear()
    assert validate_agy_child_env({})
    assert check_launchd_plist_agy_storage({})
