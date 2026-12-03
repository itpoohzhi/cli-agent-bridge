"""AD-007 / REQ-P2-004: token-aware порог и per-block идемпотентность `cache_control` (opt-in)."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from core import prompt_cache_policy
from core.anthropic_cache_control import (
    FLAG_ANTHROPIC_CACHE_CONTROL,
    FLAG_ANTHROPIC_CACHE_TOKEN_AWARE,
    _mark,
    _mark_history,
    _mark_system,
    inject_anthropic_cache_control,
    is_anthropic_cache_control_enabled,
    is_token_aware_enabled,
)
from core.prompt_cache_policy import (
    DEFAULT_SSOT_PATH,
    ROLLOUT_ENV_VAR,
    SSOT_ENV_VAR,
    clear_ssot_cache,
    load_ssot,
)

CYR = "я" * 3000
LONG = "x" * 3000
SONNET = "claude-sonnet-5-5"
HAIKU = "claude-haiku-5-5"
EPHEMERAL = {"type": "ephemeral"}


@pytest.fixture(autouse=True)
def _clear_ssot_cache_around_test() -> Iterator[None]:
    clear_ssot_cache()
    yield
    clear_ssot_cache()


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
    "history-only": {
        "model": SONNET,
        "messages": [_msg("user", LONG), _msg("assistant", LONG), _msg("user", "q")],
    },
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


def test_unknown_claude_model_falls_back_to_chars_and_non_claude_skipped() -> None:
    assert _count(inject_anthropic_cache_control(_payload("claude-unknown"), token_aware=True)) == 1
    short = _payload("claude-unknown", "я" * 1000)
    assert inject_anthropic_cache_control(short, token_aware=True) == short
    for non_claude in (None, "gpt-4o"):
        payload = _payload(non_claude)
        assert inject_anthropic_cache_control(payload, token_aware=True) == payload
        assert _count(inject_anthropic_cache_control(payload, token_aware=True)) == 0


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


# ---- Wave 1 SSOT & rollout integration -----------------------------------------------


def test_ssot_override_updates_min_chars_token_floors_and_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompt_cache_policy, "DEFAULT_GIGARC_PATH", tmp_path / "missing_gigarc.json")
    data, _ = load_ssot(DEFAULT_SSOT_PATH)
    breakpoints = dict(cast("dict[str, int]", data["breakpoints"]))
    breakpoints["min_chars_direct_default"] = 500
    breakpoints["max_breakpoints_legacy_cap"] = 1
    data["breakpoints"] = breakpoints
    floors = dict(cast("dict[str, int]", data["min_cacheable_tokens"]))
    floors["haiku"] = 1000
    data["min_cacheable_tokens"] = floors
    ssot_file = tmp_path / "ssot.json"
    ssot_file.write_text(json.dumps(data), encoding="utf-8")

    monkeypatch.setenv(SSOT_ENV_VAR, str(ssot_file))
    clear_ssot_cache()

    assert _count(inject_anthropic_cache_control(_payload("claude-unknown", "x" * 600))) == 1
    assert _count(inject_anthropic_cache_control(_payload("claude-unknown", "x" * 400))) == 0
    assert _count(inject_anthropic_cache_control(_payload("gpt-4o", "x" * 600))) == 0
    assert _count(inject_anthropic_cache_control(_payload(HAIKU), token_aware=True)) == 1
    assert _count(inject_anthropic_cache_control(_history())) == 1
    assert _count(inject_anthropic_cache_control(_history(_client_system()), per_block_idempotent=True)) == 1

    monkeypatch.delenv(SSOT_ENV_VAR)
    clear_ssot_cache()
    assert _count(inject_anthropic_cache_control(_payload("claude-unknown", "x" * 600))) == 0
    assert _count(inject_anthropic_cache_control(_history())) == 2


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_rollout_off_and_shadow_disable_injection_without_mutation(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompt_cache_policy, "DEFAULT_GIGARC_PATH", tmp_path / "missing_gigarc.json")
    monkeypatch.setenv(ROLLOUT_ENV_VAR, mode)
    payload = copy.deepcopy(_history())
    before = copy.deepcopy(payload)
    out_default = inject_anthropic_cache_control(payload)
    out_opt_in = inject_anthropic_cache_control(payload, token_aware=True, per_block_idempotent=True)
    assert payload == before
    assert out_default == before
    assert out_opt_in == before
    assert out_default is not payload
    assert _count(out_default) == 0
    assert _count(out_opt_in) == 0


@pytest.mark.parametrize("mode", ["canary", "on"])
def test_rollout_gates_non_claude_and_allows_claude(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompt_cache_policy, "DEFAULT_GIGARC_PATH", tmp_path / "missing_gigarc.json")
    monkeypatch.setenv(ROLLOUT_ENV_VAR, mode)
    non_claude = _payload("gpt-4o", LONG)
    none_model = _payload(None, LONG)
    assert _count(inject_anthropic_cache_control(non_claude)) == 0
    assert _count(inject_anthropic_cache_control(none_model)) == 0
    assert _count(inject_anthropic_cache_control(_payload(SONNET, LONG))) == 1
    assert _count(inject_anthropic_cache_control(_history())) == 2


# ---- Wave 1 mutant-killing unit tests ------------------------------------------------


def test_dynamic_flags_default_false_when_config_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "missing.json"))
    monkeypatch.delenv(FLAG_ANTHROPIC_CACHE_CONTROL, raising=False)
    monkeypatch.delenv(FLAG_ANTHROPIC_CACHE_TOKEN_AWARE, raising=False)
    assert is_anthropic_cache_control_enabled() is False
    assert is_token_aware_enabled() is False


def test_dynamic_flags_fail_closed_on_corrupt_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{corrupt", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(corrupt))
    monkeypatch.setenv(FLAG_ANTHROPIC_CACHE_CONTROL, "true")
    monkeypatch.setenv(FLAG_ANTHROPIC_CACHE_TOKEN_AWARE, "true")
    assert is_anthropic_cache_control_enabled() is False
    assert is_token_aware_enabled() is False


def test_non_text_blocks_with_text_key_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompt_cache_policy, "DEFAULT_GIGARC_PATH", tmp_path / "no_gigarc.json")
    for kind in ("thinking", "image_url"):
        assert _count(inject_anthropic_cache_control(_payload(SONNET, [{"type": kind, "text": LONG}]))) == 0


def test_mark_non_text_returns_false_and_preserves_prior_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompt_cache_policy, "DEFAULT_GIGARC_PATH", tmp_path / "no_gigarc.json")
    assert _mark({"role": "assistant", "content": None}) is False
    assert _mark({"role": "assistant", "content": [{"type": "image_url"}]}) is False
    msgs = [_msg("system", LONG), _msg("system", [{"type": "image_url"}]), _msg("user", "hi")]
    out = inject_anthropic_cache_control({"model": SONNET, "messages": msgs})
    assert _count(out) == 1
    assert out["messages"][0]["content"][0]["cache_control"] == EPHEMERAL


def test_mark_system_gate_fail_keeps_history_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _mark_system([{"role": "system", "content": "hi"}], lambda _: False, False) is False
    monkeypatch.setattr(prompt_cache_policy, "DEFAULT_GIGARC_PATH", tmp_path / "no_gigarc.json")
    data, _ = load_ssot(DEFAULT_SSOT_PATH)
    bp = dict(cast("dict[str, int]", data["breakpoints"]))
    bp["max_breakpoints_legacy_cap"] = 1
    data["breakpoints"] = bp
    ssot = tmp_path / "ssot_cap1.json"
    ssot.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv(SSOT_ENV_VAR, str(ssot))
    clear_ssot_cache()
    msgs = [_msg("system", "short"), _msg("user", LONG), _msg("assistant", "ok"), _msg("user", "next")]
    out = inject_anthropic_cache_control({"model": SONNET, "messages": msgs})
    assert _count(out) == 1
    assert out["messages"][2]["content"][0]["cache_control"] == EPHEMERAL


def test_mark_history_early_returns_false() -> None:
    assert _mark_history([_msg("user", LONG), _msg("assistant", "ok")], lambda _: True, False) is False
    msgs_cached = [_msg("user", _client_system()), _msg("assistant", "ok"), _msg("user", "next")]
    assert _mark_history(msgs_cached, lambda _: True, True) is False
    msgs_short = [_msg("user", "a"), _msg("assistant", "b"), _msg("user", "c")]
    assert _mark_history(msgs_short, lambda _: False, False) is False
