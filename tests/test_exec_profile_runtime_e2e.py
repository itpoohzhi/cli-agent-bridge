"""E2E-связка exec-profile plan/lease через resident-, native- и ingress-пути."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

import io
import json
import re
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from adapters.stdio_resident_adapter import StdioResidentAdapter
from adapters.stdio_resident_runtime import ResidentTrustConfig
from core.backend_adapter import TurnContext
from core.exec_profile_capabilities import lookup_backend_capabilities
from core.exec_profile_codex_context import _zero_canon
from core.exec_profile_dispatch import apply_exec_plan_to_ctx
from core.exec_profile_host import ExecProfileService
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_resident import prepare_resident_chat
from core.exec_profile_types import (
    CwdFacts, ExecConfigSnapshot, ExecGrant, ExecPlan, ExecPolicyInput, ExecRequest,
)
from core.http_post_context import PostRequestContext
from core.http_post_dispatch import _serve_native
from core.http_post_ingress import read_post_request
from core.http_post_routing import PostRoute
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import ResidentExecutionTrust
from core.stdio_resident.codex_protocol_fsm import (
    EventKind, ProtocolEvent, ProtocolPhase, ProtocolState, transition,
)
from core.stdio_resident.runtime_wire import prepare_runtime_spec
from core.stdio_resident.zero_canon_router import ZeroCanonIsolation, zero_canon_isolation
from core.turn_dispatch import _build_turn_context

_CODEX_PROTO = "codex-app-server-v2"
_CLAUDE_PROTO = "claude-stream-json"
_CLAUDE_ARGV = tuple(
    "claude --print --input-format stream-json --output-format stream-json --verbose".split()
)
_MODEL = "gpt-6.1-terra"
_CLAUDE_MODEL = "claude-sonnet-5-5"
_PROFILES = ("ro", "coder", "direct-full")
_MSGS = [{"role": "user", "content": "hi"}]
_CLAUDE_TOOL_EVENT = {"type": "assistant", "message": {"role": "assistant", "content": [
    {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"file_path": "x"}}]}}


def _plan(cwd: Path, profile: str, protocol: str = _CODEX_PROTO) -> ExecPlan:
    c = str(cwd)
    policy = ExecPolicyInput(
        request=ExecRequest(profile), feature_enabled=True, snapshot_valid=True,
        config_generation=1, principal_id="principal", cwd_facts=CwdFacts(True, True, c, True),
        grant=ExecGrant("grant", frozenset(_PROFILES), (c,)),
        capabilities=lookup_backend_capabilities("stdio_resident", protocol),
    )
    plan = resolve_exec_plan(policy).plan
    assert plan is not None
    return plan


def _service(monkeypatch: pytest.MonkeyPatch) -> ExecProfileService:
    svc = ExecProfileService()
    snapshot = ExecConfigSnapshot(True, True, 1, "digest", {}, ())
    monkeypatch.setattr(svc._config, "load_snapshot", lambda **_: snapshot)
    return svc


def _ident(ephemeral: bool, reason: str) -> ResidentIdentity:
    return ResidentIdentity("principal", "chat", ephemeral, "", "turn", "scope", "", "sid", reason)


def _trust(svc: ExecProfileService, plan: ExecPlan, ephemeral: bool) -> ResidentExecutionTrust:
    reason = "zero_canon_ephemeral" if ephemeral else "zero_canon_keyed"
    return ResidentExecutionTrust(_ident(ephemeral, reason), plan, svc.acquire_lease(plan), svc)


def _codex_adapter(monkeypatch: pytest.MonkeyPatch) -> StdioResidentAdapter:
    monkeypatch.setenv("BRIDGE_STDIO_RESIDENT_REQUIRE_AUTH", "0")
    monkeypatch.setenv("BRIDGE_CODEX_APP_SERVER_V2_ENABLED", "1")
    cfg = {"bridge": {"options": {"protocol": _CODEX_PROTO}}}
    return StdioResidentAdapter("codex", cfg, cli_argv=["codex", "app-server"])


def _claude_adapter(monkeypatch: pytest.MonkeyPatch) -> StdioResidentAdapter:
    monkeypatch.setenv("BRIDGE_STDIO_RESIDENT_REQUIRE_AUTH", "0")
    monkeypatch.setenv("STDIO_RESIDENT_CLAUDE_CODEX_PROTOCOL_ENABLED", "1")
    cfg = {"bridge": {"options": {"protocol": _CLAUDE_PROTO, "step_dedup": "arbiter"}}}
    return StdioResidentAdapter("claude-p", cfg, cli_argv=list(_CLAUDE_ARGV))


def _turn_ctx() -> dict[str, Any]:
    return {
        "model": _MODEL, "effort": "medium", "prompt": "hi", "backend": "codex", "images": [],
        "rpc": {"system": None, "runnable": True, "items": []}, "cwd": "", "raw_key": "",
        "keyed": False, "route": "nokey", "requested_turn_id": "", "resume_turn_id": "",
        "messages": [], "attached_existing": False,
    }


def _native_route(
    svc: ExecProfileService, built: list[tuple[dict[str, Any], Any]]
) -> tuple[SimpleNamespace, PostRoute]:
    handler = SimpleNamespace(
        _trace=SimpleNamespace(request_id="req-1", subagent_id=None), _client_tag=lambda: "test",
        headers=HTTPMessage(), connection=None, path="/v1/chat/completions", _exec_lease=None,
        _exec_plan=None, server=SimpleNamespace(_exec_profiles=svc), _trace_log_fields=lambda: "",
        _serve_resilient=lambda _b, fn: fn(),
    )
    handler._serve_json = lambda turn_ctx: built.append(
        (turn_ctx, _build_turn_context(handler, turn_ctx, None, None, "codex"))
    )
    host = SimpleNamespace(
        _key_hash=lambda k: k, _log=lambda _m: None, BACKENDS={}, _client_gone=lambda _c: False,
        TURN_MANAGER=None,
    )
    ingress = PostRequestContext(handler, host)
    body = {"model": _MODEL, "stream": False}
    route = PostRoute(ingress, body, _MODEL, _MODEL, 13, {"backend": "codex"})
    return handler, route


@pytest.mark.parametrize("profile", ("ro", "coder", "direct-full"))
def test_native_path_strips_exec_keys_from_turn_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    """Native-путь убирает exec-ключи из сырого turn-контекста."""
    svc = _service(monkeypatch)
    built: list[tuple[dict[str, Any], Any]] = []
    _handler, route = _native_route(svc, built)
    ctx = _turn_ctx()
    assert apply_exec_plan_to_ctx(route, ctx, _plan(tmp_path, profile)) is True
    assert "exec_authorization_scope" in ctx
    assert "exec_effective_profile" in ctx
    _serve_native(route, ctx)
    assert len(built) == 1
    raw_ctx, turn = built[0]
    assert isinstance(turn, TurnContext)
    assert turn.cwd == str(tmp_path)
    assert "exec_authorization_scope" not in raw_ctx
    assert "exec_effective_profile" not in raw_ctx


def test_build_turn_context_omits_exec_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """_build_turn_context не переносит exec-ключи в TurnContext."""
    built: list[tuple[dict[str, Any], Any]] = []
    handler, _route = _native_route(_service(monkeypatch), built)
    scratch = ("requested_turn_id", "resume_turn_id", "messages", "raw_key", "keyed")
    ctx = {k: v for k, v in _turn_ctx().items() if k not in scratch}
    ctx["exec_authorization_scope"] = "scope"
    ctx["exec_effective_profile"] = "coder"
    turn = _build_turn_context(handler, ctx, None, None, "codex")
    assert isinstance(turn, TurnContext)
    assert not hasattr(turn, "exec_authorization_scope")
    assert not hasattr(turn, "exec_effective_profile")


@pytest.mark.parametrize("exec_profile", ("ro", "coder"))
def test_chat_ingress_rejects_zero_canon_capability(
    monkeypatch: pytest.MonkeyPatch, exec_profile: str
) -> None:
    """Ingress отклоняет zero-canon вместе с exec-профилем: 400 и барьерный заголовок."""
    raw = json.dumps({"model": _MODEL, "messages": _MSGS}).encode()
    headers = HTTPMessage()
    headers["Content-Length"] = str(len(raw))
    headers["Content-Type"] = "application/json"
    headers["X-Review-Profile"] = "Zero-Canon"
    headers["X-Exec-Profile"] = exec_profile
    host = SimpleNamespace(
        FLEET={"image_limits": {"max_body_bytes": 100000}}, _budget=None, PROVIDER_SCOPES={},
        REQUEST_ATTRIBUTION_ENABLED=False, _trace_headers=None,
        _PROVIDER_CHAT_RE=re.compile(r"^/([^/]+)/v1/chat/completions$"),
    )
    handler = SimpleNamespace(
        headers=headers, rfile=io.BytesIO(raw), path="/v1/chat/completions", _delivery_reserved=0,
        _trace=None, _reject=Mock(), _send=Mock(), _telemetry_meta_request=lambda _req: None,
        server=SimpleNamespace(_exec_profiles=_service(monkeypatch)),
    )
    context = PostRequestContext(handler, host)
    assert read_post_request(context) is False
    call = handler._reject.call_args
    assert call.args[:2] == (400, "zero_canon_capability_forbidden")
    assert call.kwargs["extra_headers"]["X-ZC-Barrier"] == "request"


def _drive_codex(
    adapter: StdioResidentAdapter, prep: Any, review: str | None, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Any], dict[str, Any], Any, Any]:
    _argv, cwd, _env = _spec(adapter, prep, review)
    drv: Any = adapter._driver
    drv._state = ProtocolState(phase=ProtocolPhase.INITIALIZED)
    drv._bind_handle_state(handle := Mock(), drv._ctx())

    def ack(*_a: object) -> bool:
        msg = {"id": drv.protocol_state.pending_request_id, "result": {"thread": {"id": "th-1"}}}
        drv._state, _ = transition(drv.protocol_state, ProtocolEvent(EventKind.SERVER_FRAME, msg))
        return drv._state.phase is ProtocolPhase.THREAD_READY

    monkeypatch.setattr(drv, "_await_phase", ack)
    ctx = {**prep.extra_turn_context, "cwd": cwd, "review_profile": prep.envelope.review_profile}
    assert drv.prepare_turn(handle, ctx) is True
    tp = json.loads(handle.write.call_args.args[0])["params"]
    tf = json.loads(drv.encode_turn("hi", ctx))
    reply = {"jsonrpc": "2.0", "id": tf["id"], "result": {"turn": {"id": "tu-1"}}}
    drv.decode_line(json.dumps(reply))
    params = {"threadId": "th-1", "turnId": "tu-1", "delta": "SECRET"}
    delta = {"jsonrpc": "2.0", "method": "item/commandExecution/outputDelta", "params": params}
    return tp, tf["params"], drv.decode_line(json.dumps(delta)), drv.protocol_state


def _prep(adapter: StdioResidentAdapter, data: dict[str, Any], trusted: Any, proto: str) -> Any:
    config = ResidentTrustConfig(trusted_identity=trusted, protocol=proto)
    return prepare_resident_chat(adapter, data, config)


def _spec(adapter: StdioResidentAdapter, prep: Any, review: str | None) -> Any:
    drv, builder = adapter._driver, prep.options.argv_builder()
    if review is None:
        return prepare_runtime_spec(drv, prep.envelope, builder, ZeroCanonIsolation(drv, None))
    with zero_canon_isolation(drv, review) as iso:
        return prepare_runtime_spec(drv, prep.envelope, builder, iso)


@pytest.mark.parametrize(("profile", "sb", "pol"), (
    ("ro", "read-only", "readOnly"), ("coder", "workspace-write", "workspaceWrite"),
    ("direct-full", "danger-full-access", "dangerFullAccess")))
def test_codex_exec_profile_full_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str, sb: str, pol: str
) -> None:
    svc, adapter = _service(monkeypatch), _codex_adapter(monkeypatch)
    trust = _trust(svc, _plan(tmp_path, profile), True)
    data = {"model": _MODEL, "messages": _MSGS, "review_profile": "standard"}
    prep = _prep(adapter, data, trust, _CODEX_PROTO)
    ctx = prep.extra_turn_context
    assert prep.envelope.identity.ephemeral is True
    assert (ctx["ephemeral"], ctx["zero_canon"], ctx["conversation_key"]) == (True, False, "")
    tp, up, chunk, st = _drive_codex(adapter, prep, None, monkeypatch)
    assert (tp["sandbox"], tp["cwd"], up["sandboxPolicy"]["type"]) == (sb, str(tmp_path), pol)
    assert (st.zero_canon, st.error_code, st.exec_plan.effective_profile) == (False, None, profile)
    assert chunk.reasoning and "SECRET" not in chunk.reasoning
    svc.release_lease(trust.exec_lease)


@pytest.mark.parametrize("profile", ("ro", "coder", "direct-full"))
def test_claude_exec_profile_full_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    svc, adapter = _service(monkeypatch), _claude_adapter(monkeypatch)
    trust = _trust(svc, _plan(tmp_path, profile, _CLAUDE_PROTO), True)
    data = {"model": _CLAUDE_MODEL, "messages": _MSGS, "review_profile": "standard"}
    prep = _prep(adapter, data, trust, _CLAUDE_PROTO)
    argv, cwd, _env = _spec(adapter, prep, None)
    ctx = {**prep.extra_turn_context, "cwd": cwd, "review_profile": prep.envelope.review_profile}
    assert (ctx["ephemeral"], ctx["zero_canon"], ctx["conversation_key"]) == (True, False, "")
    flags = dict(zip(argv, argv[1:], strict=False))
    assert "--protocol" not in argv and "--step-dedup" not in argv
    assert flags["--permission-mode"] == ("dontAsk" if profile == "ro" else "bypassPermissions")
    assert profile != "ro" or flags["--tools"] == "Read,Grep,Glob"
    adapter._driver.prepare_turn(None, ctx)
    chunk = adapter._driver.decode_line(json.dumps(_CLAUDE_TOOL_EVENT))
    assert (chunk.reasoning, chunk.tool_calls) == ("[native tool progress]\n", [])
    adapter._driver.perform_turn_teardown(None, {})
    svc.release_lease(trust.exec_lease)


@pytest.mark.parametrize("ephemeral", (True, False))
def test_zero_canon_wire_codex_and_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ephemeral: bool
) -> None:
    monkeypatch.setenv("BRIDGE_ZC_STATIC_CWD_PATH", str(tmp_path / "zc-empty"))
    ident: ResidentIdentity = _ident(
        ephemeral, "zero_canon_ephemeral" if ephemeral else "zero_canon_keyed")
    data = {"model": _MODEL, "effort": "medium", "cwd": str(tmp_path), "prompt": "hi",
            "review_profile": "zero-canon"}
    codex, claude = _codex_adapter(monkeypatch), _claude_adapter(monkeypatch)
    preps = [_prep(codex, data, ident, _CODEX_PROTO), _prep(claude, data, ident, _CLAUDE_PROTO)]
    assert all(p.extra_turn_context["zero_canon"] is True for p in preps)
    assert all(p.envelope.exec_plan is None for p in preps)
    tp, up, _chunk, st = _drive_codex(codex, preps[0], "zero-canon", monkeypatch)
    assert tp["sandbox"] == "read-only"
    assert up["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
    assert (st.phase, st.error_code) == (ProtocolPhase.FAILED, "zero_canon_tool_event_forbidden")
    assert _zero_canon({"review_profile": "standard", "zero_canon": False}, fallback=True) is True
    with zero_canon_isolation(claude._driver, "zero-canon") as iso:
        assert iso.active is True
        argv = iso.argv(list(_CLAUDE_ARGV), _CLAUDE_MODEL, "medium")
    assert "--strict-mcp-config" in argv and "bypassPermissions" not in argv
