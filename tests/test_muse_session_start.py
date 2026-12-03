"""Tests for the pure Muse session-start helper."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from adapters.stdio_drivers import muse_session_start as mod
from adapters.stdio_drivers.muse_codec import build_session_start_msg, is_uuid7, uuid7
from adapters.stdio_drivers.muse_driver import _MUSE_SERVE_ARGS  # pyright: ignore[reportPrivateUsage]

_BLOCKED = "muse-wonder-" + "1.0"


@pytest.mark.parametrize(
    ("ctx", "config", "expected"),
    [
        ({"model_id": " a ", "model": "b"}, {"model_id": "c"}, "a"),
        ({"model_id": "  ", "model": "b"}, {"model_id": "c"}, "b"),
        ({"model_id": "", "model": None}, {"model_id": "c", "model": "d"}, "c"),
        ({}, {"model_id": " ", "model": " d "}, "d"),
        ({"model_id": 5}, {"model": 7}, None),
        ({}, {}, None),
    ],
)
def test_model_precedence(ctx: dict[str, Any], config: dict[str, Any], expected: str | None) -> None:
    assert mod.resolve_model_id(ctx, config) == expected


def _legacy_approval(ctx: dict[str, Any], config: dict[str, Any]) -> str:
    return str(ctx.get("approval_mode") or config.get("approval_mode") or "denyUnmatched")


def _legacy_zero_canon(ctx: dict[str, Any]) -> bool:
    profile_norm = str(ctx.get("review_profile") or "").strip().lower().replace("_", "-")
    return profile_norm == "zero-canon" or str(ctx.get("zero_canon") or "").strip().lower() in ("1", "true")


_CTXS: list[dict[str, Any]] = [
    {}, {"approval_mode": "allow"}, {"approval_mode": ""}, {"review_profile": "Zero_Canon"},
    {"review_profile": " zero-canon "}, {"zero_canon": "TRUE"}, {"zero_canon": 1},
    {"zero_canon": "0"}, {"zero_canon": "no"}, {"review_profile": "standard"},
]


@pytest.mark.parametrize("ctx", _CTXS)
def test_approval_and_zero_canon_parity(ctx: dict[str, Any]) -> None:
    for config in ({}, {"approval_mode": "cfg"}):
        assert mod.resolve_approval_mode(ctx, config) == _legacy_approval(ctx, config)
    assert mod.is_zero_canon(ctx) is _legacy_zero_canon(ctx)


def test_no_model_omits_model_id() -> None:
    for ctx, cfg in (({}, {}), ({"model_id": " "}, {"model": ""})):
        raw = mod.build_session_start_payload(ctx, cfg, uuid7(), 2)
        body = _normalized(raw)
        assert body["id"] == 2
        assert "modelId" not in body["params"]


def _normalized(raw: bytes) -> dict[str, Any]:
    parsed = json.loads(raw.decode("utf-8"))
    parsed["params"].pop("commandId", None)
    return parsed


@pytest.mark.parametrize("ctx", [{"model": "m-x"}, {"model": "m-x", "zero_canon": "1"}])
def test_payload_matches_codec(ctx: dict[str, Any]) -> None:
    sid = uuid7()
    assert is_uuid7(sid)
    payload = mod.build_session_start_payload(ctx, {"approval_mode": "cfg"}, sid, 9)
    assert payload is not None
    expected = build_session_start_msg(
        sid, "m-x", "cfg", None, 9, clear_developer_prompt=mod.is_zero_canon(ctx),
    )
    assert _normalized(payload) == _normalized(expected)
    body = _normalized(payload)
    assert body["id"] == 9
    assert body["params"]["modelId"] == "m-x"
    assert body["params"]["sessionId"] == sid


def test_serve_flags() -> None:
    assert len(mod.SUPPORTED_MUSE_SERVE_FLAGS) == 6
    assert mod.SUPPORTED_MUSE_SERVE_FLAGS == {a for a in _MUSE_SERVE_ARGS if a.startswith("--")}
    assert mod.unsupported_serve_flags(_MUSE_SERVE_ARGS) == ()
    assert mod.unsupported_serve_flags(["serve", "--preset=empty", "--bogus", "--x=1"]) == ("--bogus", "--x=1")


def test_no_blocked_model_literal() -> None:
    for value in vars(mod).values():
        if isinstance(value, str):
            assert _BLOCKED not in value
        elif isinstance(value, frozenset | tuple):
            assert all(_BLOCKED not in str(item) for item in value)  # pyright: ignore[reportUnknownVariableType]
    assert _BLOCKED not in Path(mod.__file__).read_text(encoding="utf-8")
