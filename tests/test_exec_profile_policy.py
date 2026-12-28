"""Проверки чистой политики и точных возможностей транспорта без CLI и IO."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

from core.exec_profile_capabilities import (
    list_registered_translators,
    lookup_backend_capabilities,
    resolve_route_capabilities,
)
from core.exec_profile_policy import build_authorization_scope, resolve_exec_plan
from core.exec_profile_types import (
    ALLOWED_EXEC_PROFILES,
    CwdFacts,
    ExecDecision,
    ExecGrant,
    ExecPolicyInput,
    ExecRequest,
    parse_exec_profile_header,
)
from core.zc_tools_request_policy import read_tools_facts


def _input(profile: str | None = "coder") -> ExecPolicyInput:
    return ExecPolicyInput(
        request=ExecRequest(profile),
        feature_enabled=True,
        snapshot_valid=True,
        config_generation=1,
        principal_id="principal-a",
        grant=ExecGrant("grant-a", ALLOWED_EXEC_PROFILES, ("/repo",)),
        capabilities=lookup_backend_capabilities("stdio_resident", "codex-app-server-v2"),
        cwd_facts=CwdFacts(True, True, "/repo", True),
    )


def _reject(decision: ExecDecision, code: str, status: int = 400) -> None:
    assert not decision.allowed and decision.plan is None
    assert decision.reject is not None
    assert (decision.reject.http_status, decision.reject.code) == (status, code)


@pytest.mark.parametrize("profile", ("ro", "coder", "direct-full", None))
def test_header_valid_and_absent(profile: str | None) -> None:
    assert parse_exec_profile_header(() if profile is None else (profile,)) == (profile, False)


@pytest.mark.parametrize(
    "raw",
    (("ro", "ro"), ("ro", "coder"), ("standard",), ("",), (" ",), (" coder",), ("coder ",), ("coder\n",), ("ro,coder",), ("CODER",), ("unknown",)),
)
def test_invalid_headers_reject(raw: tuple[str, ...]) -> None:
    profile, invalid = parse_exec_profile_header(raw)
    assert (profile, invalid) == (None, True)
    inp = replace(_input(), request=ExecRequest(profile, raw, invalid))
    _reject(resolve_exec_plan(inp), "invalid_exec_profile")


@pytest.mark.parametrize("raw", (("ro",), ("coder",), ("direct-full",), ("",), ("CODER",), ("ro", "ro")))
def test_zero_canon_rejects_any_execution_header(raw: tuple[str, ...]) -> None:
    profile, invalid = parse_exec_profile_header(raw)
    request = ExecRequest(profile, raw, invalid, review_profile_zc=True)
    _reject(resolve_exec_plan(replace(_input(), request=request)), "zero_canon_capability_forbidden")


@pytest.mark.parametrize("enabled", (False, True))
def test_standard_and_zero_canon_do_not_need_grants(enabled: bool) -> None:
    inp = replace(_input(None), feature_enabled=enabled, snapshot_valid=False, grant=None, capabilities=None)
    standard = resolve_exec_plan(inp)
    assert standard.allowed and standard.plan is not None
    assert standard.plan.execution_mode == "legacy"
    assert standard.plan.authorization_scope == "" and standard.plan.allow_warm_reuse
    zc = resolve_exec_plan(replace(inp, request=ExecRequest(None, review_profile_zc=True)))
    assert zc.allowed and zc.plan is not None
    assert zc.plan.execution_mode == "toolless"


@pytest.mark.parametrize("case", ("off", "invalid", "no-grant", "undergrant", "no-principal"))
def test_authorization_denies(case: str) -> None:
    inp = _input()
    variants = {
        "off": replace(inp, feature_enabled=False),
        "invalid": replace(inp, snapshot_valid=False),
        "no-grant": replace(inp, grant=None),
        "undergrant": replace(inp, grant=ExecGrant("ro-only", frozenset({"ro"}))),
        "no-principal": replace(inp, principal_id=None),
    }
    _reject(resolve_exec_plan(variants[case]), "exec_profile_forbidden", 403)


@pytest.mark.parametrize("profile", ("coder", "direct-full"))
@pytest.mark.parametrize("readonly", (False, True))
def test_narrowing(profile: str, readonly: bool) -> None:
    request = ExecRequest(profile, autonomy=None if readonly else "off", subagent_readonly=readonly)
    decision = resolve_exec_plan(replace(_input(profile), request=request))
    assert decision.allowed and decision.plan is not None
    assert decision.plan.effective_profile == "ro"
    assert not decision.plan.requires_cwd_lock and not decision.plan.allow_warm_reuse


@pytest.mark.parametrize("autonomy", (None, "low", "medium", "high"))
def test_untrusted_hints_cannot_raise_ro(autonomy: str | None) -> None:
    request = ExecRequest("ro", autonomy=autonomy, subagent_id="unknown-admin")
    decision = resolve_exec_plan(replace(_input("ro"), request=request))
    if autonomy == "high":
        # Безусловный запрет autonomy="high" даже при ro-гранте (OPEN-06).
        _reject(decision, "exec_profile_forbidden", 403)
        return
    assert decision.allowed and decision.plan is not None
    assert decision.plan.effective_profile == "ro"


@pytest.mark.parametrize("profile", ("ro", "coder", "direct-full"))
def test_client_tools_conflict(profile: str) -> None:
    inp = replace(_input(profile), request=ExecRequest(profile, has_client_tools=True))
    _reject(resolve_exec_plan(inp), "exec_tools_conflict")


@pytest.mark.parametrize(
    "protocol,fingerprint",
    (
        ("codex-app-server-v2", "codex-v2:ro,coder,direct-full"),
        ("claude-stream-json", "claude-stream-json:ro,coder,direct-full"),
    ),
)
@pytest.mark.parametrize("profile", ("ro", "coder", "direct-full"))
def test_supported_profiles(protocol: str, fingerprint: str, profile: str) -> None:
    caps = lookup_backend_capabilities("stdio_resident", protocol)
    assert caps is not None and caps.supported_profiles == ALLOWED_EXEC_PROFILES
    assert caps.supports_server_native and caps.supports_client_tools
    assert caps.translator_id == protocol and caps.capability_fingerprint == fingerprint
    decision = resolve_exec_plan(replace(_input(profile), capabilities=caps))
    assert decision.allowed and decision.plan is not None
    assert decision.plan.execution_mode == "server"
    assert not decision.plan.allow_warm_reuse
    assert decision.plan.requires_cwd_lock == (profile != "ro")
    with pytest.raises(FrozenInstanceError):
        setattr(caps, "translator_id", "forged")


@pytest.mark.parametrize(
    "kind,protocol",
    (
        *(("stdio_resident", p) for p in ("codex-legacy", "claude-p-bridge-http", "agy", "muse", "qoder-acp", "opencode")),
        *(
            (k, p)
            for k in ("http_upstream", "openai_compat")
            for p in ("http_upstream", "openai_compat", "neuralwatt", "dashscope", "gigachat_gopro", "gigachat_gopro_openai", "cloudru", "opencode-go")
        ),
    ),
)
def test_unsupported_descriptors(kind: str, protocol: str) -> None:
    caps = lookup_backend_capabilities(kind, protocol)
    assert caps is not None and not caps.supports_server_native
    assert caps.supported_profiles == frozenset()
    assert caps.supports_client_tools and caps.translator_id is None
    _reject(resolve_exec_plan(replace(_input(), capabilities=caps)), "exec_profile_unsupported_by_backend")


@pytest.mark.parametrize(
    "kind,protocol",
    (
        ("codex", "codex-app-server-v2"),
        ("http_upstream", "codex-app-server-v2"),
        ("stdio_resident", "codex-app-server-v3"),
        ("stdio_resident", "CLAUDE-STREAM-JSON"),
        ("unknown", "unknown"),
    ),
)
def test_unknown_pairs_never_infer_capabilities(kind: str, protocol: str) -> None:
    assert lookup_backend_capabilities(kind, protocol) is None
    assert resolve_route_capabilities(kind, protocol) is None
    _reject(resolve_exec_plan(replace(_input(), capabilities=None)), "exec_profile_unsupported_by_backend")


def test_route_flag_and_translator_registry() -> None:
    assert list_registered_translators() == frozenset({"codex-app-server-v2", "claude-stream-json"})
    caps = resolve_route_capabilities("stdio_resident", "codex-app-server-v2", stdio_v2_enabled=False)
    assert caps is not None and not caps.supports_server_native
    assert caps.translator_id is None and not caps.supported_profiles
    _reject(resolve_exec_plan(replace(_input(), capabilities=caps)), "exec_profile_unsupported_by_backend")
    for protocol in list_registered_translators():
        assert resolve_route_capabilities("stdio_resident", protocol) == lookup_backend_capabilities("stdio_resident", protocol)
    assert resolve_route_capabilities("stdio_resident", "claude-stream-json", stdio_v2_enabled=False) == lookup_backend_capabilities(
        "stdio_resident", "claude-stream-json"
    )


@pytest.mark.parametrize(
    "facts,code",
    (
        (None, "exec_cwd_required"),
        (CwdFacts(False, True, "/neutral"), "exec_cwd_required"),
        (CwdFacts(True, True, "/secret", True, True), "sensitive_cwd"),
        (CwdFacts(True, True, "/outside", False), "cwd_outside_roots"),
        (CwdFacts(True, False, error_code="cwd_outside_roots"), "cwd_outside_roots"),
        (CwdFacts(True, False), "invalid_exec_cwd"),
        (CwdFacts(True, True, "", True), "invalid_exec_cwd"),
    ),
)
def test_cwd_rejections(facts: CwdFacts | None, code: str) -> None:
    _reject(resolve_exec_plan(replace(_input(), cwd_facts=facts)), code)


def test_direct_full_needs_no_allowed_roots_and_ro_can_use_neutral_cwd() -> None:
    for profile in ("direct-full", "ro"):
        inp = replace(_input(profile), grant=ExecGrant("grant", ALLOWED_EXEC_PROFILES))
        inp = replace(inp, cwd_facts=CwdFacts(False, True, "/neutral"))
        decision = resolve_exec_plan(inp)
        assert decision.allowed and decision.plan is not None
        assert decision.plan.canonical_cwd == "/neutral"


@pytest.mark.parametrize("roots", (("/repo",), ()))
def test_direct_full_enforces_explicit_allowed_roots(roots: tuple[str, ...]) -> None:
    inp = replace(_input("direct-full"), grant=ExecGrant("grant", ALLOWED_EXEC_PROFILES, roots), cwd_facts=CwdFacts(True, True, "/outside", False))
    decision = resolve_exec_plan(inp)
    if roots:
        _reject(decision, "cwd_outside_roots", 400)
    else:
        assert decision.allowed and decision.plan is not None
        assert decision.plan.canonical_cwd == "/outside"


@pytest.mark.parametrize("field", ("principal", "grant", "generation", "requested", "effective", "cwd", "fingerprint"))
def test_scope_partitions_each_authorization_fact(field: str) -> None:
    inp = _input()
    assert inp.capabilities is not None
    variants = {
        "principal": replace(inp, principal_id="principal-b"),
        "grant": replace(inp, grant=ExecGrant("grant-b", ALLOWED_EXEC_PROFILES)),
        "generation": replace(inp, config_generation=2),
        "requested": replace(inp, request=ExecRequest("direct-full")),
        "effective": inp,
        "cwd": replace(inp, cwd_facts=CwdFacts(True, True, "/repo/other", True)),
        "fingerprint": replace(inp, capabilities=replace(inp.capabilities, capability_fingerprint="next-version")),
    }
    original = build_authorization_scope(inp, "coder")
    assert original == build_authorization_scope(inp, "coder")
    expected_length = 67
    assert original.startswith("v1:") and len(original) == expected_length
    assert build_authorization_scope(variants[field], "ro" if field == "effective" else "coder") != original


def test_scope_length_prefix_prevents_field_boundary_collisions() -> None:
    inp = _input()
    left = replace(inp, principal_id="a:b", grant=ExecGrant("c", ALLOWED_EXEC_PROFILES))
    right = replace(inp, principal_id="a", grant=ExecGrant("b:c", ALLOWED_EXEC_PROFILES))
    assert build_authorization_scope(left, "coder") != build_authorization_scope(right, "coder")


def test_missing_translator_or_unrepresentable_narrowing_denies() -> None:
    inp = _input()
    assert inp.capabilities is not None
    caps = replace(inp.capabilities, translator_id=None)
    _reject(resolve_exec_plan(replace(inp, capabilities=caps)), "exec_profile_unsupported_by_backend")
    caps = replace(inp.capabilities, supported_profiles=frozenset({"coder"}))
    narrowed = replace(inp, request=ExecRequest("coder", autonomy="off"), capabilities=caps)
    _reject(resolve_exec_plan(narrowed), "exec_profile_unsupported_by_backend")


@pytest.mark.parametrize("profile", ("ro", "coder", "direct-full"))
def test_sensitive_cwd_denies_every_profile(profile: str) -> None:
    inp = replace(_input(profile), cwd_facts=CwdFacts(True, True, "/secret", True, True))
    _reject(resolve_exec_plan(inp), "sensitive_cwd")


@pytest.mark.parametrize("exec_request", (ExecRequest("invalid"), ExecRequest("coder", has_reserved_fields=True)))
def test_invalid_explicit_request_denies(exec_request: ExecRequest) -> None:
    _reject(resolve_exec_plan(replace(_input(), request=exec_request)), "invalid_exec_profile")


def test_authorization_precedes_backend_and_narrowing() -> None:
    inp = replace(_input(), feature_enabled=False, capabilities=None)
    _reject(resolve_exec_plan(inp), "exec_profile_forbidden", 403)
    inp = replace(_input(), grant=ExecGrant("ro-only", frozenset({"ro"})))
    inp = replace(inp, request=ExecRequest("coder", autonomy="off"))
    _reject(resolve_exec_plan(inp), "exec_profile_forbidden", 403)


@pytest.mark.parametrize(
    "payload,code",
    (
        ({"agent_tools": True}, "zero_canon_capability_forbidden"),
        ({"emulate_tools": True}, "zero_canon_capability_forbidden"),
        ({"autonomy": "high"}, "zero_canon_capability_forbidden"),
        ({"tools": [dict[str, object]()]}, "zero_canon_tools_forbidden"),
    ),
)
def test_zero_canon_delegates_capability_guard(payload: dict[str, object], code: str) -> None:
    request = ExecRequest(None, review_profile_zc=True, zc_facts=read_tools_facts(payload))
    _reject(resolve_exec_plan(replace(_input(), request=request)), code)


def test_zero_canon_preserves_sanitization_in_plan() -> None:
    facts = read_tools_facts({"autonomy": "off", "agent_tools": False, "extra_body": {"cwd": "/repo"}})
    request = ExecRequest(None, review_profile_zc=True, zc_facts=facts)
    decision = resolve_exec_plan(replace(_input(), request=request))
    assert decision.allowed and decision.plan is not None
    assert set(decision.plan.strip_keys) == {"autonomy", "agent_tools"}
    assert decision.plan.strip_extra_body_keys == ("cwd",)
