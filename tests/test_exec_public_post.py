"""Каркас тестов публичной границы POST для режимов legacy/early-reject/native/SERVER_LOOP."""

from __future__ import annotations

from dataclasses import dataclass

from core.exec_profile_http import build_exec_request
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_types import (
    ALLOWED_EXEC_PROFILES,
    BackendExecCapabilities,
    CwdFacts,
    ExecGrant,
    ExecPolicyInput,
)


@dataclass(frozen=True, slots=True)
class _Case:
    headers: dict[str, str]
    autonomy: str | None = None
    review_zc: bool = False


def _policy_input(
    case: _Case,
    *,
    grant: ExecGrant | None,
    caps: BackendExecCapabilities | None,
    cwd: CwdFacts | None = None,
) -> ExecPolicyInput:
    body: dict[str, object] = {}
    if case.autonomy is not None:
        body["autonomy"] = case.autonomy
    req = build_exec_request(case.headers, body, review_profile_zc=case.review_zc)
    return ExecPolicyInput(
        request=req,
        feature_enabled=True,
        snapshot_valid=True,
        config_generation=1,
        principal_id="p-test" if grant is not None else None,
        grant=grant,
        capabilities=caps,
        cwd_facts=cwd,
    )


def test_legacy_request_without_exec_header_bypasses_server_loop() -> None:
    """Запрос без X-Exec-Profile остаётся в legacy-режиме без лишних проверок."""
    decision = resolve_exec_plan(_policy_input(_Case(headers={}), grant=None, caps=None))
    assert decision.allowed
    assert decision.plan is not None
    assert decision.plan.execution_mode == "legacy"


def test_server_loop_caps_admit_coder_when_grant_and_cwd_valid() -> None:
    """При поддержке server-loop, grant и валидном cwd формируется server ExecPlan."""
    grant = ExecGrant(grant_id="g1", allowed_profiles=ALLOWED_EXEC_PROFILES, allowed_cwd_roots=("/work",))
    caps = BackendExecCapabilities(
        adapter_kind="stdio_resident",
        protocol="agy-stream-json",
        supported_profiles=ALLOWED_EXEC_PROFILES,
        supports_server_native=True,
        supports_client_tools=True,
        translator_id="exec-server-loop",
        capability_fingerprint="server-loop:test",
    )
    cwd = CwdFacts(provided=True, valid=True, canonical_cwd="/work/repo", inside_allowed_roots=True)
    decision = resolve_exec_plan(
        _policy_input(_Case(headers={"X-Exec-Profile": "coder"}), grant=grant, caps=caps, cwd=cwd)
    )
    assert decision.allowed
    assert decision.plan is not None
    assert decision.plan.execution_mode == "server"
    assert decision.plan.effective_profile == "coder"
    assert decision.plan.requires_cwd_lock is True
