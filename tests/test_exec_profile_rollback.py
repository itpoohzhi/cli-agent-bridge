"""Отзыв execution-разрешений, закрытый отказ и сохранение Standard/Zero-Canon."""

from __future__ import annotations

# pyright: reportAny=false, reportPrivateUsage=false

import io
import json
import logging
import re
from dataclasses import dataclass
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from core import exec_profile_config, fallback_http_hook
from core.exec_profile_capabilities import lookup_backend_capabilities
from core.exec_profile_config import ExecProfileConfigStore, hash_bearer_key
from core.exec_profile_host import ExecProfileService, is_request_authorized
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_types import CwdFacts, ExecPlan, ExecPolicyInput, ExecRequest
from core.http_post_context import PostRequestContext
from core.http_post_ingress import read_post_request
from core.stdio_resident import runtime_wire
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_io import TIMEOUT, ResidentProcessHandle
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import ResidentCancelledError, ResidentTurnOptions, _TurnState

TOKEN = "ROLLBACK-PRIVATE-BEARER-SENTINEL"


@dataclass(frozen=True, slots=True)
class OperatorConfig:
    path: Path
    service: ExecProfileService
    spawn: Mock
    write: Mock


@pytest.fixture
def operator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> OperatorConfig:
    path = tmp_path / "operator.json"
    _ = path.write_text(json.dumps({"schema_version": "1.0", "grants": {
        hash_bearer_key(TOKEN): {"grant_id": "operator", "allowed_profiles": ["coder"],
                                 "allowed_cwd_roots": ["/project"]},
    }}))
    path.chmod(0o600)
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_PATH", str(path))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic.json"))
    service = ExecProfileService(ExecProfileConfigStore(trusted_parent_check=False))
    spawn, write = Mock(), Mock()
    monkeypatch.setattr(ResidentProcessHandle, "spawn", spawn)
    monkeypatch.setattr(ResidentProcessHandle, "write", write)
    monkeypatch.setattr(fallback_http_hook, "dispatch", Mock(return_value=False))
    return OperatorConfig(path, service, spawn, write)


def _plan(service: ExecProfileService) -> ExecPlan:
    snap, principal, grant = service.resolve_principal_grant(TOKEN)
    decision = resolve_exec_plan(ExecPolicyInput(
        request=ExecRequest("coder", requested_cwd="/project"),
        feature_enabled=snap.enabled, snapshot_valid=snap.valid,
        config_generation=snap.generation, principal_id=principal, grant=grant,
        capabilities=lookup_backend_capabilities("stdio_resident", "codex-app-server-v2"),
        cwd_facts=CwdFacts(True, True, "/project", True),
    ))
    assert decision.reject is None and decision.plan is not None
    return decision.plan


class _LegacyKeys:
    def is_valid(self, token: str) -> bool:
        return token == "old-standard-key"


def _legacy_auth(handler: BaseHTTPRequestHandler) -> bool:
    return is_request_authorized(handler, _LegacyKeys(), lambda _: "old-standard-key")


def _context(operator: OperatorConfig, profile: str) -> PostRequestContext:
    handler, host = Mock(), Mock()
    handler.path = "/v1/chat/completions"
    handler.server = SimpleNamespace(_exec_profiles=operator.service)
    handler._delivery_reserved, handler._trace = 0, None
    handler.headers = HTTPMessage()
    if profile == "elevated":
        handler.headers["X-Exec-Profile"] = "coder"
    if profile == "zc":
        handler.headers["X-Review-Profile"] = "zero-canon"
    handler.headers["Authorization"] = "Bearer old-standard-key"
    host.FLEET = {"image_limits": {"max_body_bytes": 100000}}
    host._budget, host.REQUEST_ATTRIBUTION_ENABLED = None, False
    host._PROVIDER_CHAT_RE = re.compile(r"^/([^/]+)/v1/chat/completions$")
    host.PROVIDER_SCOPES = {}
    host._trace_headers = None
    host._auth_ok = _legacy_auth
    context = PostRequestContext(handler, host)
    return context


def _ingress(context: PostRequestContext, body: dict[str, object]) -> bool:
    raw = json.dumps(body).encode()
    context.handler.headers["Content-Length"] = str(len(raw))
    context.handler.rfile = io.BytesIO(raw)
    return read_post_request(context)


def _denied_without_effect(operator: OperatorConfig) -> None:
    context = _context(operator, "elevated")
    assert not _ingress(context, {"model": "test"})
    args = cast(Mock, context.handler._send).call_args.args
    assert args[0] == 403
    assert TOKEN not in repr(args) and hash_bearer_key(TOKEN) not in repr(args)
    assert args[1]["error"]["type"] == args[1]["error"]["code"] == "exec_profile_forbidden"
    operator.spawn.assert_not_called()
    operator.write.assert_not_called()


def test_off_revokes_active_lease_and_denies_without_grant_io(
    monkeypatch: pytest.MonkeyPatch, operator: OperatorConfig,
) -> None:
    lease = operator.service.acquire_lease(_plan(operator.service))
    assert operator.service.revalidate_lease(lease)
    assert lease.mark_possible_effect()
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    read = Mock(side_effect=AssertionError("OFF не читает grant"))
    monkeypatch.setattr(exec_profile_config, "_read_config", read)
    _denied_without_effect(operator)
    snapshot = operator.service.load_snapshot()
    assert not snapshot.enabled and lease.cancelled and lease.revoked
    assert not operator.service.revalidate_lease(lease)
    assert not lease.can_replay
    read.assert_not_called()


@pytest.mark.parametrize("damage", ["malformed", "missing", "symlink", "replaced"])
def test_invalid_or_replaced_config_revokes_without_last_known_good(
    operator: OperatorConfig, damage: str,
) -> None:
    service = operator.service
    lease = service.acquire_lease(_plan(service))
    if damage == "malformed":
        _ = operator.path.write_text("{")
    elif damage == "missing":
        operator.path.unlink()
    elif damage == "symlink":
        target = operator.path.with_suffix(".real")
        _ = operator.path.rename(target)
        operator.path.symlink_to(target)
    else:
        replacement = operator.path.with_suffix(".new")
        _ = replacement.write_text('{"schema_version":"1.0","grants":{}}')
        replacement.chmod(0o600)
        _ = replacement.replace(operator.path)
    _denied_or_ungranted(operator, damage)
    assert not service.revalidate_lease(lease)
    assert lease.revoked and lease.cancelled
    for profile in ("standard", "zc"):
        context = _context(operator, profile)
        assert _ingress(context, {"model": "test", "messages": [{"role": "user", "content": "ok"}]})
    operator.spawn.assert_not_called()
    operator.write.assert_not_called()


def _denied_or_ungranted(operator: OperatorConfig, damage: str) -> None:
    if damage != "replaced":
        _denied_without_effect(operator)
        assert not operator.service.load_snapshot().valid
    snapshot, principal, grant = operator.service.resolve_principal_grant(TOKEN)
    decision = resolve_exec_plan(ExecPolicyInput(
        ExecRequest("coder"), snapshot.enabled, snapshot.valid, snapshot.generation,
        principal, grant, lookup_backend_capabilities("stdio_resident", "codex-app-server-v2"), None,
    ))
    assert decision.reject is not None
    assert (decision.reject.http_status, decision.reject.code) == (403, "exec_profile_forbidden")
    assert grant is None and not snapshot.grants


@pytest.mark.parametrize("agy", ["0", "1"])
@pytest.mark.parametrize("capability", ["agent_tools", "emulate_tools", "autonomy"])
def test_off_keeps_unconditional_zc_barrier_and_cwd_stripping(
    monkeypatch: pytest.MonkeyPatch, operator: OperatorConfig, capability: str, agy: str,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", agy)
    context = _context(operator, "zc")
    assert not _ingress(context, {"model": "test", capability: "high" if capability == "autonomy" else True})
    assert cast(Mock, context.handler._reject).call_args.args[:2] == (400, "zero_canon_capability_forbidden")
    safe = _context(operator, "zc")
    body: dict[str, object] = {"model": "test", "extra_body": {"cwd": "/secret", "temperature": 0}}
    assert _ingress(safe, body)
    assert safe.request["extra_body"] == {"temperature": 0}
    assert json.loads(safe.raw)["extra_body"] == {"temperature": 0}
    assert safe.handler._parsed_req == safe.request
    assert body["extra_body"] == {"cwd": "/secret", "temperature": 0}
    operator.spawn.assert_not_called()
    operator.write.assert_not_called()


@pytest.mark.parametrize("outcome", ["chunk", "poll"])
def test_off_interrupts_wire_on_next_read_without_replay(
    monkeypatch: pytest.MonkeyPatch, operator: OperatorConfig, outcome: str,
) -> None:
    lease = operator.service.acquire_lease(_plan(operator.service))
    assert lease.mark_possible_effect()
    driver = SimpleNamespace(decode_line=Mock(return_value=DecodedChunk(reasoning="native")),
                             is_terminal=Mock(return_value=False))
    handle = SimpleNamespace(is_alive=lambda: True, write=Mock())

    reads = [0]

    def read(_: object, timeout_s: float) -> tuple[str, object]:
        del timeout_s
        reads[0] += 1
        if reads[0] == 1:
            return "line", "native"
        monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
        return (TIMEOUT, None) if outcome == "poll" else ("line", "native")

    monkeypatch.setattr(runtime_wire, "_read_next", read)
    stream = runtime_wire._stream_plain(driver, handle, {
        "_exec_lease": lease, "_exec_service": operator.service,
    }, 30.0)
    assert next(stream).reasoning == "native"
    with pytest.raises(ResidentCancelledError, match="^exec_lease_revoked$"):
        _ = next(stream)
    assert reads[0] == 2
    assert lease.revoked and not lease.can_replay
    handle.write.assert_not_called()
    operator.spawn.assert_not_called()


def test_runtime_revocation_tears_down_and_marks_unknown(
    monkeypatch: pytest.MonkeyPatch, operator: OperatorConfig,
) -> None:
    lease = operator.service.acquire_lease(_plan(operator.service))
    assert lease.mark_possible_effect()
    pool = Mock()
    runtime = ResidentBridgeRuntime(pool, Mock(), StdioPoolConfig())
    state = _TurnState(SimpleNamespace(), ResidentTurnOptions(
        argv_builder=lambda: [], extra_turn_context={"_exec_lease": lease},
    ), "session", SimpleNamespace(slot_id="slot", lease_id="slot-lease",
                                  handle=Mock(generation=1)), SimpleNamespace(), True, dispatched=True)
    monkeypatch.setattr(runtime, "_driver_chunks", Mock(return_value=iter([DecodedChunk(reasoning="late")])))
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    _ = operator.service.load_snapshot()
    with pytest.raises(ResidentCancelledError, match="^exec_lease_revoked$"):
        _ = list(runtime._stream_and_commit_turn(state))
    assert lease.phase == "UNKNOWN" and not lease.can_replay
    pool.release.assert_called_once_with("slot", cancel=True, lease_id="slot-lease")
    pool.close_if_idle.assert_called_once_with("slot", 1)


def test_restart_drops_ram_leases_preserves_hash_grant_and_redacts_secrets(
    operator: OperatorConfig, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    plan = _plan(operator.service)
    old = operator.service.acquire_lease(plan)
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    _ = operator.service.load_snapshot()
    assert old.revoked
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    restarted = ExecProfileService(ExecProfileConfigStore(trusted_parent_check=False))
    assert restarted.sessions.active_leases_snapshot() == ()
    assert not restarted.revalidate_lease(old)
    allowed, principal, grant = restarted.authenticate_grant_key(TOKEN, "/v1/chat/completions")
    assert allowed and principal == "grant:operator" and grant is not None
    new_plan = _plan(restarted)
    fresh = restarted.acquire_lease(new_plan)
    assert fresh.lease_id != old.lease_id and restarted.revalidate_lease(fresh)
    snapshot = restarted.load_snapshot()
    assert hash_bearer_key(TOKEN) in operator.path.read_text()
    for rendered in (repr(snapshot), repr(plan), repr(new_plan), caplog.text):
        assert TOKEN not in rendered and hash_bearer_key(TOKEN) not in rendered
    context = _context(operator, "elevated")
    assert _ingress(context, {"model": "test"})
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    _denied_without_effect(operator)
    assert TOKEN not in repr(cast(Mock, context.handler).mock_calls)
    restarted.release_lease(fresh)
    operator.service.release_lease(old)
    assert TOKEN not in caplog.text and hash_bearer_key(TOKEN) not in caplog.text
