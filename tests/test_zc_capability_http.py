"""HTTP-барьер возможностей Zero-Canon и согласованная очистка тела."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from http.client import HTTPMessage
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from core.http_post_context import PostHandler, PostHost, PostRequestContext
from core.zc_tools_http_guard import guard_zc_tools_post


def _context(
    payload: dict[str, object],
    headers: Mapping[str, str] | HTTPMessage | None = None,
    profile: str = "Zero-Canon",
) -> PostRequestContext:
    handler = SimpleNamespace(
        path="/v1/chat/completions",
        headers=headers if headers is not None else {"X-Review-Profile": profile},
        _review_profile=profile,
        _parsed_req=payload,
        _reject=Mock(),
        spawn=Mock(),
        write=Mock(),
    )
    context = PostRequestContext(cast(PostHandler, handler), cast(PostHost, object()))
    context.prepare_route(json.dumps(payload, ensure_ascii=False).encode(), payload)
    return context


def _assert_rejected(context: PostRequestContext, code: str) -> None:
    assert guard_zc_tools_post(context) is False
    handler = cast(SimpleNamespace, context.handler)
    handler._reject.assert_called_once_with(
        400,
        code,
        handler._reject.call_args.args[2],
        model=str(context.request.get("model") or "unknown"),
        extra_headers={
            "X-Review-Profile": "Zero-Canon",
            "X-ZC-Barrier": "request",
            "Cache-Control": "no-store",
        },
    )
    handler.spawn.assert_not_called()
    handler.write.assert_not_called()


@pytest.mark.parametrize("key", ["agent_tools", "emulate_tools"])
@pytest.mark.parametrize("value", [True, "false", 0, 1, [], {}])
@pytest.mark.parametrize("stream", [False, True])
def test_native_capabilities_fail_closed(key: str, value: object, stream: bool) -> None:
    payload = {"model": "test-model", "stream": stream, key: value}
    context = _context(payload)
    before = context.raw
    _assert_rejected(context, "zero_canon_capability_forbidden")
    assert context.raw == before
    assert context.request == payload


@pytest.mark.parametrize(
    "value", ["low", "medium", "high", "auto", "", True, 0, [], {}]
)
def test_autonomy_rejected(value: object) -> None:
    _assert_rejected(_context({"autonomy": value}), "zero_canon_capability_forbidden")


def _http_headers(pairs: Sequence[tuple[str, str]]) -> HTTPMessage:
    headers = HTTPMessage()
    for key, value in pairs:
        headers[key] = value
    return headers


@pytest.mark.parametrize("name", ["X-Exec-Profile", "x-exec-profile", "X-EXEC-PROFILE"])
@pytest.mark.parametrize("value", ["ro", "coder", "direct-full", "standard", "", "bad"])
@pytest.mark.parametrize("http_message", [False, True])
def test_any_execution_header_rejected(
    name: str, value: str, http_message: bool
) -> None:
    pairs = [("X-Review-Profile", "Zero-Canon"), (name, value)]
    headers = _http_headers(pairs) if http_message else dict(pairs)
    _assert_rejected(_context({}, headers), "zero_canon_capability_forbidden")


def test_duplicate_execution_headers_rejected() -> None:
    headers = _http_headers([("X-Exec-Profile", "ro"), ("X-Exec-Profile", "ro")])
    _assert_rejected(_context({}, headers), "zero_canon_capability_forbidden")


@pytest.mark.parametrize("value", ["standard", "", None, False, [], {}])
def test_body_review_override_cannot_cancel_http_profile(value: object) -> None:
    headers = _http_headers([("X-Review-Profile", "Zero-Canon")])
    context = _context({"extra_body": {"review_profile": value}}, headers)
    _assert_rejected(context, "zero_canon_capability_forbidden")


@pytest.mark.parametrize("extra", [False, "cwd", [], 1])
def test_malformed_extra_body_rejected(extra: object) -> None:
    _assert_rejected(_context({"extra_body": extra}), "zero_canon_capability_forbidden")


@pytest.mark.parametrize("key", ["agent_tools", "emulate_tools"])
@pytest.mark.parametrize("value", [False, None])
def test_inactive_flags_removed(key: str, value: object) -> None:
    context = _context({key: value, "model": "test-model"})
    assert guard_zc_tools_post(context) is True
    assert context.request == {"model": "test-model"}
    assert json.loads(context.raw) == context.request == context.handler._parsed_req


@pytest.mark.parametrize("value", ["off", " OFF ", None])
def test_inactive_autonomy_removed(value: object) -> None:
    context = _context({"autonomy": value})
    assert guard_zc_tools_post(context) is True
    assert (
        context.request == context.handler._parsed_req == json.loads(context.raw) == {}
    )


@pytest.mark.parametrize("cwd", ["/private/project", "", None, False, [], {}])
@pytest.mark.parametrize("with_flags", [False, True])
def test_cwd_stripping_synchronizes_all_views(cwd: object, with_flags: bool) -> None:
    nested = {"cwd": cwd, "review_profile": "Zero-Canon", "keep": "данные"}
    payload: dict[str, object] = {"model": "test-model", "extra_body": nested}
    if with_flags:
        payload.update(agent_tools=False, emulate_tools=False, autonomy="off")
    before = copy.deepcopy(payload)
    context = _context(payload)
    expected = {
        "model": "test-model",
        "extra_body": {"review_profile": "Zero-Canon", "keep": "данные"},
    }
    assert guard_zc_tools_post(context) is True
    assert context.request == context.handler._parsed_req == expected
    assert json.loads(context.raw) == expected
    assert context.raw == json.dumps(expected, ensure_ascii=False).encode("utf-8")
    assert payload == before
    assert payload["extra_body"] is nested
    assert context.request["extra_body"] is not nested
    assert context.handler._parsed_req is not payload
    cast(SimpleNamespace, context.handler)._reject.assert_not_called()


@pytest.mark.parametrize("payload", [{}, {"extra_body": {"keep": "value"}}])
def test_clean_zc_payload_unchanged(payload: dict[str, object]) -> None:
    context = _context(payload)
    before = context.raw
    assert guard_zc_tools_post(context) is True
    assert context.raw == before
    assert context.request == context.handler._parsed_req == payload


@pytest.mark.parametrize("key", ["tools", "functions"])
def test_legacy_tools_error_preserved(key: str) -> None:
    _assert_rejected(_context({key: [{"name": "read"}]}), "zero_canon_tools_forbidden")


def test_disabled_legacy_tools_are_removed() -> None:
    payload: dict[str, object] = {
        "tools": [{"type": "function"}],
        "tool_choice": "none",
        "functions": [{"name": "read"}],
        "function_call": "none",
        "extra_body": {"cwd": "/project", "keep": True},
    }
    context = _context(payload)
    assert guard_zc_tools_post(context) is True
    expected = {"extra_body": {"keep": True}}
    assert (
        json.loads(context.raw)
        == context.request
        == context.handler._parsed_req
        == expected
    )
    assert "tools" in payload
    assert payload["extra_body"] == {"cwd": "/project", "keep": True}


def test_standard_passthrough_preserves_raw_and_parsed_body() -> None:
    payload: dict[str, object] = {
        "agent_tools": True,
        "emulate_tools": True,
        "autonomy": "high",
        "extra_body": {"cwd": "/project", "review_profile": "standard"},
        "tools": [{"type": "function"}],
    }
    context = _context(payload, {"X-Exec-Profile": "coder"}, "standard")
    before = context.raw
    assert guard_zc_tools_post(context) is True
    assert context.raw == before
    assert context.request == context.handler._parsed_req == payload
    assert context.handler._parsed_req is payload
    cast(SimpleNamespace, context.handler)._reject.assert_not_called()
