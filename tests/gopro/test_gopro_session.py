"""Проверки приоритетов сессии, стабильности префикса и защиты заголовков."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from core.gopro_limits import GoProLimits, load_gopro_limits
from core.gopro_session import GoProSessionError, derive_session

_MODEL = "synthetic-model"


@pytest.fixture
def limits() -> GoProLimits:
    """Читает параметры из SSOT вместо дублирования рабочих лимитов."""
    root = Path(__file__).resolve().parents[2]
    config = cast(
        "dict[str, object]",
        json.loads((root / "adapters/gigachat_gopro_defaults.json").read_text()),
    )
    manifest = (root / "providers.d/gigachat-corp.yaml").read_text()
    match = re.search(r"^\s+safety_cap_s:\s*([\d.]+)", manifest, re.MULTILINE)
    assert match is not None
    config["safety_cap_s"] = float(match.group(1))
    return load_gopro_limits(config)


@pytest.fixture
def body() -> dict[str, object]:
    return {
        "messages": [
            {"role": "system", "content": "Правила"},
            {"role": "user", "content": "Первый вопрос"},
        ],
        "tools": [{"type": "function", "function": {"name": "lookup"}}],
    }


@pytest.mark.parametrize(
    "case",
    [
        (True, "private-session", "private-key", "zc"),
        (False, "private-session", "private-key", "x"),
        (False, None, "private-key", "k"),
        (False, None, None, "pfx"),
    ],
)
def test_four_tier_priority(
    limits: GoProLimits,
    body: dict[str, object],
    case: tuple[bool, str | None, str | None, str],
) -> None:
    zero_canon, explicit, cache_key, expected = case
    headers: dict[str, object] = {}
    if explicit is not None:
        headers["x-session-id"] = explicit
    if cache_key is not None:
        body["prompt_cache_key"] = cache_key
    original = deepcopy(body)
    result = derive_session(headers, body, _MODEL, limits, zero_canon=zero_canon)
    assert result.session_class == expected
    assert result.session_id.startswith(f"bridge-{expected}-")
    assert len(result.session_id) <= 64
    assert "prompt_cache_key" not in result.sanitized_body
    assert body == original
    assert "private-session" not in result.session_id
    assert "private-key" not in result.session_id


@pytest.mark.parametrize(
    "case",
    [
        ({"X-Session-ID": "  raw-session  "}, "ignored", "x", "raw-session"),
        ({}, "  raw-key  ", "k", "raw-key"),
    ],
)
def test_explicit_and_cache_ids_are_hashes(
    limits: GoProLimits,
    body: dict[str, object],
    case: tuple[dict[str, object], str, str, str],
) -> None:
    headers, cache_key, prefix, source = case
    body["prompt_cache_key"] = cache_key
    result = derive_session(headers, body, _MODEL, limits, zero_canon=False)
    digest = hashlib.sha256(source.encode()).hexdigest()[: limits.session_digest_hex_len]
    assert result.session_id == f"bridge-{prefix}-{digest}"
    again = derive_session(headers, body, _MODEL, limits, zero_canon=False)
    assert again.session_id == result.session_id


def test_prefix_is_stable_across_turns(
    limits: GoProLimits, body: dict[str, object]
) -> None:
    first = derive_session({}, body, _MODEL, limits, zero_canon=False)
    messages = body["messages"]
    assert isinstance(messages, list)
    cast("list[object]", messages).extend(
        [
            {"role": "assistant", "content": "Ответ"},
            {"role": "user", "content": "Следующий вопрос"},
        ]
    )
    later = derive_session({}, body, _MODEL, limits, zero_canon=False)
    assert later.session_id == first.session_id
    assert later.session_class == "pfx"
    assert len(later.session_id) <= 64


def test_canonical_json_ignores_mapping_insertion_order(
    limits: GoProLimits,
) -> None:
    first: dict[str, object] = {
        "messages": [{"role": "user", "content": "Привет"}],
        "tools": [{"name": "lookup", "description": "Поиск"}],
    }
    second: dict[str, object] = {
        "tools": [{"description": "Поиск", "name": "lookup"}],
        "messages": [{"content": "Привет", "role": "user"}],
    }
    left = derive_session({}, first, _MODEL, limits, zero_canon=False)
    right = derive_session({}, second, _MODEL, limits, zero_canon=False)
    assert left.session_id == right.session_id


@pytest.mark.parametrize("field", ["system", "tools", "model", "anchor"])
def test_prefix_diverges_when_identity_changes(
    limits: GoProLimits, body: dict[str, object], field: str
) -> None:
    original = derive_session({}, body, _MODEL, limits, zero_canon=False)
    changed = deepcopy(body)
    model = _MODEL
    if field == "system":
        changed["messages"] = [
            {"role": "system", "content": "Другие правила"},
            {"role": "user", "content": "Первый вопрос"},
        ]
    elif field == "tools":
        changed["tools"] = [{"type": "function", "function": {"name": "other"}}]
    elif field == "model":
        model = "other-synthetic-model"
    else:
        changed["messages"] = [
            {"role": "system", "content": "Правила"},
            {"role": "user", "content": "Другой вопрос"},
        ]
    result = derive_session({}, changed, model, limits, zero_canon=False)
    assert result.session_id != original.session_id


def test_zero_canon_generates_unique_ids_and_ignores_client_hints(
    limits: GoProLimits, body: dict[str, object]
) -> None:
    """Повторение одинаковых клиентских ключей не закрепляет Zero-Canon сессию."""
    body["prompt_cache_key"] = "private-cache"
    body["attested"] = True
    identifiers: set[str] = set()
    for _ in range(limits.max_concurrent_max):
        result = derive_session(
            {"X-Session-ID": "private-session"}, body, _MODEL, limits, zero_canon=True
        )
        assert result.session_class == "zc"
        assert result.session_id.startswith("bridge-zc-")
        assert "private" not in result.session_id
        assert "prompt_cache_key" not in result.sanitized_body
        assert "attested" not in result.sanitized_body
        identifiers.add(result.session_id)
    assert len(identifiers) == limits.max_concurrent_max


@pytest.mark.parametrize("attestation", [False, None, 1, "true"])
def test_zero_canon_body_attestation_requires_literal_true(
    limits: GoProLimits, body: dict[str, object], attestation: object
) -> None:
    body["attested"] = attestation
    with pytest.raises(GoProSessionError, match="Zero-Canon"):
        _ = derive_session({}, body, _MODEL, limits, zero_canon=True)


def test_zero_canon_rejects_unattested_route(
    limits: GoProLimits, body: dict[str, object]
) -> None:
    with pytest.raises(GoProSessionError, match="Zero-Canon"):
        _ = derive_session(
            {}, body, _MODEL, limits, zero_canon=True, attested=False
        )


@pytest.mark.parametrize("candidate", ["request_1-A.b", "  request_1-A.b  "])
def test_valid_request_id_is_preserved(
    limits: GoProLimits, candidate: str
) -> None:
    result = derive_session(
        {"x-request-id": candidate}, {}, _MODEL, limits, zero_canon=False
    )
    assert result.request_id == candidate.strip()


@pytest.mark.parametrize("candidate", ["", " ", "bad\nheader", "bad/value", "кириллица", 1])
def test_invalid_request_id_is_replaced(
    limits: GoProLimits, candidate: object
) -> None:
    result = derive_session(
        {"X-Request-ID": candidate}, {}, _MODEL, limits, zero_canon=False
    )
    assert result.request_id != candidate
    assert re.fullmatch(r"[A-Za-z0-9._-]+", result.request_id) is not None
    assert len(result.request_id) <= limits.request_id_max_len


def test_request_id_length_boundary(limits: GoProLimits) -> None:
    valid = "r" * limits.request_id_max_len
    kept = derive_session(
        {"X-Request-ID": valid}, {}, _MODEL, limits, zero_canon=False
    )
    assert kept.request_id == valid
    invalid = valid + "r"
    replaced = derive_session(
        {"X-Request-ID": invalid}, {}, _MODEL, limits, zero_canon=False
    )
    assert replaced.request_id != invalid
    assert len(replaced.request_id) <= limits.request_id_max_len


def test_oversized_session_digest_fails_closed(limits: GoProLimits) -> None:
    oversized = replace(limits, session_digest_hex_len=len(hashlib.sha256().hexdigest()))
    with pytest.raises(GoProSessionError, match="X-Session-ID"):
        _ = derive_session({}, {}, _MODEL, oversized, zero_canon=False)


@pytest.mark.parametrize("cache_key", [None, "", " ", 1, False])
def test_empty_or_invalid_hints_fall_back_to_prefix(
    limits: GoProLimits, cache_key: object
) -> None:
    result = derive_session(
        {"X-Session-ID": " "},
        {"prompt_cache_key": cache_key},
        _MODEL,
        limits,
        zero_canon=False,
    )
    assert result.session_class == "pfx"
    assert "prompt_cache_key" not in result.sanitized_body


def test_prefix_extracts_list_content_blocks(limits: GoProLimits) -> None:
    """Списочный content (строки и text-блоки) даёт тот же префиксный хеш."""
    as_str: dict[str, object] = {
        "messages": [{"role": "system", "content": "A\nB"}, {"role": "user", "content": "Q"}]
    }
    as_list: dict[str, object] = {
        "messages": [
            {"role": "system", "content": ["A", {"type": "text", "text": "B"}]},
            {"role": "user", "content": [{"type": "text", "text": "Q"}]},
        ]
    }
    assert derive_session({}, as_list, _MODEL, limits, zero_canon=False).session_id == (
        derive_session({}, as_str, _MODEL, limits, zero_canon=False).session_id
    )
