"""AD-004/REQ-P2-002: идемпотентность `build_wire_usage` (маркер `NormalizedPromptTokens`)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from core.usage_wire import (
    NormalizedPromptTokens,
    build_wire_usage,
    build_wire_usage_idempotent,
    is_normalized_wire_usage,
    normalize_prompt_cache_details,
)

Vector = tuple[object, object, object, int | None, bool]

# 20 векторов: (input, output, cache_read, cache_creation, input_includes_cache).
VECTORS: list[Vector] = [
    (3, 2, None, None, False),
    (3, 2, 40, None, False),
    (3, 2, 40, 7, False),
    (3, 2, None, 7, False),
    (0, 0, 0, 0, False),
    (100, 50, 0, None, False),
    (1, 1, 1, 1, False),
    (10**9, 5, 10**6, 10**3, False),
    (3, 2, -1, None, False),
    (3, 2, "x", None, False),
    (3, 2, True, None, False),
    (3, 2, 1.5, None, False),
    (None, None, None, None, False),
    (True, -1, None, None, False),
    (100, 10, 40, None, True),
    (100, 10, 0, None, True),
    (100, 10, 100, None, True),
    (10, 5, 50, None, True),
    (0, 0, None, None, True),
    (7, 3, None, 5, True),
]


def _count(v: object) -> int | None:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return v if ok and isinstance(v, int) else None


def _legacy(
    inp: object, out: object, read: object, creation: object, inc: bool
) -> tuple[dict, bool]:
    """Эталон поведения до AD-004: независимая копия старой арифметики."""
    prompt, completion, cached = _count(inp) or 0, _count(out) or 0, _count(read)
    bad = read is not None and cached is None
    details: dict[str, int] | None
    if inc:
        details, mismatch = normalize_prompt_cache_details(prompt, cached)
        bad = bad or mismatch
    else:
        prompt += (cached or 0) + (_count(creation) or 0)
        details = {"cached_tokens": cached} if cached is not None else None
    wire: dict = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if details is not None:
        wire["prompt_tokens_details"] = details
    return wire, bad


def _build(vec: Vector) -> tuple[dict, bool]:
    return build_wire_usage(vec[0], vec[1], vec[2], vec[3], input_includes_cache=vec[4])


@pytest.mark.parametrize("vec", VECTORS)
def test_raw_output_matches_legacy_byte_for_byte(vec: Vector) -> None:
    got = _build(vec)
    want = _legacy(*vec)
    assert got == want
    assert json.dumps(got[0]) == json.dumps(want[0])
    assert isinstance(got[0]["prompt_tokens"], NormalizedPromptTokens)


def test_legacy_literals_unchanged() -> None:
    wire, bad = build_wire_usage(3, 2, 40, 7, input_includes_cache=False)
    assert not bad
    assert wire == {
        "prompt_tokens": 50,
        "completion_tokens": 2,
        "total_tokens": 52,
        "prompt_tokens_details": {"cached_tokens": 40},
    }
    wire, bad = build_wire_usage(10, 5, 50, None, input_includes_cache=True)
    assert bad and wire == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


@pytest.mark.parametrize("vec", VECTORS)
def test_wire_of_wire_is_fixed_point(vec: Vector) -> None:
    wire, _ = _build(vec)
    for _ in range(3):
        cached = (wire.get("prompt_tokens_details") or {}).get("cached_tokens")
        again, inconsistent = build_wire_usage(
            wire["prompt_tokens"],
            wire["completion_tokens"],
            cached,
            None,
            input_includes_cache=False,
        )
        assert again == wire and not inconsistent
        wire = again


def test_repeated_pass_does_not_double_count() -> None:
    wire, _ = build_wire_usage(3, 2, 40, 7, input_includes_cache=False)
    again, _ = build_wire_usage(
        wire["prompt_tokens"], 2, 40, 7, input_includes_cache=False
    )
    assert again["prompt_tokens"] == 50 and again["total_tokens"] == 52


def test_plain_int_already_normalized_does_not_add_cache() -> None:
    kw: dict[str, Any] = {"input_includes_cache": False}
    plain, _ = build_wire_usage(143, 2, 40, None, **kw)
    assert plain["prompt_tokens"] == 183
    skipped, _ = build_wire_usage(143, 2, 40, 7, already_normalized=True, **kw)
    assert skipped["prompt_tokens"] == 143 and skipped["total_tokens"] == 145
    assert skipped["prompt_tokens_details"] == {"cached_tokens": 40}
    same_a, _ = build_wire_usage(5, 1, 2, None, input_includes_cache=True)
    same_b, _ = build_wire_usage(
        5, 1, 2, None, input_includes_cache=True, already_normalized=True
    )
    assert same_a == same_b


def test_marker_behaves_as_plain_int() -> None:
    marker = NormalizedPromptTokens(43)
    assert isinstance(marker, int) and marker == 43
    assert json.dumps(marker) == "43"
    wire, _ = build_wire_usage(marker, 2, 40, 7, input_includes_cache=False)
    assert wire["prompt_tokens"] == 43 and wire["total_tokens"] == 45
    assert json.dumps(wire) == (
        '{"prompt_tokens": 43, "completion_tokens": 2, "total_tokens": 45, '
        '"prompt_tokens_details": {"cached_tokens": 40}}'
    )


@pytest.mark.parametrize("vec", VECTORS)
def test_json_roundtrip_via_idempotent_builder(vec: Vector) -> None:
    wire, _ = _build(vec)
    rt: dict[str, Any] = json.loads(json.dumps(wire))
    assert type(rt["prompt_tokens"]) is int
    assert is_normalized_wire_usage(rt)
    again, inconsistent = build_wire_usage_idempotent(rt, input_includes_cache=False)
    assert again == wire and not inconsistent
    assert build_wire_usage_idempotent(wire, input_includes_cache=False)[0] == wire


def test_idempotent_builder_on_raw_mapping_adds_cache_once() -> None:
    raw = {
        "input_tokens": 3,
        "output_tokens": 2,
        "cache_read_input_tokens": 40,
        "cache_creation_input_tokens": 7,
    }
    assert not is_normalized_wire_usage(raw)
    wire, bad = build_wire_usage_idempotent(raw, input_includes_cache=False)
    assert not bad
    assert wire == {
        "prompt_tokens": 50,
        "completion_tokens": 2,
        "total_tokens": 52,
        "prompt_tokens_details": {"cached_tokens": 40},
    }
    rt = json.loads(json.dumps(wire))
    assert build_wire_usage_idempotent(rt, input_includes_cache=False)[0] == wire


def test_is_normalized_wire_usage_negatives() -> None:
    assert not is_normalized_wire_usage(None)
    assert not is_normalized_wire_usage({})
    assert not is_normalized_wire_usage({"input_tokens": 3, "output_tokens": 2})
    bad_total = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 99}
    assert not is_normalized_wire_usage(bad_total)
    bools = {"prompt_tokens": True, "completion_tokens": 0, "total_tokens": 1}
    assert not is_normalized_wire_usage(bools)


def test_deepcopy_and_copy_preserve_marker() -> None:
    wire, _ = build_wire_usage(3, 2, 40, 7, input_includes_cache=False)
    for clone in (copy.deepcopy(wire), copy.copy(wire)):
        assert clone == wire
        assert isinstance(clone["prompt_tokens"], NormalizedPromptTokens)
    marker = copy.deepcopy(NormalizedPromptTokens(9))
    assert type(marker) is NormalizedPromptTokens and marker == 9
    assert json.dumps(copy.deepcopy(wire)) == json.dumps(wire)
