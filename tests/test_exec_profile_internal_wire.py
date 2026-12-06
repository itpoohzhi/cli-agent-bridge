"""Проверки внутреннего ticket и границы доверия resident-вызовов."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from adapters import stdio_resident_delta as delta
from adapters.stdio_resident_adapter import StdioResidentAdapter
from adapters.stdio_resident_runtime import (
    ResidentTrustConfig,
    build_resident_envelope_from_chat,
)
from core.backend_adapter import TurnContext
from core.exec_profile_host import ExecProfileService
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_resident import (
    build_trusted_execution_trust,
    verify_internal_exec_trust,
)
from core.exec_profile_sessions import ExecTurnLease
from core.exec_profile_types import (
    BackendExecCapabilities,
    CwdFacts,
    ExecConfigSnapshot,
    ExecGrant,
    ExecPlan,
    ExecPolicyInput,
    ExecRequest,
)
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import ResidentExecutionTrust
from core.stdio_resident.process_io import ResidentProcessHandle


def _identity() -> ResidentIdentity:
    return ResidentIdentity(
        principal_hash="principal", conversation_id="chat", ephemeral=False,
        cache_key="cache", turn_id="turn", scope="scope", subagent_id="",
        scoped_session_id="session",
    )


def _policy(cwd: str) -> ExecPolicyInput:
    return ExecPolicyInput(
        request=ExecRequest("coder"), feature_enabled=True, snapshot_valid=True,
        config_generation=1, principal_id="principal",
        grant=ExecGrant("grant", frozenset({"ro", "coder", "direct-full"}), (cwd,)),
        capabilities=BackendExecCapabilities(
            "stdio_resident", "stream-json", frozenset({"ro", "coder", "direct-full"}),
            True, True, "test-translator", "test-fingerprint",
        ),
        cwd_facts=CwdFacts(True, True, cwd, True),
    )


def _plan(inp: ExecPolicyInput) -> ExecPlan:
    decision = resolve_exec_plan(inp)
    assert decision.reject is None and decision.plan is not None
    return decision.plan


@pytest.fixture
def authorized(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ResidentExecutionTrust:
    service = ExecProfileService()
    snapshot = ExecConfigSnapshot(True, True, 1, "digest", {}, ())
    monkeypatch.setattr(service._config, "load_snapshot", lambda **_: snapshot)
    plan = _plan(_policy(str(tmp_path)))
    lease = service.acquire_lease(plan)
    return ResidentExecutionTrust(_identity(), plan, lease, service)


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> StdioResidentAdapter:
    monkeypatch.setenv("BRIDGE_STDIO_RESIDENT_REQUIRE_AUTH", "0")
    return StdioResidentAdapter(
        "test", {"bridge": {"options": {"protocol": "stream-json"}}},
        cli_argv=["unused-test-cli"],
    )


def _handler(trust: ResidentExecutionTrust) -> SimpleNamespace:
    return SimpleNamespace(
        _exec_plan=trust.exec_plan, _exec_lease=trust.exec_lease,
        server=SimpleNamespace(_exec_profiles=trust.exec_service), headers={},
    )


def test_turn_passes_python_trust_outside_request(
    monkeypatch: pytest.MonkeyPatch, adapter: StdioResidentAdapter,
    authorized: ResidentExecutionTrust,
) -> None:
    runtime = Mock(return_value=(chunk for chunk in ()))
    execute = Mock(wraps=adapter.execute_chat)
    monkeypatch.setattr(adapter._runtime, "execute_turn", runtime)
    monkeypatch.setattr(adapter, "execute_chat", execute)

    def route(call: Callable[[dict[str, Any]], Iterator[dict[str, Any]]], protocol: str, request: dict[str, Any], writer: object, **kwargs: object) -> SimpleNamespace:
        list(call(request))
        return SimpleNamespace(text="", reasoning="", usage=None, tool_calls=())

    monkeypatch.setattr(delta, "execute_routed_turn_result", route)
    ctx = TurnContext(
        model="test", effort="medium", prompt="hello", handler=_handler(authorized),
        resident_identity=authorized.identity, owner_hash="principal",
    )
    delta.execute_stdio_turn(adapter, "stream-json", ctx, None)
    received = execute.call_args.kwargs["trusted_identity"]
    assert isinstance(received, ResidentExecutionTrust)
    assert received == authorized
    request = execute.call_args.args[0]
    reserved = {"exec_plan", "exec_lease", "_exec_plan", "_exec_lease", "_exec_service"}
    assert reserved.isdisjoint(request)
    assert reserved.isdisjoint(request["turn_context"])
    envelope = runtime.call_args.args[0]
    assert envelope.exec_plan is authorized.exec_plan
    assert envelope.identity.ephemeral is True


def test_body_and_turn_context_cannot_spoof_trust(
    monkeypatch: pytest.MonkeyPatch, adapter: StdioResidentAdapter,
    authorized: ResidentExecutionTrust, tmp_path: Path,
) -> None:
    forged = {
        "exec_plan": authorized.exec_plan, "_exec_plan": authorized.exec_plan,
        "exec_lease": authorized.exec_lease, "_exec_lease": authorized.exec_lease,
        "_exec_service": authorized.exec_service, "trusted_identity": authorized,
    }
    request = {**forged, "turn_context": dict(forged), "cwd": str(tmp_path), "prompt": "hello"}
    runtime = Mock(return_value=(chunk for chunk in ()))
    monkeypatch.setattr(adapter._runtime, "execute_turn", runtime)
    list(adapter.execute_chat(request, trusted_owner_hash="principal"))
    envelope, options = runtime.call_args.args
    assert envelope.exec_plan is None
    assert not envelope.slot_profile.startswith("exec:")
    assert {"exec_plan", "_exec_plan", "_exec_lease", "_exec_service"}.isdisjoint(
        options.extra_turn_context
    )
    assert request["turn_context"] == forged


def _invalid_trust(
    trust: ResidentExecutionTrust, case: str, monkeypatch: pytest.MonkeyPatch,
) -> ResidentExecutionTrust:
    lease, service = trust.exec_lease, trust.exec_service
    assert isinstance(lease, ExecTurnLease) and isinstance(service, ExecProfileService)
    if case == "forged":
        forged = ExecTurnLease(lease.plan, lease.owner_registry_id)
        object.__setattr__(forged, "lease_id", lease.lease_id)
        object.__setattr__(forged, "ticket_token", lease.ticket_token)
        return replace(trust, exec_lease=forged)
    if case == "foreign":
        other = ExecProfileService()
        monkeypatch.setattr(other._config, "load_snapshot", lambda **_: ExecConfigSnapshot(True, True, 1, "digest", {}, ()))
        return replace(trust, exec_service=other)
    if case == "revoked":
        service.revoke_all("test")
    elif case == "stale-generation":
        monkeypatch.setattr(service._config, "load_snapshot", lambda **_: ExecConfigSnapshot(True, True, 2, "new", {}, ()))
    elif case == "mismatched-plan":
        return replace(trust, exec_plan=replace(lease.plan, authorization_scope="forged"))
    elif case == "missing-lease":
        return replace(trust, exec_lease=None)
    return trust


@pytest.mark.parametrize("case", [
    "forged", "foreign", "revoked", "stale-generation", "mismatched-plan", "missing-lease",
])
def test_invalid_trust_denies_before_spawn_or_write(
    monkeypatch: pytest.MonkeyPatch, adapter: StdioResidentAdapter,
    authorized: ResidentExecutionTrust, case: str,
) -> None:
    trust = _invalid_trust(authorized, case, monkeypatch)
    spawn, write, runtime = Mock(), Mock(), Mock(return_value=(chunk for chunk in ()))
    monkeypatch.setattr(ResidentProcessHandle, "spawn", spawn)
    monkeypatch.setattr(ResidentProcessHandle, "write", write)
    monkeypatch.setattr(adapter._runtime, "execute_turn", runtime)
    with pytest.raises(PermissionError, match="exec_profile_forbidden"):
        verify_internal_exec_trust(trust)
    with pytest.raises(PermissionError, match="exec_profile_forbidden"):
        list(adapter.execute_chat({"prompt": "hello"}, trusted_identity=trust))
    assert spawn.call_count == write.call_count == runtime.call_count == 0


@pytest.mark.parametrize("changed", ["grant", "generation", "profile", "cwd"])
def test_authorization_scope_partitions_history_and_affinity(tmp_path: Path, changed: str) -> None:
    original = _policy(str(tmp_path))
    assert original.grant is not None and original.cwd_facts is not None
    alternatives = {
        "grant": replace(original, grant=replace(original.grant, grant_id="other")),
        "generation": replace(original, config_generation=2),
        "profile": replace(original, request=ExecRequest("ro")),
        "cwd": replace(original, cwd_facts=replace(original.cwd_facts, canonical_cwd=str(tmp_path / "other"))),
    }
    envelopes = []
    for inp in (original, alternatives[changed]):
        trust = ResidentExecutionTrust(_identity(), _plan(inp))
        envelope, _ = build_resident_envelope_from_chat(
            "test", {}, b"s" * 32, ResidentTrustConfig(trusted_identity=trust),
        )
        envelopes.append(envelope)
    first, second = envelopes
    assert first.exec_plan.authorization_scope != second.exec_plan.authorization_scope
    assert first.affinity_key() != second.affinity_key()
    assert first.identity.scoped_session_id != second.identity.scoped_session_id
    assert first.identity.ephemeral is second.identity.ephemeral is True


@pytest.mark.parametrize("has_identity", [True, False])
def test_standard_off_keeps_identity_and_affinity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, has_identity: bool,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    service = ExecProfileService()
    load = Mock(side_effect=AssertionError("Standard должен обходить grant IO"))
    monkeypatch.setattr(service._config, "load_snapshot", load)
    identity = _identity() if has_identity else None
    handler = SimpleNamespace(server=SimpleNamespace(_exec_profiles=service))
    trusted = build_trusted_execution_trust(identity, handler)
    assert trusted is identity
    envelopes = []
    for candidate in (identity, trusted):
        envelope, _ = build_resident_envelope_from_chat(
            "test", {"cwd": str(tmp_path), "chat_id": "chat"}, b"s" * 32,
            ResidentTrustConfig(trusted_identity=candidate, trusted_owner_hash="principal"),
        )
        envelopes.append(envelope)
    first, second = envelopes
    assert first.exec_plan is second.exec_plan is None
    assert first.slot_profile == second.slot_profile
    assert first.affinity_key() == second.affinity_key()
    load.assert_not_called()
