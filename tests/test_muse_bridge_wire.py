"""Parity and canonicalisation tests for core.muse_bridge_wire (AD-002)."""
from __future__ import annotations

import copy
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.muse_bridge_wire import ResolvedUsage, canonical_tools, resolve_usage  # noqa: E402

PROMPT_EST = 111
COMPLETION_EST = 22


def _legacy(out: dict[str, Any], prompt_est: int, completion_est: int) -> tuple[int, int, int, bool]:
    """Дословная копия прежней арифметики server.py L3532-3569."""
    prompt_tokens = prompt_est
    completion_tokens = completion_est
    ru = out.get("usage") if isinstance(out.get("usage"), dict) else {}
    ru_prompt = ru.get("promptTokens") or ru.get("prompt_tokens") or 0
    ru_output = ru.get("outputTokens") or ru.get("output_tokens") or 0
    try:
        ru_prompt = int(ru_prompt)
    except (TypeError, ValueError):
        ru_prompt = 0
    try:
        ru_output = int(ru_output)
    except (TypeError, ValueError):
        ru_output = 0
    if ru_prompt > 0:
        prompt_tokens = ru_prompt
    if ru_output > 0:
        completion_tokens = ru_output
    ru_reasoning = ru.get("reasoningTokens") or ru.get("reasoning_tokens") or 0
    try:
        reasoning_tokens = int(ru_reasoning)
    except (TypeError, ValueError):
        reasoning_tokens = 0
    if reasoning_tokens < 0:
        reasoning_tokens = 0
    return prompt_tokens, completion_tokens, reasoning_tokens, ru_prompt > 0


# (upstream usage, expected usage_source)
VECTORS: list[tuple[Any, str]] = [
    (None, "estimate"),
    ({}, "estimate"),
    ("not-a-dict", "estimate"),
    ([1, 2], "estimate"),
    ({"promptTokens": 100, "outputTokens": 20}, "upstream"),
    ({"prompt_tokens": 100, "output_tokens": 20}, "upstream"),
    ({"promptTokens": 100}, "mixed"),
    ({"outputTokens": 20}, "mixed"),
    ({"promptTokens": "42", "outputTokens": "7"}, "upstream"),
    ({"promptTokens": "abc", "outputTokens": [1]}, "estimate"),
    ({"promptTokens": 5, "prompt_tokens": 9, "outputTokens": 1}, "upstream"),
    ({"promptTokens": 0, "prompt_tokens": 8, "output_tokens": 3}, "upstream"),
    ({"promptTokens": -4, "outputTokens": -2}, "estimate"),
    ({"promptTokens": 3.9, "outputTokens": 2.2}, "upstream"),
    ({"promptTokens": None, "outputTokens": None}, "estimate"),
    ({"reasoningTokens": 15}, "estimate"),
    ({"reasoning_tokens": -5, "promptTokens": 10}, "mixed"),
    ({"reasoningTokens": "x", "outputTokens": 4}, "mixed"),
    ({"promptTokens": 10, "outputTokens": 4, "reasoningTokens": 3}, "upstream"),
]


@pytest.mark.parametrize(("usage", "source"), VECTORS)
def test_resolve_usage_matches_legacy(usage: Any, source: str) -> None:
    prompt, completion, reasoning, real_prompt = _legacy(
        {"usage": usage}, PROMPT_EST, COMPLETION_EST
    )
    got = resolve_usage(usage, PROMPT_EST, COMPLETION_EST)
    assert (got.prompt_tokens, got.completion_tokens, got.reasoning_tokens) == (
        prompt,
        completion,
        reasoning,
    )
    assert (got.upstream_prompt > 0) is real_prompt
    assert got.usage_source == source


def test_upstream_prompt_zero_when_estimated() -> None:
    got = resolve_usage({"outputTokens": 5}, PROMPT_EST, COMPLETION_EST)
    assert got.upstream_prompt == 0
    assert got.prompt_tokens == PROMPT_EST


def test_resolved_usage_is_frozen() -> None:
    got = resolve_usage({}, 1, 2)
    assert isinstance(got, ResolvedUsage)
    mutable: Any = got
    with pytest.raises(dataclasses.FrozenInstanceError):
        mutable.prompt_tokens = 5


def test_canonical_tools_sorts_keys_recursively() -> None:
    tool = {
        "type": "function",
        "function": {
            "parameters": {"required": ["b", "a"], "properties": {"z": {}, "a": {"y": 1, "x": 2}}},
            "name": "f",
        },
    }
    out = canonical_tools([tool])[0]
    assert list(out) == ["function", "type"]
    assert list(out["function"]) == ["name", "parameters"]
    params = out["function"]["parameters"]
    assert list(params) == ["properties", "required"]
    assert list(params["properties"]) == ["a", "z"]
    assert list(params["properties"]["a"]) == ["x", "y"]
    assert params["required"] == ["b", "a"]


def test_canonical_tools_preserves_list_order_and_filters() -> None:
    raw = [{"name": "b"}, "junk", 3, {"name": "a"}]
    assert canonical_tools(raw) == [{"name": "b"}, {"name": "a"}]


@pytest.mark.parametrize("raw", [None, {}, "x", 5, ()])
def test_canonical_tools_non_list_is_empty(raw: Any) -> None:
    assert canonical_tools(raw) == []


def test_canonical_tools_does_not_mutate_input() -> None:
    raw = [{"b": {"d": 1, "c": [{"y": 1, "x": 2}]}, "a": 0}]
    before = copy.deepcopy(raw)
    canonical_tools(raw)
    assert raw == before
    assert json.dumps(raw) == json.dumps(before)


def test_canonical_tools_is_idempotent() -> None:
    raw = [{"b": {"d": 1, "c": [{"y": 1, "x": 2}]}, "a": 0}]
    once = canonical_tools(raw)
    twice = canonical_tools(once)
    assert json.dumps(once) == json.dumps(twice)


def test_canonical_tools_non_serializable_shallow_copy() -> None:
    marker = object()
    tool = {"b": 1, "a": marker}
    out = canonical_tools([tool])[0]
    assert out is not tool
    assert list(out) == ["b", "a"]
    assert out["a"] is marker


def test_canonical_tools_mixed_key_types_fallback() -> None:
    tool: dict[Any, Any] = {1: "x", "a": 2}
    out = canonical_tools([tool])[0]
    assert out == tool
    assert out is not tool
