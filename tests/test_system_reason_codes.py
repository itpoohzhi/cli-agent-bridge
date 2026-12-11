"""System reason codes survive repeated redaction; credentials still disappear."""
import json

import pytest

from core.log_redaction import redact_log_text
from core.route_failure_telemetry import extract_safe_refusal_code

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
