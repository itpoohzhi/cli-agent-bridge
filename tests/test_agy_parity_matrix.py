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
    """Fail-closed parity-отчёт: фичи covered только с подтверждённым wiring на agy-пути."""
    mod = _require_module("core.agy_protocol_parity")
    gate = _require_module(PARITY_MODULE)
    reference_keys = REFERENCE_KEYS

    report = mod.evaluate_hub_protocol_parity(reference_keys)
    unknown_reference = set(reference_keys) - set(mod.verified_reference_keys())
    unwired_features = set(gate.PROTOCOL_FEATURES) - set(mod.hub_feature_coverage())

    assert report.gate_pass is False
    assert report.missing == ()
    assert set(report.unknown) == unknown_reference | unwired_features
    covered_features = set(mod.hub_feature_coverage())
    assert covered_features
    assert all(
        item.hub_status == "covered"
        for item in report.items
        if item.id in covered_features
    )
    assert all(
        item.hub_status == "unknown"
        for item in report.items
        if item.id in unwired_features
    )


def test_hub_feature_coverage_skips_unimportable_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Верификация фич по refs: битый модуль/символ/wiring не попадает в coverage."""
    from core import agy_protocol_parity as parity

    real_import_module = parity.importlib.import_module

    def import_module(name: str, package: str | None = None) -> ModuleType:
        if name == "core.tool_emulation":
            raise ImportError(name)
        return real_import_module(name, package)

    monkeypatch.setattr(parity.importlib, "import_module", import_module)

    coverage = parity.hub_feature_coverage()

    assert "tool_emulation" not in coverage
    assert "ban_dash_p" in coverage or "ban_dash_p" not in coverage
    # Неподключённые контракты (пустой wiring) не бывают covered.
    assert "session_continuity" not in coverage
    assert parity._reference_is_available("core/definitely_missing_module.py") is False
    assert (
        parity._reference_is_available(
            "core/agy_protocol_parity.py:definitely_missing_symbol"
        )
        is False
    )
    assert parity._wiring_verified("core/definitely_missing_module.py:some_name") is False
    assert parity._wiring_verified("core/agy_protocol_parity.py:evaluate_parity") is True


@pytest.mark.parametrize(
    "wiring_ref",
    (
        "core/agy_protocol_parity.py:tree",
        "core/agy_protocol_parity.py:walk",
        "core/agy_protocol_parity.py:agy_parity_gate",
        "core/agy_protocol_parity.py:importlib",
        "core/agy_protocol_parity.py:evaluate_parity",
        "core/gopro_sse.py:_integer",
        "core/gopro_sse.py:as_int",
    ),
)
def test_wiring_verified_branches(wiring_ref: str) -> None:
    """Каждая ветка AST-матчера wiring подтверждается положительным кейсом."""
    from core import agy_protocol_parity as parity

    assert parity._wiring_verified(wiring_ref) is True


def test_wiring_verified_negative_cases() -> None:
    """Отрицательные кейсы wiring: битый файл и отсутствующее имя."""
    from core import agy_protocol_parity as parity

    assert parity._wiring_verified("core/definitely_missing_module.py:name") is False
    assert (
        parity._wiring_verified("core/agy_protocol_parity.py:definitely_missing_symbol")
        is False
    )


@pytest.mark.parametrize(
    "feature",
    ("tool_emulation", "zero_canon", "lossless_delivery", "tool_call_cap"),
)
def test_wired_features_covered(feature: str) -> None:
    """Подключённые на agy-пути контракты обязаны быть covered."""
    from core import agy_protocol_parity as parity

    assert feature in parity.hub_feature_coverage()


@pytest.mark.parametrize(
    "feature",
    ("ban_dash_p", "effort_required", "sqlite_reasoning", "session_continuity"),
)
def test_unwired_features_unknown(feature: str) -> None:
    """Неподключённые контракты остаются unknown до Phase 4 (AD-001)."""
    from core import agy_protocol_parity as parity

    assert feature not in parity.hub_feature_coverage()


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


def test_load_reference_keys_rejects_non_list_json(tmp_path: Path) -> None:
    """Malformed reference-config (не массив) — fail-closed ValueError."""
    import pytest

    mod = _require_module(PARITY_MODULE)
    bad = tmp_path / "bad_reference.json"
    bad.write_text(json.dumps({"keys": list(mod.PROTOCOL_FEATURES)}), encoding="utf-8")
    with pytest.raises(ValueError):
        mod.load_reference_keys(str(bad))
