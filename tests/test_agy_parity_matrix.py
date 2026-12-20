"""Красные контрактные тесты матрицы паритета AGY (W0-1, AD-001, OPEN-06)."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
from types import ModuleType

import pytest

PARITY_MODULE = "core.agy_parity_gate"

EXPECTED_PROTOCOL_FEATURES: tuple[str, ...] = (
    "ban_dash_p",
    "effort_required",
    "sqlite_reasoning",
    "tool_emulation",
    "zero_canon",
    "lossless_delivery",
    "session_continuity",
    "tool_call_cap",
)

REFERENCE_KEYS: tuple[str, ...] = (
    "SQLITE_REASONING_ENABLED",
    "AGY_ZERO_CANON_ENABLED",
    "BRIDGE_AGY_STANDBY_ENABLED",
    "lossless_delivery_enabled",
    "session_continuity_enabled",
    "AGY_MAX_TOOL_CALLS",
    "lifecycle_max_turns",
    "lifecycle_idle_ttl_s",
    "tool_trace_channel",
    "input_guard_mode",
)


def _require_module(name: str) -> ModuleType:
    """Импортировать целевой модуль или зафиксировать красный контрактный провал."""
    try:
        return importlib.import_module(name)
    except ImportError:
        pytest.fail(f"parity gate not implemented yet: {name}")


@pytest.fixture
def reference_keys() -> tuple[str, ...]:
    """Вернуть репрезентативный набор из 10 эталонных ключей dynamic_config."""
    return REFERENCE_KEYS


def test_protocol_features_constant() -> None:
    """Проверить точный состав и порядок константы PROTOCOL_FEATURES."""
    mod = _require_module(PARITY_MODULE)

    assert isinstance(mod.PROTOCOL_FEATURES, tuple)
    assert mod.PROTOCOL_FEATURES == EXPECTED_PROTOCOL_FEATURES


def test_build_parity_items_reference_keys(
    reference_keys: tuple[str, ...],
) -> None:
    """Проверить построение элементов матрицы по reference-ключам и фичам."""
    mod = _require_module(PARITY_MODULE)

    items = mod.build_parity_items(reference_keys)
    expected_ids = set(reference_keys) | set(mod.PROTOCOL_FEATURES)

    assert isinstance(items, list)
    assert len(items) == len(reference_keys) + len(mod.PROTOCOL_FEATURES)
    assert all(isinstance(item, mod.ParityItem) for item in items)
    assert all(item.hub_status == "unknown" for item in items)
    assert all(isinstance(item.hub_ref, str) for item in items)
    assert {item.id for item in items} == expected_ids


def test_evaluate_parity_full_coverage(
    reference_keys: tuple[str, ...],
) -> None:
    """Проверить успешное прохождение gate при полном покрытии всех id."""
    mod = _require_module(PARITY_MODULE)

    all_ids = (*reference_keys, *mod.PROTOCOL_FEATURES)
    hub_coverage = {item_id: "covered" for item_id in all_ids}
    report = mod.evaluate_parity(reference_keys, hub_coverage)

    assert isinstance(report, mod.ParityReport)
    assert isinstance(report.items, tuple)
    assert report.gate_pass is True
    assert report.missing == ()
    assert report.unknown == ()
    assert len(report.items) == len(all_ids)
    assert all(item.hub_status == "covered" for item in report.items)


def test_evaluate_parity_fail_closed(
    reference_keys: tuple[str, ...],
) -> None:
    """Проверить fail-closed поведение при unknown или missing элементах."""
    mod = _require_module(PARITY_MODULE)

    all_ids = (*reference_keys, *mod.PROTOCOL_FEATURES)
    omitted_key = reference_keys[0]
    partial_coverage = {
        item_id: "covered" for item_id in all_ids if item_id != omitted_key
    }
    report_unknown = mod.evaluate_parity(reference_keys, partial_coverage)

    assert report_unknown.gate_pass is False
    assert omitted_key in report_unknown.unknown
    assert report_unknown.missing == ()

    missing_key = reference_keys[1]
    missing_coverage = {item_id: "covered" for item_id in all_ids}
    missing_coverage[missing_key] = "missing"
    report_missing = mod.evaluate_parity(reference_keys, missing_coverage)

    assert report_missing.gate_pass is False
    assert missing_key in report_missing.missing
    assert report_missing.unknown == ()


def test_reference_keys_from_env_path(
    reference_keys: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверить загрузку reference-ключей из JSON по AGY_PARITY_REFERENCE_CONFIG."""
    mod = _require_module(PARITY_MODULE)

    ref_file = tmp_path / "agy_reference_keys.json"
    ref_file.write_text(json.dumps(list(reference_keys)), encoding="utf-8")
    monkeypatch.setenv("AGY_PARITY_REFERENCE_CONFIG", str(ref_file))

    loaded_keys = mod.load_reference_keys(os.environ["AGY_PARITY_REFERENCE_CONFIG"])
    assert isinstance(loaded_keys, tuple)
    assert loaded_keys == reference_keys

    all_ids = (*loaded_keys, *mod.PROTOCOL_FEATURES)
    coverage = {item_id: "covered" for item_id in all_ids}
    report = mod.evaluate_parity(loaded_keys, coverage)

    assert {item.id for item in report.items} == set(all_ids)
    assert report.gate_pass is True


def test_hub_protocol_registry() -> None:
    """Проверить полный реестр hub-ссылок для протокольных фич."""
    mod = _require_module("core.agy_protocol_parity")
    gate = _require_module(PARITY_MODULE)

    feature_refs = mod.PROTOCOL_FEATURE_REFS

    assert set(feature_refs) == set(gate.PROTOCOL_FEATURES)
    assert all(isinstance(ref, str) and ref for ref in feature_refs.values())


def test_hub_protocol_parity_report() -> None:
    """Проверить успешный parity-отчёт hub-протокола для эталонных ключей."""
    mod = _require_module("core.agy_protocol_parity")
    gate = _require_module(PARITY_MODULE)
    reference_keys = REFERENCE_KEYS

    report = mod.evaluate_hub_protocol_parity(reference_keys)
    protocol_feature_ids = set(gate.PROTOCOL_FEATURES)

    assert report.gate_pass is True
    assert report.missing == ()
    assert report.unknown == ()
    assert all(
        item.hub_status == "covered"
        for item in report.items
        if item.id in protocol_feature_ids
    )


def test_protocol_policies() -> None:
    """Проверить санитизацию CLI-флагов и обязательность уровня effort."""
    mod = _require_module("core.agy_protocol_parity")

    assert mod.sanitize_cli_flags(["chat", "-p", "--effort", "high"]) == (
        "chat",
        "--effort",
        "high",
    )
    assert mod.sanitize_cli_flags(["chat", "--prompt-file"]) == (
        "chat",
        "--prompt-file",
    )
    assert mod.require_effort_level("high") == "high"

    with pytest.raises(ValueError):
        mod.require_effort_level(None)

    with pytest.raises(ValueError):
        mod.require_effort_level("")


def test_agy_resident_budgets_defaults() -> None:
    """Канареечные дефолты бюджетов AGY-resident: 2 слота, 512 МБ/слот."""
    mod = importlib.import_module("adapters.stdio_resident_adapter")

    assert mod.agy_resident_budgets({}) == (2, 512)
    assert mod.agy_resident_budgets(
        {"AGY_RESIDENT_MAX_SLOTS": "abc", "AGY_RESIDENT_MAX_RSS_MB": "-1"}
    ) == (2, 512)


def test_agy_resident_budgets_env_override() -> None:
    """Целевые значения задаёт env (ступень канарейки 2->20, RSS-потолок)."""
    mod = importlib.import_module("adapters.stdio_resident_adapter")

    env = {"AGY_RESIDENT_MAX_SLOTS": "20", "AGY_RESIDENT_MAX_RSS_MB": "1024"}
    assert mod.agy_resident_budgets(env) == (20, 1024)


def test_load_reference_keys_rejects_non_list_json(tmp_path: Path) -> None:
    """Malformed reference-config (не массив) — fail-closed ValueError."""
    import pytest

    mod = _require_module(PARITY_MODULE)
    bad = tmp_path / "bad_reference.json"
    bad.write_text(json.dumps({"keys": list(mod.PROTOCOL_FEATURES)}), encoding="utf-8")
    with pytest.raises(ValueError):
        mod.load_reference_keys(str(bad))
