"""Regression tests for claude-haiku-5-5 effort=off -> reasoning_effort=none on opencode-go-claude."""
from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

from core import manifest_dialect_dispatch as mdd

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_fleet() -> dict:
    return json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))


def _make_route(request_body: dict, *, subagent_id: str = "skeptic-r1-1") -> SimpleNamespace:
    return SimpleNamespace(
        model_id="claude-haiku-5-5",
        model={"backend": "opencode-go-claude"},
        request=dict(request_body),
        alias_effort=None,
        handler=SimpleNamespace(headers={"X-Subagent-Id": subagent_id, "X-Review-Profile": "Zero-Canon"}),
    )


def test_fleet_haiku_allows_off_and_maps_to_none() -> None:
    fleet = _load_fleet()
    haiku = next(m for m in fleet["models"] if m["id"] == "claude-haiku-5-5")
    assert "off" in haiku["efforts"]
    assert haiku["default_effort"] == "low"
    params = fleet["backends"]["opencode-go-claude"]["params"]
    assert params["effort_map"] == {"off": {"reasoning_effort": "none"}}


def test_quorum_thinking_disabled_maps_to_reasoning_effort_none_without_422() -> None:
    fleet = _load_fleet()
    adapter = SimpleNamespace(adapter_id="opencode-go-claude", config=fleet["backends"]["opencode-go-claude"])
    req = {
        "model": "claude-haiku-5-5",
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "sys " * 700, "cache_control": {"type": "ephemeral"}}]},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "evidence " * 400, "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "answer"},
                ],
            },
        ],
        "thinking": {"type": "disabled"},
        "stream": True,
    }
    route = _make_route(req)
    body = SimpleNamespace(request=dict(req))
    out = mdd.apply_passthrough_transforms(req, route, body, adapter)
    assert out.get("reasoning_effort") == "none"
    assert "thinking" not in out
    # Client-supplied cache_control on system + evidence block is preserved intact
    assert out["messages"][1]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_quorum_explicit_effort_off_maps_to_reasoning_effort_none() -> None:
    fleet = _load_fleet()
    adapter = SimpleNamespace(adapter_id="opencode-go-claude", config=fleet["backends"]["opencode-go-claude"])
    req = {
        "model": "claude-haiku-5-5",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "off",
        "stream": True,
    }
    route = _make_route(req)
    body = SimpleNamespace(request=dict(req))
    out = mdd.apply_passthrough_transforms(req, route, body, adapter)
    assert out.get("reasoning_effort") == "none"
    assert "thinking" not in out
