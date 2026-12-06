"""Реальные ingress/dispatch seams с изолированными внешними портами."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

import hashlib
import io
import json
import re
from dataclasses import dataclass
from http.client import HTTPMessage
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core import fallback_http_hook, http_post_dispatch as dispatch
from core.exec_profile_host import ExecProfileService
from core.exec_profile_sessions import ExecTurnLease
from core.exec_profile_types import CwdFacts, ExecConfigSnapshot, ExecGrant, ExecPlan
from core.http_post_context import PostRequestContext
from core.http_post_ingress import read_post_request
from core.http_post_routing import PostRoute
from core.stdio_resident.process_io import ResidentProcessHandle


@dataclass(frozen=True, slots=True)
class Harness:
    handler: Any
    host: Any
    service: ExecProfileService
    load: Mock
    alias: Mock
    spawn: Mock
    write: Mock


def _wire(harness: Harness, request: dict[str, Any], headers: tuple[tuple[str, str], ...] = ()) -> PostRequestContext:
    raw = json.dumps(request).encode()
    handler = harness.handler
    handler.headers = HTTPMessage()
    handler.headers["Content-Length"] = str(len(raw))
    for key, value in headers:
        handler.headers[key] = value
    handler.rfile = io.BytesIO(raw)
    handler.path = "/v1/chat/completions"
    return PostRequestContext(handler, harness.host)


def _route(context: PostRequestContext) -> PostRoute:
    return PostRoute(context, context.request, "test", "test", 4, {"backend": "test"})


def _render(route: PostRoute, ctx: dict[str, Any], adapter: object) -> bool:
    del route, adapter
    ctx.update(raw_key="", keyed=False, route="nokey", messages=[])
    return True


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    service = ExecProfileService()
    grant = ExecGrant("grant", frozenset({"ro", "coder", "direct-full"}), ("/canonical/project",))
    digest = hashlib.sha256(b"TOKEN-SENTINEL").hexdigest()
    snapshot = ExecConfigSnapshot(True, True, 1, "config", {digest: grant}, ())
    load = Mock(return_value=snapshot)
    monkeypatch.setattr(service._config, "load_snapshot", load)
    handler = Mock()
    handler.server = SimpleNamespace(_exec_profiles=service)
    handler._delivery_reserved, handler._trace = 0, None
    handler._exec_lease, handler._exec_plan = None, None
    adapter = SimpleNamespace(kind="stdio_resident", _protocol="codex-app-server-v2", preflight_check=lambda: True)
    host = Mock()
    host.PassthroughAdapter = type("PassthroughAdapter", (), {})
    host.FLEET = {"image_limits": {"max_body_bytes": 100000}}
    host._budget, host.REQUEST_ATTRIBUTION_ENABLED = None, False
    host._PROVIDER_CHAT_RE = re.compile(r"^/([^/]+)/v1/chat/completions$")
    host._trace_headers = None
    host.PROVIDER_SCOPES = {"provider": {}}
    host._auth_ok.return_value = True
    host._extract_auth_token.return_value = "TOKEN-SENTINEL"
    host.BACKENDS.get.return_value = adapter
    host._is_detached_enabled.return_value = False
    alias, spawn, write = Mock(return_value=False), Mock(), Mock()
    monkeypatch.setattr(fallback_http_hook, "dispatch", alias)
    monkeypatch.setattr(ResidentProcessHandle, "spawn", spawn)
    monkeypatch.setattr(ResidentProcessHandle, "write", write)
    monkeypatch.setattr(dispatch, "observe_post_contract", Mock(return_value=True))
    monkeypatch.setattr(dispatch, "resolve_post_route", _route)
    monkeypatch.setattr(dispatch, "selected_route_allowed", Mock(return_value=True))
    monkeypatch.setattr(dispatch, "guard_route_payload", Mock(return_value=True))
    monkeypatch.setattr(dispatch, "_native_parameters", Mock(return_value={"cwd": "", "images": []}))
    monkeypatch.setattr(dispatch, "_native_inputs", Mock(return_value=adapter))
    monkeypatch.setattr(dispatch, "_render_native", _render)
    monkeypatch.setattr(dispatch, "log_route", Mock(return_value=None))
    monkeypatch.setattr("core.exec_profile_dispatch.inspect_exec_cwd", Mock(return_value=CwdFacts(True, True, "/canonical/project", True)))
    return Harness(handler, host, service, load, alias, spawn, write)


def _run(harness: Harness, context: PostRequestContext) -> None:
    if read_post_request(context):
        dispatch.dispatch_post(context)
    harness.spawn.assert_not_called()
    harness.write.assert_not_called()


def _error(harness: Harness, status: int, code: str) -> None:
    args = harness.handler._send.call_args.args
    assert args[0] == status
    assert args[1]["error"]["type"] == args[1]["error"]["code"] == code
    assert "TOKEN-SENTINEL" not in repr(args)
    harness.handler._serve_json.assert_not_called()
    harness.handler._serve_sse.assert_not_called()
    harness.handler._serve_resilient.assert_not_called()


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("agy", ["0", "1"])
def test_flag_matrix_standard_has_no_grant_io(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, enabled: str, agy: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", agy)
    request = {"model": "test", "messages": [{"role": "user", "content": "hello"}], "tools": [{"type": "function"}]}
    context = _wire(harness, request)
    assert isinstance(context.handler.rfile, io.BytesIO)
    raw = context.handler.rfile.getvalue()
    _run(harness, context)
    assert context.raw == raw and context.request == request
    harness.load.assert_not_called()
    harness.handler._serve_resilient.assert_called_once()
    assert harness.service.sessions.active_leases_snapshot() == ()


@pytest.mark.parametrize("agy", ["0", "1"])
@pytest.mark.parametrize("profile", ["ro", "coder", "direct-full"])
def test_disabled_elevated_denies_without_io(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, agy: str, profile: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", agy)
    _run(harness, _wire(harness, {"model": "test"}, (("X-Exec-Profile", profile),)))
    _error(harness, 403, "exec_profile_forbidden")
    harness.load.assert_not_called()
    harness.alias.assert_not_called()


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("agy", ["0", "1"])
@pytest.mark.parametrize("capability", ["agent_tools", "emulate_tools", "autonomy"])
def test_zc_capability_barrier_precedes_alias(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, enabled: str, agy: str, capability: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", agy)
    monkeypatch.setattr(fallback_http_hook, "is_alias_request", Mock(return_value=True))
    context = _wire(harness, {"model": "test", capability: "high" if capability == "autonomy" else True}, (("X-Review-Profile", "zero-canon"),))
    _run(harness, context)
    assert harness.handler._reject.call_args.args[:2] == (400, "zero_canon_capability_forbidden")
    harness.alias.assert_not_called()
    harness.load.assert_not_called()
    harness.handler._serve_resilient.assert_not_called()


@pytest.mark.parametrize("profile", ["ro", "coder", "direct-full"])
def test_elevated_alias_rejected_before_alias(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, profile: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    monkeypatch.setattr(fallback_http_hook, "is_alias_request", Mock(return_value=True))
    _run(harness, _wire(harness, {"model": "alias"}, (("X-Exec-Profile", profile),)))
    _error(harness, 400, "exec_profile_unsupported_by_backend")
    harness.alias.assert_not_called()


@pytest.mark.parametrize("protocol", [
    "passthrough", "agy", "muse", "qoder-acp", "opencode", "claude-p-bridge-http", "codex-legacy", "codex-v2-off",
])
def test_unsupported_transport_has_no_dispatch(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, protocol: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    adapter = harness.host.BACKENDS.get.return_value
    adapter._protocol = protocol
    if protocol == "passthrough":
        harness.host.BACKENDS.get.return_value = harness.host.PassthroughAdapter()
    elif protocol == "codex-v2-off":
        adapter._protocol, adapter.preflight_check = "codex-app-server-v2", lambda: False
    _run(harness, _wire(harness, {"model": "test"}, (("X-Exec-Profile", "ro"),)))
    _error(harness, 400, "exec_profile_unsupported_by_backend")


@pytest.mark.parametrize("selector", ["tools", "agent_tools", "emulate_tools"])
def test_client_tools_conflict(monkeypatch: pytest.MonkeyPatch, harness: Harness, selector: str) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    request = {"model": "test", selector: [{"type": "function"}] if selector == "tools" else True}
    _run(harness, _wire(harness, request, (("X-Exec-Profile", "ro"),)))
    _error(harness, 400, "exec_tools_conflict")


@pytest.mark.parametrize("protocol", ["codex-app-server-v2", "claude-stream-json"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fails", [False, True])
def test_authorized_native_serves_once_and_finally_releases(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, protocol: str, stream: bool, fails: bool,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    harness.host.BACKENDS.get.return_value._protocol = protocol
    leases: list[ExecTurnLease] = []

    def serve(_: object) -> None:
        plan, lease = harness.handler._exec_plan, harness.handler._exec_lease
        assert isinstance(plan, ExecPlan) and plan.capabilities is not None
        assert plan.capabilities.protocol == protocol
        assert isinstance(lease, ExecTurnLease)
        assert lease.phase == "POSSIBLE_EFFECT"
        leases.append(lease)
        if fails:
            raise EOFError("после возможного эффекта")

    target = harness.handler._serve_sse if stream else harness.handler._serve_json
    target.side_effect = serve
    context = _wire(harness, {"model": "test", "stream": stream}, (("X-Exec-Profile", "ro"),))
    if fails:
        with pytest.raises(EOFError):
            _run(harness, context)
    else:
        _run(harness, context)
    target.assert_called_once()
    harness.handler._serve_resilient.assert_not_called()
    assert leases[0].phase == ("UNKNOWN" if fails else "COMPLETED")
    assert not leases[0].can_replay
    assert harness.service.sessions.active_leases_snapshot() == ()
    assert harness.handler._exec_lease is None and harness.handler._exec_plan is None
    harness.spawn.assert_not_called()
    harness.write.assert_not_called()


@pytest.mark.parametrize("values", [("unknown",), ("standard",), ("RO",), (" ro",), ("ro ",), ("",), ("ro,coder",), ("ro", "ro")])
def test_invalid_header_is_stable_and_effect_free(harness: Harness, values: tuple[str, ...]) -> None:
    headers = tuple(("X-Exec-Profile", value) for value in values)
    _run(harness, _wire(harness, {"model": "test"}, headers))
    _error(harness, 400, "invalid_exec_profile")
    harness.load.assert_not_called()
    harness.alias.assert_not_called()


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("agy", ["0", "1"])
def test_zc_execution_header_always_forbidden(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, enabled: str, agy: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", agy)
    context = _wire(harness, {"model": "test"}, (
        ("X-Review-Profile", "zero-canon"), ("X-Exec-Profile", "ro"),
    ))
    _run(harness, context)
    assert harness.handler._reject.call_args.args[:2] == (400, "zero_canon_capability_forbidden")
    harness.alias.assert_not_called()
    harness.load.assert_not_called()
