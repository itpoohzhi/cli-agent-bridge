"""Контракт wiring-верификатора протокольных фич AGY (Council cycle 2/3, F-001)."""

from __future__ import annotations

import pytest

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
    ("tool_emulation", "zero_canon", "lossless_delivery"),
)
def test_wired_features_covered(feature: str) -> None:
    """Подключённые на agy-пути контракты обязаны быть covered."""
    from core import agy_protocol_parity as parity

    assert feature in parity.hub_feature_coverage()


@pytest.mark.parametrize(
    "feature",
    ("ban_dash_p", "effort_required", "sqlite_reasoning", "session_continuity", "tool_call_cap"),
)
def test_unwired_features_unknown(feature: str) -> None:
    """Неподключённые контракты остаются unknown до Phase 4 (AD-001)."""
    from core import agy_protocol_parity as parity

    assert feature not in parity.hub_feature_coverage()
