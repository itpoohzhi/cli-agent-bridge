"""Независимые границы bearer, операторского grant и клиентских подделок."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

import hashlib
from dataclasses import replace
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core import http_post_dispatch as dispatch
from core.exec_profile_dispatch import apply_exec_plan_to_ctx, bind_managed_execution
from core.exec_profile_host import is_request_authorized
from core.exec_profile_http import build_exec_request
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_types import ExecConfigSnapshot, ExecPolicyInput
from core.http_post_ingress import begin_post
from tests.test_exec_profile_http import (
    Harness,
    _error,
    _route,
    _run,
    _wire,
    harness as harness,  # noqa: F401
)
from tests.test_exec_profile_internal_wire import _policy
from tests.test_exec_profile_sessions import plan


def _is_master_key(token: str) -> bool:
    return token == "MASTER-ONLY"


def _auth(h: Harness, token: str, path: str) -> bool:
    h.handler.path = path
    cache = Mock()
    cache.is_valid.side_effect = _is_master_key
    return is_request_authorized(h.handler, cache, lambda _: token)


@pytest.mark.parametrize(
    "path",
    [
        "/v1/chat/completions",
        "/chat/completions",
        "/v1/providers/provider/v1/chat/completions",
    ],
)
@pytest.mark.parametrize("enabled", ["0", "1"])
def test_grant_key_auth_is_chat_scoped(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    path: str,
    enabled: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    assert _auth(harness, "TOKEN-SENTINEL", path) is (enabled == "1")


@pytest.mark.parametrize(
    "path",
    [
        "/v1/models",
        "/v1/turns/123/cancel",
        "/v1/quarantine",
        "/health",
    ],
)
@pytest.mark.parametrize("enabled", ["0", "1"])
def test_grant_key_cannot_authorize_management(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    path: str,
    enabled: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    assert not _auth(harness, "TOKEN-SENTINEL", path)


def test_master_key_needs_independent_grant(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    assert _auth(harness, "MASTER-ONLY", "/v1/chat/completions")
    harness.host._extract_auth_token.return_value = "MASTER-ONLY"
    _run(harness, _wire(harness, {"model": "test"}))
    harness.handler._serve_resilient.assert_called_once()
    harness.handler._serve_json.reset_mock()
    harness.handler._serve_resilient.reset_mock()
    _run(harness, _wire(harness, {"model": "test"}, (("X-Exec-Profile", "ro"),)))
    _error(harness, 403, "exec_profile_forbidden")


def test_hash_is_not_a_bearer(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    digest = hashlib.sha256(b"TOKEN-SENTINEL").hexdigest()
    assert not _auth(harness, digest, "/v1/chat/completions")
    harness.host._auth_ok.return_value = False
    _ = _wire(harness, {"model": "test"}, (("Authorization", f"Bearer {digest}"),))
    harness.handler.client_address = ("127.0.0.1", 12345)
    harness.host._LOOPBACK_PEERS = ()
    assert begin_post(harness.handler, harness.host) is None
    harness.handler._send.assert_called_once()
    assert harness.handler._send.call_args.args[0] == HTTPStatus.UNAUTHORIZED


@pytest.mark.parametrize(
    "field",
    [
        "exec_plan",
        "_exec_plan",
        "_exec_lease",
        "_exec_ticket",
        "authorization_scope",
        "grant_map",
    ],
)
def test_elevated_body_cannot_supply_trust(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    field: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    request = {"model": "test", field: {"trusted": True}}
    _run(harness, _wire(harness, request, (("X-Exec-Profile", "ro"),)))
    harness.handler._send.assert_called_once()
    _error(harness, 400, "invalid_exec_profile")
    assert harness.service.sessions.active_leases_snapshot() == ()


@pytest.mark.parametrize(
    "field",
    [
        "exec_plan",
        "_exec_plan",
        "_exec_lease",
        "_exec_ticket",
        "authorization_scope",
        "grant_map",
    ],
)
def test_standard_body_never_becomes_internal_ticket(harness: Harness, field: str) -> None:
    _run(harness, _wire(harness, {"model": "test", field: {"trusted": True}}))
    assert harness.handler._exec_plan is harness.handler._exec_lease is None
    assert harness.service.sessions.active_leases_snapshot() == ()
    harness.load.assert_not_called()
    harness.handler._serve_resilient.assert_called_once()


@pytest.mark.parametrize("role", ["worker-1", "reviewer-1", "judge-1"])
def test_role_and_high_autonomy_cannot_create_grant(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    role: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    harness.host._extract_auth_token.return_value = "MASTER-ONLY"
    _run(
        harness,
        _wire(
            harness,
            {"model": "test", "autonomy": "high"},
            (
                ("X-Exec-Profile", "coder"),
                ("X-Subagent-Id", role),
            ),
        ),
    )
    _error(harness, 403, "exec_profile_forbidden")


@pytest.mark.parametrize(
    "profile,autonomy,role,expected",
    [
        ("ro", "high", "worker-1", "FORBIDDEN"),
        ("coder", "off", "worker-1", "ro"),
        ("coder", "high", "reviewer-1", "FORBIDDEN"),
        ("coder", "high", "judge-1", "FORBIDDEN"),
        ("coder", "medium", "answer-review-1", "ro"),
        ("coder", "medium", "panel-judge-k1", "ro"),
        ("coder", "medium", "brief-review-1", "ro"),
    ],
)
def test_request_facts_only_narrow_profile(
    profile: str,
    autonomy: str,
    role: str,
    expected: str,
) -> None:
    request = build_exec_request(
        {"X-Exec-Profile": profile, "X-Subagent-Id": role},
        {"autonomy": autonomy},
        review_profile_zc=False,
    )
    decision = resolve_exec_plan(replace(_policy("/project"), request=request))
    if expected == "FORBIDDEN":
        # Безусловный запрет autonomy="high" даже при наличии coder-гранта (OPEN-06).
        assert decision.plan is None and decision.reject is not None
        assert decision.reject.http_status == HTTPStatus.FORBIDDEN
        assert decision.reject.code == "exec_profile_forbidden"
        return
    assert decision.reject is None and decision.plan is not None
    assert decision.plan.requested_profile == profile
    assert decision.plan.effective_profile == expected


def test_secrets_absent_from_public_state_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    token = "W3C-UNIQUE-BEARER-0c1ecbe9"
    digest = hashlib.sha256(token.encode()).hexdigest()
    original: ExecConfigSnapshot = harness.load.return_value
    snapshot = replace(original, grants={digest: next(iter(original.grants.values()))})
    harness.load.return_value = snapshot
    harness.host._extract_auth_token.return_value = token
    captured: list[str] = []

    def serve(_: Any) -> None:
        captured.extend((repr(harness.handler._exec_plan), repr(harness.handler._exec_lease)))
        captured.append(repr(harness.service.sessions.active_leases_snapshot()))

    harness.handler._serve_json.side_effect = serve
    _run(harness, _wire(harness, {"model": "test"}, (("X-Exec-Profile", "ro"),)))
    expected_entries = 3
    assert len(captured) == expected_entries
    harness.host._extract_auth_token.return_value = digest
    _run(harness, _wire(harness, {"model": "test"}, (("X-Exec-Profile", "ro"),)))
    output = "".join(captured) + repr(snapshot) + repr(harness.handler._send.call_args) + caplog.text
    assert token not in output and digest not in output


def test_undergrant_cannot_be_promoted_by_autonomy() -> None:
    inp: ExecPolicyInput = _policy("/project")
    assert inp.grant is not None
    request = build_exec_request({"X-Exec-Profile": "coder"}, {"autonomy": "high"}, review_profile_zc=False)
    grant = replace(inp.grant, allowed_profiles=frozenset({"ro"}))
    decision = resolve_exec_plan(replace(inp, request=request, grant=grant))
    assert decision.plan is None and decision.reject is not None
    assert decision.reject.http_status == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize("headers", [(), (("X-Review-Profile", "Zero-Canon"),), (("X-Subagent-Id", "judge"),)])
@pytest.mark.parametrize("enabled", ["0", "1"])
def test_unscoped_request_cannot_attach_managed_exec(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, headers: tuple[tuple[str, str], ...], enabled: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    managed = SimpleNamespace(exec_authorization_scope="v1:active", turn_id="managed-turn", is_active=True)
    harness.host._is_detached_enabled.return_value = True
    harness.host.TURN_MANAGER.create_or_attach_turn.return_value = managed, True
    monkeypatch.setattr(dispatch, "_native_parameters", Mock(return_value={
        "cwd": "", "images": [], "requested_turn_id": "managed-turn", "resume_turn_id": "", "emulate_tools": False,
    }))
    _run(harness, _wire(harness, {"model": "test"}, headers))
    _error(harness, 403, "exec_profile_forbidden")
    harness.host.TURN_MANAGER.create_or_attach_turn.assert_called_once()
    assert managed.exec_authorization_scope == "v1:active"
    harness.load.assert_not_called()


@pytest.mark.parametrize("existing,scope,attached,allowed", [
    ("v1:active", "v1:other", True, False), ("v1:active", "v1:active", True, True),
    (None, "v1:active", True, False), (None, None, True, True), ("", None, True, True),
    (None, "v1:new", False, True), (None, None, False, True),
])
def test_managed_attach_scope_is_symmetric(
    harness: Harness, existing: str | None, scope: str | None, attached: bool, allowed: bool,
) -> None:
    route = _route(_wire(harness, {"model": "test"}))
    managed = SimpleNamespace(exec_authorization_scope=existing)
    ctx = {"managed_turn": managed, "attached_existing": attached, "exec_authorization_scope": scope}
    assert bind_managed_execution(route, ctx) is allowed
    assert managed.exec_authorization_scope == (scope if not attached and scope else existing)
    if not allowed:
        _error(harness, 403, "exec_profile_forbidden")
    else:
        harness.handler._send.assert_not_called()


@pytest.mark.parametrize("field", ["requested_turn_id", "resume_turn_id"])
@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize("registered", [False, True])
def test_unscoped_attach_checks_active_lease(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, field: str, enabled: str, registered: bool,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", enabled)
    lease = harness.service.sessions.acquire(plan())
    route = _route(_wire(harness, {"model": "test"}))
    try:
        assert apply_exec_plan_to_ctx(route, {field: lease.lease_id if registered else "ordinary-turn"}, None) is not registered
        if registered:
            _error(harness, 403, "exec_profile_forbidden")
        else:
            harness.handler._send.assert_not_called()
        harness.load.assert_not_called()
    finally:
        harness.service.release_lease(lease)
