"""Adversarial-проверки инвариантов single-bridge реформы."""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from types import ModuleType
from typing import Any

import pytest


def _mod(name: str) -> ModuleType:
    """Импортировать модуль по полному имени."""
    return importlib.import_module(name)


def _stage_index(steps: Sequence[Any], marker: str) -> int:
    """Найти индекс стадии, имя которой содержит заданный маркер."""
    for index, step in enumerate(steps):
        if marker in str(step.stage).upper():
            return index
    raise AssertionError(f"Стадия с маркером {marker!r} не найдена")


def test_auth_flag_fail_closed() -> None:
    """Мусорные значения флага не должны включать мультиключевой режим."""
    auth = _mod("core.hub_auth_keys")

    for raw in ("", "0", "false", "no", "off", "FALSE"):
        env = {auth.MULTI_KEY_FLAG: raw}
        assert auth.is_multi_key_auth_enabled(env) is False

    assert auth.is_multi_key_auth_enabled({}) is False

    disabled_env = {
        auth.MULTI_KEY_FLAG: "0",
        auth.EXTRA_KEYS_ENV: "AGY_BRIDGE_KEY,OTHER_KEY",
    }
    assert auth.auth_key_names(disabled_env) == auth.BASE_KEY_NAMES

    enabled_env = {
        auth.MULTI_KEY_FLAG: "1",
        auth.EXTRA_KEYS_ENV: (
            "agy_bridge_key, AGY_BRIDGE_KEY, agy_bridge_key"
        ),
    }
    expected = (*auth.BASE_KEY_NAMES, "AGY_BRIDGE_KEY")
    assert auth.auth_key_names(enabled_env) == expected

    assert auth.secure_key_matches("a", "b") is False
    assert auth.secure_key_matches("", "") is False


def test_parity_gate_unknown_and_missing_fail_closed() -> None:
    """Неполное и мусорное покрытие должно блокировать parity gate."""
    gate = _mod("core.agy_parity_gate")
    features = gate.PROTOCOL_FEATURES
    reference_keys = ("reference_alpha",)
    coverage: dict[str, str] = {"reference_alpha": "covered"}
    coverage.update(dict.fromkeys(features, "covered"))
    coverage[features[0]] = "missing"
    coverage[features[1]] = "garbage"
    coverage.pop(features[2])

    report = gate.evaluate_parity(reference_keys, coverage)

    assert report.missing == (features[0],)
    assert report.unknown == (features[1], features[2])
    assert report.gate_pass is False
    statuses = {item.id: item.hub_status for item in report.items}
    assert statuses[features[1]] == "unknown"


def test_parity_gate_empty_reference_keys() -> None:
    """Пустой эталон всё равно требует покрытия всех функций протокола."""
    gate = _mod("core.agy_parity_gate")
    features = gate.PROTOCOL_FEATURES

    items = gate.build_parity_items([])
    assert len(items) == 8
    assert tuple(item.id for item in items) == features

    report = gate.evaluate_parity([], {})
    assert report.missing == ()
    assert report.unknown == features
    assert report.gate_pass is False


def test_sanitize_cli_flags_adversarial() -> None:
    """Санитизация должна удалять только точное вхождение запрещённого флага."""
    parity = _mod("core.agy_protocol_parity")
    flags = ("-p", "--prompt-file", "-pp", "--effort", "-p")

    assert parity.sanitize_cli_flags(flags) == (
        "--prompt-file",
        "-pp",
        "--effort",
    )
    assert parity.sanitize_cli_flags([]) == ()


def test_require_effort_rejects_blank() -> None:
    """Отсутствующий или пустой effort должен отклоняться fail-closed."""
    parity = _mod("core.agy_protocol_parity")

    for invalid in (None, "", "   "):
        with pytest.raises(ValueError, match="effort_level_required"):
            parity.require_effort_level(invalid)

    assert parity.require_effort_level("high") == "high"


def test_cutover_plan_duplicates_and_reorder_rejected() -> None:
    """Дубликат стадии и перестановка SWITCH/RETIRE обязаны отклоняться."""
    cutover = _mod("core.agy_cutover_state")
    plan = tuple(cutover.build_cutover_plan())
    switch_index = _stage_index(plan, "SWITCH")
    retire_index = _stage_index(plan, "RETIRE")

    duplicated = (*plan, plan[0])
    ok, errors = cutover.plan_valid(duplicated)
    assert ok is False
    assert errors

    reordered = list(plan)
    reordered[switch_index], reordered[retire_index] = (
        reordered[retire_index],
        reordered[switch_index],
    )
    ok, errors = cutover.plan_valid(tuple(reordered))
    assert ok is False
    assert errors

def test_cutover_step_tampering_rejected() -> None:
    """Подмена обязательных условий шага (parity gate, drained) обязана отклоняться."""
    cutover = _mod("core.agy_cutover_state")
    plan = tuple(cutover.build_cutover_plan())
    switch_index = _stage_index(plan, "SWITCH")
    retire_index = _stage_index(plan, "RETIRE")

    switch = plan[switch_index]
    disabled_gate = cutover.CutoverStep(
        switch.stage,
        switch.preconditions,
        False,
    )
    tampered_switch = list(plan)
    tampered_switch[switch_index] = disabled_gate
    ok, errors = cutover.plan_valid(tuple(tampered_switch))
    assert ok is False
    assert errors

    retire = plan[retire_index]
    assert "external_drained" in retire.preconditions
    reduced_preconditions = tuple(
        condition
        for condition in retire.preconditions
        if condition != "external_drained"
    )
    drained_retire = cutover.CutoverStep(
        retire.stage,
        reduced_preconditions,
        retire.requires_parity_gate,
    )
    tampered_retire = list(plan)
    tampered_retire[retire_index] = drained_retire
    ok, errors = cutover.plan_valid(tuple(tampered_retire))
    assert ok is False
    assert errors


def test_budgets_env_reach_pool_config() -> None:
    """Env-бюджеты AGY-resident применяются реальным путём через resolve_pool_and_driver."""
    from adapters.stdio_drivers import resolve_pool_and_driver

    pool_config, _ = resolve_pool_and_driver(
        "agy-stream-json",
        environ={
            "AGY_RESIDENT_MAX_SLOTS": "3",
            "AGY_RESIDENT_MAX_RSS_MB": "256",
        },
    )
    assert pool_config.max_slots == 3
    assert pool_config.max_rss_bytes == 256 * 1024 * 1024


def test_budgets_rss_clamped_by_canary() -> None:
    """RSS-потолок канарейки клампит env-значение на реальном пути пула."""
    from adapters.stdio_drivers import resolve_pool_and_driver

    pool_config, _ = resolve_pool_and_driver(
        "agy-stream-json",
        environ={"AGY_RESIDENT_MAX_RSS_MB": "768"},
    )
    assert pool_config.max_rss_bytes == 300 * 1024 * 1024


def test_budgets_defaults_use_real_config_path() -> None:
    """Дефолты без env идут через AgyResidentConfig с канареечным клампом RSS."""
    from adapters.stdio_drivers import resolve_pool_and_driver

    pool_config, _ = resolve_pool_and_driver("agy-stream-json", environ={})
    assert pool_config.max_slots == 8
    assert pool_config.max_rss_bytes == 300 * 1024 * 1024


def test_verify_single_bridge_parity_and_guard() -> None:
    """Fail-closed паритет-гейт: неподтверждённые ключи и фичи не проходят; guard неизменен."""
    rollout = _mod("deploy.rollout_driver")
    fake_keys = ("key_a", "key_b", "key_c", "key_d", "key_e")

    gate_pass, failures = rollout.verify_single_bridge_parity(fake_keys)
    assert gate_pass is False
    assert set(fake_keys) <= set(failures)
    assert (
        "unknown_unimplemented_key"
        in rollout.verify_single_bridge_parity(("unknown_unimplemented_key",))[1]
    )
    assert rollout.verify_single_bridge_parity(()) == (False, ("reference_keys_required",))
    assert rollout.SINGLE_BRIDGE_RETIRE_GUARD == "parity_gate_pass"


def test_hub_allowlist_has_agy_budgets() -> None:
    """Allowlist hub должен пропускать оба AGY resident budget-ключа."""
    schema = _mod("core.bridge_env_schema")

    assert schema.HUB_ALLOWED_COMMON_KEYS >= {
        "AGY_RESIDENT_MAX_SLOTS",
        "AGY_RESIDENT_MAX_RSS_MB",
    }
