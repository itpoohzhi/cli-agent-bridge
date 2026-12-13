"""Проверки паритета cache-read токенов в FSM, AGY и wire-нормализации."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGY_BRIDGE = ROOT / "bridges" / "agy-bridge"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(AGY_BRIDGE))

from agy_runtime.turn_usage_finalize import _agy_usage  # noqa: E402
from core.turn_usage_fsm import resolve_turn_usage  # noqa: E402
from core.usage_wire import (  # noqa: E402
    build_wire_usage_idempotent,
    normalize_prompt_cache_details,
)

CACHE_ALIASES: tuple[tuple[str, object], ...] = (
    ("prompt_cache_hit_tokens", 30),
    ("cacheReadTokens", 30),
    ("cache_read_tokens", 30),
    ("cache_read_input_tokens", 30),
    ("cachedTokens", 30),
    ("cached_tokens", 30),
    ("prompt_tokens_details", {"cached_tokens": 30}),
    ("input_tokens_details", {"cached_tokens": 30}),
)


def _resolve(raw: dict[str, object]) -> dict[str, object]:
    """Вычисляет usage для успешного результата в широком окне."""
    out: dict[str, object] = {"state": "done", "rc": 0, "usage": raw}
    return resolve_turn_usage(out, None, 1_000_000, False).resolved


def _wire(resolved: dict[str, object]) -> dict[str, object]:
    """Возвращает wire-словарь из результата разрешения usage."""
    value = resolved["wire"]
    assert isinstance(value, dict)
    return cast("dict[str, object]", value)


@pytest.mark.parametrize(("field", "cache_value"), CACHE_ALIASES)
def test_cache_alias_parity_in_fsm_and_agy(field: str, cache_value: object) -> None:
    """Все восемь алиасов дают одинаковый cache-read в FSM и AGY."""
    raw: dict[str, object] = {
        "input_tokens": 100,
        "output_tokens": 5,
        field: cache_value,
    }
    resolved = _resolve(raw)
    wire = _wire(resolved)
    assert wire["prompt_tokens"] == 130
    assert wire["prompt_tokens_details"] == {"cached_tokens": 30}
    assert resolved["reason"] == "within_window"
    assert resolved["raw_cache"] == 30
    assert resolved["cached"] == 30
    assert resolved["inconsistent"] is False
    agy = _agy_usage({"usage": raw})
    assert agy["prompt_tokens"] == 130
    assert agy["cached_tokens"] == 30
    assert agy["usage_present"] is True


def test_conflicting_cache_aliases_fail_closed() -> None:
    """Разные значения алиасов дают alias_conflict без wire-деталей."""
    resolved = _resolve(
        {"input_tokens": 100, "prompt_cache_hit_tokens": 30, "cached_tokens": 31}
    )
    wire = _wire(resolved)
    assert resolved["reason"] == "alias_conflict"
    assert resolved["raw_cache"] is None
    assert resolved["cached"] is None
    assert wire["prompt_tokens"] == 100
    assert "prompt_tokens_details" not in wire


def test_equal_cache_aliases_do_not_conflict() -> None:
    """Равные значения всех алиасов не считаются конфликтом."""
    raw: dict[str, object] = {"input_tokens": 100}
    for field, cache_value in CACHE_ALIASES:
        raw[field] = cache_value
    resolved = _resolve(raw)
    wire = _wire(resolved)
    assert resolved["reason"] == "within_window"
    assert resolved["raw_cache"] == 30
    assert wire["prompt_tokens"] == 130
    assert wire["prompt_tokens_details"] == {"cached_tokens": 30}


def test_agy_incident_usage_is_idempotent() -> None:
    """Инцидент 5106+8101 даёт 13207 без повторного добавления кэша."""
    raw: dict[str, object] = {"input_tokens": 5106, "cached_tokens": 8101}
    out: dict[str, object] = {"usage": raw}
    first = _agy_usage(out)
    assert first["prompt_tokens"] == 13207
    assert first["cached_tokens"] == 8101
    assert first["total_tokens"] == 13207
    built, inconsistent = build_wire_usage_idempotent(raw, input_includes_cache=False)
    wire = cast("dict[str, object]", built)
    assert wire["prompt_tokens"] == 13207
    assert inconsistent is False
    rebuilt, rebuild_inconsistent = build_wire_usage_idempotent(
        wire, input_includes_cache=False
    )
    assert cast("dict[str, object]", rebuilt)["prompt_tokens"] == 13207
    assert rebuild_inconsistent is False
    out["usage_resolved"] = {"emit_wire_usage": True, "wire": wire}
    second = _agy_usage(out)
    assert second["prompt_tokens"] == 13207
    assert second["cached_tokens"] == 8101
    assert second == first
    assert first["prompt_tokens"] != 21308


@pytest.mark.parametrize("bad_cache", [-1, "8101", True, False, 1.5, None])
def test_agy_usage_ignores_invalid_cache_values(bad_cache: object) -> None:
    """Невалидные и bool cache-read значения игнорируются."""
    result = _agy_usage(
        {"usage": {"input_tokens": 100, "cached_tokens": bad_cache}}
    )
    assert result["prompt_tokens"] == 100
    assert result["cached_tokens"] == 0
    assert result["usage_present"] is True


def test_agy_usage_empty_out() -> None:
    """Пустой результат не выдумывает usage."""
    assert _agy_usage({}) == {"usage_present": False}
    assert _agy_usage({"usage": {}})["usage_present"] is False


def test_cache_above_prompt_is_not_clamped() -> None:
    """Cache больше prompt даёт inconsistent без деталей и без clamp."""
    details, inconsistent = normalize_prompt_cache_details(100, 101)
    assert details is None
    assert inconsistent is True
    built, wire_inconsistent = build_wire_usage_idempotent(
        {"input_tokens": 100, "cached_tokens": 101},
        input_includes_cache=True,
    )
    wire = cast("dict[str, object]", built)
    assert wire_inconsistent is True
    assert wire["prompt_tokens"] == 100
    assert "prompt_tokens_details" not in wire
    assert "cached_tokens" not in wire
