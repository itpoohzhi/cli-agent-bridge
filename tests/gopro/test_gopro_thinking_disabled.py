"""Регрессия отключения thinking и приоритетов reasoning в обоих кодеках."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import cast

import pytest

from core.gopro_codec_openai import build_gopro_openai_request
from core.gopro_codec_options import build_gopro_request
from core.gopro_limits import GoProLimits
from core.gopro_shared import thinking_disabled_effort
from tests.gopro.test_gopro_openai_adapter import limits, mapping

__all__ = ["limits"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"thinking": {"type": "disabled"}}, "off"),
        ({"thinking": {"type": "  DISABLED "}}, "off"),
        ({"thinking": {"type": "enabled"}}, None),
        ({"thinking": "disabled"}, None),
        ({"thinking": None}, None),
        ({"thinking": []}, None),
        ({}, None),
        ({"thinking": {}}, None),
        ({"thinking": {"type": 1}}, None),
        ({"thinking": {"type": None}}, None),
    ],
)
def test_thinking_disabled_effort(
    body: Mapping[str, object], expected: str | None,
) -> None:
    """Распознаёт только строковый disabled во вложенном отображении."""
    assert thinking_disabled_effort(body) == expected


def _build(
    limits: GoProLimits, extra: Mapping[str, object], codec: str,
) -> dict[str, object]:
    """Собирает и декодирует запрос выбранного кодека без Any."""
    body: dict[str, object] = {
        "messages": [{"role": "user", "content": "Привет"}],
    }
    body.update(extra)
    builder = build_gopro_openai_request if codec == "openai" else build_gopro_request
    raw = builder(
        body, "upstream", limits.default_max_tokens, limits,
        safe_input_tokens=limits.default_safe_input_tokens,
    )
    return mapping(cast("object", json.loads(raw)))


@pytest.mark.parametrize("codec", ["openai", "v2"])
def test_disabled_matches_explicit_off(limits: GoProLimits, codec: str) -> None:
    """Отключение thinking эквивалентно явному reasoning_effort=off."""
    result = _build(limits, {"thinking": {"type": "disabled"}}, codec)
    assert result == _build(limits, {"reasoning_effort": "off"}, codec)
    if codec == "openai":
        assert result["reasoning_effort"] == "off"
    else:
        assert mapping(result["model_options"])["reasoning"] == {"effort": "off"}


@pytest.mark.parametrize("codec", ["openai", "v2"])
@pytest.mark.parametrize(
    ("explicit", "expected"),
    [
        ({"reasoning_effort": "high"}, "high"),
        ({"reasoning": {"effort": "medium"}}, "medium"),
    ],
)
def test_explicit_reasoning_precedes_thinking(
    limits: GoProLimits, codec: str, explicit: Mapping[str, object], expected: str,
) -> None:
    """Явный reasoning сохраняет приоритет над отключением thinking."""
    extra = dict(explicit)
    extra["thinking"] = {"type": "disabled"}
    result = _build(limits, extra, codec)
    if codec == "openai":
        assert result["reasoning_effort"] == "high"
    else:
        assert mapping(result["model_options"])["reasoning"] == {"effort": expected}


@pytest.mark.parametrize("codec", ["openai", "v2"])
def test_enabled_does_not_set_reasoning(limits: GoProLimits, codec: str) -> None:
    """Включённый thinking не задаёт неявный уровень reasoning."""
    result = _build(limits, {"thinking": {"type": "enabled"}}, codec)
    if codec == "openai":
        assert "reasoning_effort" not in result
    else:
        assert "reasoning" not in mapping(result["model_options"])
