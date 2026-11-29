"""Regressions for Wave 1 contract hook wiring in core/passthrough_facade.py."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server
from core import contract_shadow as cs
from core import passthrough_facade as pf
from core import wave1_contract_hook as w1_hook
from core.http_post_context import PostRequestContext

FLAGS = (
    "BRIDGE_CONTRACT_SHADOW",
    "BRIDGE_CONTRACT_ENFORCE",
)


@pytest.fixture(autouse=True)
def _iso_contract_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[None]:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "no-dyn.json"))
    for name in FLAGS:
        monkeypatch.delenv(name, raising=False)
    cs.reset_shadow_metrics()
    yield
    cs.reset_shadow_metrics()


def _make_ctx(
    path: str, payload: dict[str, Any]
) -> tuple[PostRequestContext, list[tuple[int, str, str]], dict[str, int]]:
    rej: list[tuple[int, str, str]] = []
    released = {"count": 0}
    handler: Any = SimpleNamespace(
        path=path,
        close_connection=False,
        _delivery_reserved=1,
        _active_managed_turn=None,
        _reject=lambda st, code, msg: rej.append((st, code, msg)),
    )
    host: Any = SimpleNamespace(
        _DELIVERY_BUDGET=SimpleNamespace(
            release=lambda n: released.__setitem__("count", released["count"] + n)
        ),
        _budget=None,
    )
    ctx = PostRequestContext(handler, host)
    ctx.prepare_route(json.dumps(payload).encode("utf-8"), payload)
    return ctx, rej, released


def _run_handle_post(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    payload: dict[str, Any],
    *,
    read_ok: bool = True,
) -> tuple[list[tuple[int, str, str]], dict[str, int]]:
    ctx, rej, released = _make_ctx(path, payload)
    calls = {"resolve": 0, "dispatch": 0, "released": 0}

    monkeypatch.setattr(pf, "begin_post", lambda _h, _host: ctx)
    monkeypatch.setattr(pf, "read_post_request", lambda _c: read_ok)

    def fake_resolve(_c: PostRequestContext) -> Any:
        calls["resolve"] += 1
        return SimpleNamespace(tag="resolved")

    def fake_dispatch(_r: Any) -> None:
        calls["dispatch"] += 1

    monkeypatch.setattr(pf, "resolve_post_route", fake_resolve)
    monkeypatch.setattr(pf, "_dispatch", fake_dispatch)
    pf.handle_post(ctx.handler, ctx.host)
    calls["released"] = released["count"]
    return rej, calls


@pytest.mark.parametrize(
    "payload",
    [
        {
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": -5,
        },
        {"model": "m1", "messages": []},
        {"model": "m1", "messages": [{"role": "", "content": "hi"}]},
        {
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": "yes",
        },
        {
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": "bad",
        },
        {"model": "", "messages": [{"role": "user", "content": "hi"}]},
    ],
)
def test_passthrough_handle_post_enforce_rejects_invalid_chat_payload(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]
) -> None:
    monkeypatch.setenv("BRIDGE_CONTRACT_ENFORCE", "1")
    rej, calls = _run_handle_post(monkeypatch, "/v1/chat/completions", payload)
    assert len(rej) == 1 and rej[0][:2] == (400, "contract_violation")
    assert calls["resolve"] == 0 and calls["dispatch"] == 0 and calls["released"] == 1
    snap = cs.shadow_metrics_snapshot()
    assert snap["enforced_blocked"] == 1 and snap["failed"] == 1


def test_passthrough_handle_post_enforce_allows_valid_chat_and_non_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_CONTRACT_ENFORCE", "1")
    valid = {"model": "m1", "messages": [{"role": "user", "content": "hi"}], "x_ext": 1}
    for path in (
        "/v1/chat/completions",
        "/v1/chat/completions?trace=1",
        "/chat/completions",
    ):
        rej, calls = _run_handle_post(monkeypatch, path, valid)
        assert rej == [] and calls["resolve"] == 1 and calls["dispatch"] == 1
    for non_chat in ("/v1/responses", "/v1/messages", "/v1/turns/t-1/cancel"):
        rej, calls = _run_handle_post(monkeypatch, non_chat, {"input": "raw"})
        assert rej == [] and calls["resolve"] == 1 and calls["dispatch"] == 1


def test_passthrough_handle_post_shadow_observes_and_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_CONTRACT_SHADOW", "1")
    bad = {
        "model": "m1",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": -5,
    }
    rej, calls = _run_handle_post(monkeypatch, "/v1/chat/completions", bad)
    assert rej == [] and calls["resolve"] == 1 and calls["dispatch"] == 1
    assert cs.shadow_metrics_snapshot()["failed"] == 1

    def boom(_req: Any) -> Any:
        raise RuntimeError("unexpected_validator_crash")

    monkeypatch.setattr(w1_hook, "observe_chat_request", boom)
    rej2, calls2 = _run_handle_post(monkeypatch, "/v1/chat/completions", bad)
    assert rej2 == [] and calls2["resolve"] == 1 and calls2["dispatch"] == 1


def test_passthrough_handle_post_off_has_zero_overhead_and_skips_when_read_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = {
        "model": "m1",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": -5,
    }
    rej, calls = _run_handle_post(monkeypatch, "/v1/chat/completions", bad)
    assert rej == [] and calls["resolve"] == 1 and calls["dispatch"] == 1
    assert cs.shadow_metrics_snapshot()["checked"] == 0

    monkeypatch.setenv("BRIDGE_CONTRACT_ENFORCE", "1")
    hook_calls = 0

    def spy_hook(_ctx: PostRequestContext) -> bool:
        nonlocal hook_calls
        hook_calls += 1
        return True

    monkeypatch.setattr(pf, "observe_post_contract", spy_hook)
    rej2, calls2 = _run_handle_post(
        monkeypatch, "/v1/chat/completions", bad, read_ok=False
    )
    assert rej2 == [] and calls2["resolve"] == 0 and hook_calls == 0


def test_server_do_post_routes_through_passthrough_contract_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert server._transport_facade.handle_post is pf.handle_post
    monkeypatch.setenv("BRIDGE_CONTRACT_ENFORCE", "1")
    bad = {
        "model": "m1",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": -5,
    }
    ctx, rej, released = _make_ctx("/v1/chat/completions", bad)
    monkeypatch.setattr(pf, "begin_post", lambda _h, _host: ctx)
    monkeypatch.setattr(pf, "read_post_request", lambda _c: True)
    resolved = 0
    monkeypatch.setattr(
        pf,
        "resolve_post_route",
        lambda _c: (_ for _ in ()).throw(AssertionError("should_not_resolve")),
    )
    server.Handler.do_POST(ctx.handler)
    assert resolved == 0 and released["count"] == 1
    assert len(rej) == 1 and rej[0][:2] == (400, "contract_violation")
