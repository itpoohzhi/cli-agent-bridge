"""Wave 0a RED repro: Zero-Canon tool-less request policy and HTTP fail-closed guard."""

from __future__ import annotations

import json
from typing import Any, cast

import pytest

from core import http_post_dispatch, passthrough_facade
from core.zc_tools_http_guard import guard_zc_tools_post
from core.zc_tools_request_policy import (
    ToolsFacts,
    ZcToolsDecision,
    decide_zc_tools,
    read_tools_facts,
    sanitize_toolless_payload,
)

TOOL: dict[str, Any] = {
    "type": "function",
    "function": {"name": "read_file", "parameters": {"type": "object"}},
}
FN: dict[str, Any] = {"name": "read_file", "parameters": {"type": "object"}}
NAMED: dict[str, Any] = {"type": "function", "function": {"name": "read_file"}}
ALL4 = ("tools", "tool_choice", "functions", "function_call")
ZC = "Zero-Canon"
CODE = "zero_canon_tools_forbidden"
ZC_HEADERS = {
    "x-review-profile": ZC,
    "x-zc-barrier": "request",
    "cache-control": "no-store",
}


def _mixed(tool_choice: Any, function_call: Any) -> dict[str, Any]:
    return {
        "tools": [TOOL],
        "tool_choice": tool_choice,
        "functions": [FN],
        "function_call": function_call,
    }


def _decide(payload: dict[str, Any], profile_active: bool = True) -> ZcToolsDecision:
    return decide_zc_tools(profile_active, read_tools_facts(payload))


DENY: list[tuple[str, dict[str, Any]]] = [
    ("E3", {"tools": [TOOL]}),
    ("E4", {"tools": [TOOL], "tool_choice": "auto"}),
    ("E5", {"tools": [TOOL], "tool_choice": "required"}),
    ("E6", {"tools": [TOOL], "tool_choice": NAMED}),
    ("E8a", {"functions": [FN]}),
    ("E8b", {"functions": [FN], "function_call": "auto"}),
    ("E8c", {"functions": [FN], "function_call": {"name": "read_file"}}),
    ("E10a", {"tool_choice": "required"}),
    ("E10b", {"tools": [], "tool_choice": "required"}),
    ("E10c", {"tools": [], "tool_choice": NAMED}),
    ("E11", {"tools": None, "functions": [FN]}),
    ("E12a", {"tools": [TOOL], "tool_choice": "none", "functions": [FN]}),
    ("E12b", _mixed("none", "auto")),
    ("E13", _mixed("auto", "none")),
    ("E15a", {"tools": {"type": "function"}}),
    ("E15b", {"tools": "x"}),
    ("E15c", {"tools": ["bad"]}),
    ("E15d", {"functions": {}}),
    ("E15e", {"tool_choice": 123}),
    ("E15f", {"function_call": []}),
]
ALLOW: list[tuple[str, dict[str, Any]]] = [
    ("E1a", {}),
    ("E1b", {"tools": None}),
    ("E1c", {"tool_choice": None, "function_call": None}),
    ("E1d", {"tools": None, "tool_choice": None, "function_call": None}),
    ("E2", {"tools": []}),
    ("E7", {"tools": [TOOL], "tool_choice": "none"}),
    ("E9", {"functions": [FN], "function_call": "none"}),
    ("E14", _mixed("none", "none")),
]
STRIP: list[tuple[str, dict[str, Any], tuple[str, ...]]] = [
    ("E1a", {}, ()),
    ("E2", {"tools": []}, ("tools",)),
    ("E7", {"tools": [TOOL], "tool_choice": "none"}, ("tools", "tool_choice")),
    ("E9", {"functions": [FN], "function_call": "none"}, ("functions", "function_call")),
    ("E14", _mixed("none", "none"), ALL4),
]


class _FakeHandler:
    def __init__(self, profile: str) -> None:
        self._review_profile = profile
        self._active_managed_turn: object | None = None
        self._delivery_reserved = 0
        self.model = "gpt-test"
        self.rejections: list[dict[str, Any]] = []
        self.route_calls: list[tuple[bytes | str, dict[str, Any]]] = []

    def _reject(
        self,
        code: int,
        reason: str,
        message: str,
        model: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> bool:
        self.rejections.append(
            {
                "code": code,
                "reason": reason,
                "message": message,
                "model": model,
                "headers": dict(extra_headers or {}),
            }
        )
        return False

    def prepare_route(self, raw: str, req: dict[str, Any]) -> None:
        self.route_calls.append((raw, req))

    def release_body(self) -> None:
        return None


class _FakeBudget:
    def release(self, _n: int) -> None:
        return None


class _FakeHost:
    _DELIVERY_BUDGET = _FakeBudget()


class _FakeContext:
    def __init__(self, payload: dict[str, Any], profile: str) -> None:
        self.raw: bytes | str = json.dumps(payload).encode("utf-8")
        self.request: dict[str, Any] = dict(payload)
        self.handler = _FakeHandler(profile)
        self.host = _FakeHost()
        self.stream = bool(payload.get("stream", False))
        self.model = str(payload.get("model", "gpt-test"))
        self.path = "/v1/chat/completions"
        self.released = 0

    def prepare_route(self, raw: bytes | str, req: dict[str, Any]) -> None:
        self.raw = raw
        self.request = dict(req)
        self.handler.prepare_route(raw, req)

    def release_body(self) -> None:
        self.released += 1


def _guard(ctx: _FakeContext) -> Any:
    return guard_zc_tools_post(cast(Any, ctx))


def _dispatch(ctx: _FakeContext) -> Any:
    return http_post_dispatch.dispatch_post(cast(Any, ctx))


def _must_not_route(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("must not route")


@pytest.mark.parametrize(("case", "payload"), DENY)
def test_zc_deny_matrix(case: str, payload: dict[str, Any]) -> None:
    decision = _decide(payload)
    assert decision.allow is False, case
    assert decision.code == CODE, case


@pytest.mark.parametrize(("case", "payload"), ALLOW)
def test_zc_allow_matrix(case: str, payload: dict[str, Any]) -> None:
    assert _decide(payload).allow is True, case


@pytest.mark.parametrize(("case", "payload", "expected"), STRIP)
def test_strip_keys_matrix(
    case: str, payload: dict[str, Any], expected: tuple[str, ...]
) -> None:
    decision = _decide(payload)
    assert decision.allow is True, case
    assert set(decision.strip_keys) == set(expected), case


@pytest.mark.parametrize(("case", "payload"), DENY + ALLOW)
def test_standard_profile_always_allows(case: str, payload: dict[str, Any]) -> None:
    decision = _decide(payload, profile_active=False)
    assert decision.allow is True, case
    assert tuple(decision.strip_keys) == (), case


def test_facts_semantics() -> None:
    absent = read_tools_facts({"tool_choice": None, "function_call": None})
    assert isinstance(absent, ToolsFacts)
    assert absent.tool_choice == "absent"
    assert absent.function_call == "absent"
    assert absent.tools_declared is False
    assert absent.functions_declared is False
    assert absent.tools_active is False
    assert absent.functions_active is False
    assert absent.active is False
    bad = read_tools_facts({"tools": "x", "tool_choice": 123, "function_call": []})
    assert bad.tools_invalid is True
    assert bad.tool_choice == "invalid"
    assert bad.function_call == "invalid"
    assert bad.active is True
    mixed = read_tools_facts(_mixed("none", "auto"))
    assert mixed.tools_declared is True
    assert mixed.tools_invalid is False
    assert mixed.tool_choice == "none"
    assert mixed.tools_active is False
    assert mixed.functions_active is True
    assert mixed.active is True


def test_sanitize_returns_copy_without_mutation() -> None:
    payload: dict[str, Any] = {
        "model": "gpt-test",
        "stream": True,
        "tools": [TOOL],
        "tool_choice": "none",
    }
    before = json.dumps(payload, sort_keys=True)
    cleaned = sanitize_toolless_payload(payload, ("tools", "tool_choice"))
    assert cleaned is not payload
    assert "tools" not in cleaned
    assert "tool_choice" not in cleaned
    assert cleaned["model"] == "gpt-test"
    assert json.dumps(payload, sort_keys=True) == before
    mixed = _mixed("none", "none")
    assert sanitize_toolless_payload(mixed, ALL4) == {}
    assert set(mixed) == set(ALL4)
    assert sanitize_toolless_payload(payload, ()) == payload


@pytest.mark.parametrize("stream", [True, False])
def test_guard_rejects_active_tools(stream: bool) -> None:
    ctx = _FakeContext({"model": "gpt-test", "stream": stream, "tools": [TOOL]}, ZC)
    assert _guard(ctx) is False
    assert len(ctx.handler.rejections) == 1
    rejection = ctx.handler.rejections[0]
    assert rejection["code"] == 400
    assert rejection["reason"] == CODE
    headers = {str(k).lower(): v for k, v in rejection["headers"].items()}
    for name, value in ZC_HEADERS.items():
        assert headers.get(name) == value


@pytest.mark.parametrize("stream", [True, False])
def test_dispatch_never_routes_on_zc_reject(
    stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _FakeContext({"model": "gpt-test", "stream": stream, "tools": [TOOL]}, ZC)
    monkeypatch.setattr(
        http_post_dispatch, "resolve_post_route", _must_not_route, raising=False
    )
    _dispatch(ctx)
    assert ctx.handler.route_calls == []
    assert len(ctx.handler.rejections) == 1
    assert ctx.handler.rejections[0]["reason"] == CODE


def test_guard_strips_toolless_keys_in_place() -> None:
    payload: dict[str, Any] = {"model": "gpt-test", "tools": [TOOL], "tool_choice": "none"}
    ctx = _FakeContext(payload, ZC)
    assert _guard(ctx) is True
    assert ctx.handler.rejections == []
    assert "tools" not in ctx.request
    assert "tool_choice" not in ctx.request
    raw_payload: dict[str, Any] = json.loads(ctx.raw)
    assert "tools" not in raw_payload
    assert "tool_choice" not in raw_payload
    assert raw_payload["model"] == "gpt-test"


def test_guard_standard_profile_is_passthrough() -> None:
    payload: dict[str, Any] = {"model": "gpt-test", "tools": [TOOL]}
    ctx = _FakeContext(payload, "standard")
    assert _guard(ctx) is True
    assert ctx.handler.rejections == []
    assert ctx.request == payload
    assert json.loads(ctx.raw) == payload


def test_passthrough_facade_handle_post_blocks_zc_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _FakeContext({"model": "claude-sonnet-5-5", "stream": True, "tools": [TOOL]}, ZC)
    monkeypatch.setattr(passthrough_facade, "begin_post", lambda _h, _ho: ctx)
    monkeypatch.setattr(passthrough_facade, "read_post_request", lambda _c: True)
    monkeypatch.setattr(passthrough_facade, "resolve_post_route", _must_not_route)
    passthrough_facade.handle_post(ctx.handler, ctx.host)
    assert len(ctx.handler.rejections) == 1
    assert ctx.handler.rejections[0]["code"] == 400
    assert ctx.handler.rejections[0]["reason"] == CODE
