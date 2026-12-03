"""Tests for core.anthropic_cache_tokens (AD-007)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

from core.anthropic_cache_tokens import (
    content_tokens,
    estimate_anthropic_tokens,
    estimate_tokens,
    is_known_claude_model,
    min_cache_chars,
    min_cache_tokens,
)
from core.prompt_cache_policy import DEFAULT_SSOT_PATH, SSOT_ENV_VAR, clear_ssot_cache, load_ssot

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"
OPUS = "claude-opus-5-5"


@pytest.fixture(autouse=True)
def _clear_ssot_cache_around_test() -> Iterator[None]:
    clear_ssot_cache()
    yield
    clear_ssot_cache()


def _ascii_with_tokens(tokens: int) -> str:
    return "a" * (tokens * 4)


def _meets_floor(model: str, text: str) -> bool:
    floor = min_cache_tokens(model)
    assert floor is not None
    return estimate_tokens(text) >= floor


def test_ascii_fast_path_is_ceil_len_over_four() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_cyrillic_is_about_twice_ascii_for_same_length() -> None:
    n = 1000
    ascii_tokens = estimate_tokens("a" * n)
    cyrillic_tokens = estimate_tokens("\u0434" * n)
    assert cyrillic_tokens == 2 * ascii_tokens


def test_cjk_and_hangul_count_one_token_per_char() -> None:
    assert estimate_tokens("\u4e2d" * 10) == 10
    assert estimate_tokens("\ud55c" * 10) == 10


def test_other_non_ascii_is_half_token_per_char() -> None:
    assert estimate_tokens("\u00e9" * 10) == 5


def test_mixed_text_sums_weights_and_rounds_up() -> None:
    # 4 ASCII (1.0) + 1 Cyrillic (0.5) + 1 CJK (1.0) = 2.5 -> 3
    assert estimate_tokens("abcd\u0434\u4e2d") == 3


def test_content_tokens_handles_str_and_text_blocks() -> None:
    assert content_tokens("abcd" * 10) == 10
    blocks = [
        {"type": "text", "text": "abcd" * 5},
        {"type": "image", "source": {"data": "x" * 4000}},
        {"type": "text", "text": "abcd" * 5},
    ]
    assert content_tokens(blocks) == 10


@pytest.mark.parametrize("content", [None, 42, {"type": "text", "text": "abcd"}, []])
def test_content_tokens_unsupported_content_is_zero(content: object) -> None:
    assert content_tokens(content) == 0


def test_haiku_boundary_4095_4096() -> None:
    assert min_cache_tokens(HAIKU) == 4096
    assert not _meets_floor(HAIKU, _ascii_with_tokens(4095))
    assert _meets_floor(HAIKU, _ascii_with_tokens(4096))


@pytest.mark.parametrize("model", [SONNET, OPUS])
def test_sonnet_opus_boundary_1023_1024(model: str) -> None:
    assert min_cache_tokens(model) == 1024
    assert not _meets_floor(model, _ascii_with_tokens(1023))
    assert _meets_floor(model, _ascii_with_tokens(1024))


def test_model_matching_is_case_insensitive() -> None:
    assert min_cache_tokens("Claude-HAIKU-x") == 4096
    assert min_cache_tokens("CLAUDE-Sonnet-x") == 1024


@pytest.mark.parametrize("model", ["gpt-4o", "", None, 123])
def test_unknown_or_missing_model_returns_none(model: object) -> None:
    assert min_cache_tokens(model) is None


def test_cyrillic_3000_chars_clears_sonnet_but_not_haiku() -> None:
    text = "\u0434" * 3000
    assert _meets_floor(SONNET, text)
    assert not _meets_floor(HAIKU, text)


def _apply_custom_ssot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data, _ = load_ssot(DEFAULT_SSOT_PATH)
    data["min_cacheable_tokens"] = {"haiku": 2000, "sonnet": 500, "opus": 500}
    data["legacy_char_weights"] = {"ascii": 0.5, "non_ascii": 1.0, "cjk_wide": 2.0}
    corpus = dict(cast("dict[str, float]", data["calibrated_corpus_weights"]))
    corpus["code_py"] = 0.5
    data["calibrated_corpus_weights"] = corpus
    breakpoints = dict(cast("dict[str, int]", data["breakpoints"]))
    breakpoints["min_chars_direct_default"] = 1234
    breakpoints["min_chars_direct_sonnet_opus"] = 1500
    breakpoints["min_chars_direct_haiku"] = 6000
    data["breakpoints"] = breakpoints
    ssot_file = tmp_path / "ssot.json"
    ssot_file.write_text(json.dumps(data), encoding="utf-8")

    monkeypatch.setenv(SSOT_ENV_VAR, str(ssot_file))
    clear_ssot_cache()


def test_ssot_override_updates_floors_weights_and_min_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_custom_ssot(tmp_path, monkeypatch)

    assert min_cache_tokens(HAIKU) == 2000
    assert min_cache_tokens(SONNET) == 500
    assert min_cache_tokens(OPUS) == 500
    assert estimate_tokens("abcd") == 2
    assert estimate_tokens("\u4e2d" * 3) == 6
    assert estimate_anthropic_tokens("abcd", corpus_class="code_py") == 2
    assert is_known_claude_model(SONNET)
    assert not is_known_claude_model("claude-unknown")
    assert not is_known_claude_model("gpt-4o")
    assert min_cache_chars(None) == 1234
    assert min_cache_chars("gpt-4o") == 1234
    assert min_cache_chars("claude-unknown") == 1234
    assert min_cache_chars(SONNET) == 1500
    assert min_cache_chars(HAIKU) == 6000

    monkeypatch.delenv(SSOT_ENV_VAR)
    clear_ssot_cache()
    assert min_cache_tokens(HAIKU) == 4096
    assert min_cache_tokens(SONNET) == 1024
    assert estimate_tokens("abcd") == 1
    assert min_cache_chars("claude-unknown") == 2048
