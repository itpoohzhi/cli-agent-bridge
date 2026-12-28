"""System reason codes survive repeated redaction; credentials still disappear."""
import json

import pytest

from core.log_redaction import redact_log_text
from core.route_failure_telemetry import extract_safe_refusal_code
from core.system_reason_codes import SYSTEM_REASON_CODES

CODES = (
    "PROFILE_MAXBYTES_UNREADABLE", "unsupported_reasoning_effort", "drain_subagents_grace_start",
    "zero_canon_unsupported_by_driver", "warm_slot_mismatch_after_retry", "zero_canon_attestation_failed",
    "invalid_upstream_encoding", "unsupported_model_effort", "spi_v2_contract_violation",
    "image_input_not_supported", "invalid_reasoning_effort", "sqlite_transcript_divergence",
    "sqlite_snapshot_divergence", "usage-step-ledger-incomplete", "media-degradation-reserve",
    "usage-cumulative-fallback", "BULKHEAD_CAPACITY_EXCEEDED", "context_required_exceeds_budget",
    "model_not_in_provider_scope", "internal_model_forbidden",
)


@pytest.mark.parametrize("code", CODES)
def test_system_codes_survive_second_pass(code):
    raw = f"reason={code}"
    assert redact_log_text(redact_log_text(raw, extra_safe_tokens={code}), env={}) == raw


@pytest.mark.parametrize("code", ["slot_lease_timeout", "all_routes_open"])
def test_safe_refusal_code_taxonomy(code):
    assert extract_safe_refusal_code(json.dumps({"error": {"code": code}})) == code


def test_model_penalized_is_a_safe_refusal_code() -> None:
    payload = json.dumps(
        {"error": {"code": "model_penalized", "type": "model_penalized", "message": "quarantined"}}
    )
    assert extract_safe_refusal_code(payload) == "model_penalized"
    assert "model_penalized" in SYSTEM_REASON_CODES


@pytest.mark.parametrize("secret", ["Bearer abcdefghijklmnopqrstuvwxyz", "sk-abcdefghijklmnopqrstuvwxyz", "7zKs3Pm9Vx2Na5Qw8Rt1Cy6Ub4De0FgH"])
def test_secrets_are_redacted_on_each_pass(secret):
    once = redact_log_text(secret, env={})
    assert "***" in once
    assert secret not in once
    assert redact_log_text(once, env={}) == once


def test_local_whitelists_are_covered_by_system_ssot():
    import ast
    from pathlib import Path

    from core.log_redaction import LONG_TOKEN_RE, SYSTEM_REASON_CODES
    from core.stdio_resident.sse_error_bridge import _SAFE_LOG_CODES
    from core.stdio_resident.turn_error_sse import _SAFE_ERROR_CODES

    tree = ast.parse((Path(__file__).parents[1] / "bridges/agy-bridge/server.py").read_text())
    event_names = next(node.value.args[0] for node in tree.body
                       if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == "_LOG_EVENT_NAMES" for target in node.targets))
    codes = _SAFE_LOG_CODES | _SAFE_ERROR_CODES | ast.literal_eval(event_names)
    assert {code for code in codes if LONG_TOKEN_RE.fullmatch(code)} <= SYSTEM_REASON_CODES


def _imported_modules(relative_path: str) -> set[str]:
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).parents[1] / relative_path).read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.add(("." * node.level) + (node.module or ""))
    return found


def test_system_reason_codes_module_is_a_pure_leaf():
    modules = _imported_modules("core/system_reason_codes.py")
    assert not [m for m in modules if m.split(".")[0] in ("core", "adapters", "bridges") or m.startswith(".")]


def test_log_redaction_does_not_import_codex_policy_and_reexports_ssot():
    import core.log_redaction as redaction
    import core.system_reason_codes as ssot

    assert "core.codex_zero_canon_policy" not in _imported_modules("core/log_redaction.py")
    assert redaction.SYSTEM_REASON_CODES is ssot.SYSTEM_REASON_CODES


def test_ssot_covers_domain_code_sets():
    from core import system_reason_codes as ssot
    from core.agy_capacity_guard import CAPACITY_REASON
    from core.codex_zero_canon_policy import ERR_TOOL_EVENT_FORBIDDEN, ERROR_TAXONOMY
    from core.stdio_resident.sse_error_bridge import _SAFE_LOG_CODES
    from core.stdio_resident.turn_error_sse import _SAFE_ERROR_CODES
    from core.stream_interruption_recovery import TURN_REASON_CODES

    assert frozenset(ERROR_TAXONOMY) == ssot.ERROR_TAXONOMY_CODES
    assert ERR_TOOL_EVENT_FORBIDDEN == ssot.ERR_TOOL_EVENT_FORBIDDEN == "zero_canon_tool_event_forbidden"
    assert {"slot_lease_timeout", "all_routes_open"} <= ssot.ERROR_TAXONOMY_CODES
    assert ssot.TURN_REASON_CODES == TURN_REASON_CODES
    assert CAPACITY_REASON == ssot.CAPACITY_REASON == "model_capacity_exhausted"
    assert _SAFE_LOG_CODES <= ssot.SYSTEM_REASON_CODES
    assert _SAFE_ERROR_CODES == ssot.ERROR_TAXONOMY_CODES | ssot.TURN_ERROR_EXTRA_SAFE_CODES
    assert ssot.CLAUDE_CACHE_FIELD_CODES <= ssot.SYSTEM_REASON_CODES
    for code in ("PROFILE_MAXBYTES_UNREADABLE", "drain_subagents_grace_start", "resident_precommit_refusal"):
        assert code in ssot.SYSTEM_REASON_CODES


def test_resident_pool_log_events_survive_repeated_redaction() -> None:
    from core.log_redaction import redact_log_text
    from core.system_reason_codes import SYSTEM_REASON_CODES

    for event in ("agy_resident_pool_decision", "agy_resident_pool_retire"):
        assert event in SYSTEM_REASON_CODES
        text = event
        for _ in range(2):
            text = redact_log_text(text, env={})
            assert text == event
            assert "***" not in text


def test_ssot_matches_agy_log_event_names():
    import ast
    from pathlib import Path

    from core.system_reason_codes import AGY_LOG_EVENT_NAMES

    tree = ast.parse((Path(__file__).parents[1] / "bridges/agy-bridge/server.py").read_text())
    names = next(node.value.args[0] for node in tree.body
                 if isinstance(node, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "_LOG_EVENT_NAMES" for t in node.targets))
    assert AGY_LOG_EVENT_NAMES == frozenset(ast.literal_eval(names))
