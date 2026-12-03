"""AD-007 / REQ-P2-004: token-aware порог и per-block идемпотентность `cache_control` (opt-in)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

import pytest

from core.anthropic_cache_control import (
    FLAG_ANTHROPIC_CACHE_TOKEN_AWARE,
    inject_anthropic_cache_control,
)

CYR = "я" * 3000
LONG = "x" * 3000
SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"
EPHEMERAL = {"type": "ephemeral"}


def _count(node: Any) -> int:
    if isinstance(node, Mapping):
        return int("cache_control" in node) + sum(_count(v) for v in node.values())
    if isinstance(node, list):
        return sum(_count(item) for item in node)
    return 0


def _msg(role: str, content: Any) -> dict[str, Any]:
    return {"role": role, "content": content}


def _payload(model: str | None, system: Any = CYR) -> dict[str, Any]:
    body: dict[str, Any] = {"messages": [_msg("system", system), _msg("user", "hi")]}
    if model:
        body["model"] = model
    return body


def _client_system() -> list[dict[str, Any]]:
    return [{"type": "text", "text": LONG, "cache_control": dict(EPHEMERAL)}]


def _history(system: Any = LONG, model: str = SONNET) -> dict[str, Any]:
    messages = [_msg("system", system), _msg("user", LONG), _msg("assistant", LONG), _msg("user", "q")]
    return {"model": model, "messages": messages}


_CASES: dict[str, dict[str, Any]] = {
    "fresh": _history(),
    "cyr-system": _payload(SONNET),
    "system-only": _payload(SONNET, LONG),
    "history-only": {"messages": [_msg("user", LONG), _msg("assistant", LONG), _msg("user", "q")]},
    "client-system": _history(_client_system()),
}


# ---- token-aware ---------------------------------------------------------------------


def test_token_aware_cyrillic_sonnet_gets_breakpoint() -> None:
    out = inject_anthropic_cache_control(_payload(SONNET), token_aware=True)
    assert _count(out) == 1
    assert out["messages"][0]["content"][0]["cache_control"] == EPHEMERAL


def test_token_aware_cyrillic_haiku_gets_no_breakpoint() -> None:
    payload = _payload(HAIKU)
    assert inject_anthropic_cache_control(payload, token_aware=True) == payload


@pytest.mark.parametrize("model", [SONNET, HAIKU])
def test_legacy_char_path_unchanged_for_same_payload(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(FLAG_ANTHROPIC_CACHE_TOKEN_AWARE, raising=False)
    out = inject_anthropic_cache_control(_payload(model))
    assert _count(out) == 1
    assert out["messages"][0]["content"][0]["cache_control"] == EPHEMERAL
    assert inject_anthropic_cache_control(_payload(model), token_aware=False) == out


@pytest.mark.parametrize("model", [None, "gpt-4o", "claude-unknown"])
def test_unknown_model_falls_back_to_chars(model: str | None) -> None:
    assert _count(inject_anthropic_cache_control(_payload(model), token_aware=True)) == 1
    short = _payload(model, "я" * 1000)
    assert inject_anthropic_cache_control(short, token_aware=True) == short


def test_env_flag_enables_token_aware(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FLAG_ANTHROPIC_CACHE_TOKEN_AWARE, "1")
    assert _count(inject_anthropic_cache_control(_payload(SONNET))) == 1
    assert _count(inject_anthropic_cache_control(_payload(HAIKU))) == 0
    assert _count(inject_anthropic_cache_control(_payload(HAIKU), token_aware=False)) == 1


# ---- per-block idempotent ------------------------------------------------------------


def test_per_block_fresh_payload_gets_two() -> None:
    out = inject_anthropic_cache_control(_history(), per_block_idempotent=True)
    assert _count(out) == 2


def test_per_block_client_system_breakpoint_adds_at_most_one() -> None:
    payload = _history(_client_system())
    assert inject_anthropic_cache_control(payload) == payload
    out = inject_anthropic_cache_control(payload, per_block_idempotent=True)
    assert out["messages"][0] == payload["messages"][0]
    assert out["messages"][2]["content"][0]["cache_control"] == EPHEMERAL
    assert _count(out) == 2


def test_per_block_exhausted_budget_is_noop() -> None:
    payload = _history(_client_system())
    payload["tools"] = [{"function": {"name": "f"}, "cache_control": dict(EPHEMERAL)}]
    assert inject_anthropic_cache_control(payload, per_block_idempotent=True) == payload


@pytest.mark.parametrize("token_aware", [None, True])
@pytest.mark.parametrize("name", list(_CASES))
def test_per_block_idempotent_on_own_output(name: str, token_aware: bool | None) -> None:
    first = inject_anthropic_cache_control(
        copy.deepcopy(_CASES[name]), token_aware=token_aware, per_block_idempotent=True
    )
    assert _count(first) <= 2
    second = inject_anthropic_cache_control(
        first, token_aware=token_aware, per_block_idempotent=True
    )
    assert second == first


# ---- purity --------------------------------------------------------------------------


@pytest.mark.parametrize("per_block", [False, True])
@pytest.mark.parametrize("name", list(_CASES))
def test_input_never_mutated(name: str, per_block: bool) -> None:
    payload = copy.deepcopy(_CASES[name])
    before = copy.deepcopy(payload)
    out = inject_anthropic_cache_control(
        payload, token_aware=True, per_block_idempotent=per_block
    )
    assert payload == before
    assert out is not payload
    assert _count(out) <= 2
