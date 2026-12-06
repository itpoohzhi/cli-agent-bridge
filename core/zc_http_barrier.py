"""Atomic non-stream HTTP response framing barrier for Zero-Canon attestation (F-001).

Validates the Zero-Canon completion proof strictly BEFORE ``send_response(200)`` so a
missing/invalid proof can never yield a fail-open HTTP 200 or ``IncompleteRead``.
Replaces the legacy framing block at server.py:7348-7353. Imports no server/adapters/
process_pool modules; socket I/O errors during the 200 commit are never swallowed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from core.session_plane.capabilities import clean_home_stdio_zc_backends
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zc_admission import ZeroCanonAdmissionError, error_body, is_valid_server_thread_id
from core.zero_canon_attestation_http import build_attestation_header, emit_turn_headers

_JSON_CONTENT_TYPE = "application/json; charset=utf-8"
# Allowlist of stdio-resident backends that enforce Zero-Canon via clean-home and preset
# isolation rather than Codex v2 completion proofs; derived from the capabilities registry
# so the barrier never hardcodes backend names (fail-closed for everything else).
_CLEAN_HOME_STDIO_ZC_BACKENDS: frozenset[str] = clean_home_stdio_zc_backends()


def _clear_proofs(handler: Any) -> None:
    """Drop any cached admission/completion proofs from the handler (if present)."""
    for attr in ("_zero_canon_admission", "_zero_canon_completion"):
        if hasattr(handler, attr):
            setattr(handler, attr, None)


def _attached_proof(handler: Any, out: Mapping[str, Any]) -> tuple[bool, Any]:
    """Return ``(present, value)`` using strict ``is not None`` (never truthiness ``or``)."""
    if "zero_canon_completion" in out and out["zero_canon_completion"] is not None:
        return True, out["zero_canon_completion"]
    handler_proof = getattr(handler, "_zero_canon_completion", None)
    if handler_proof is not None:
        return True, handler_proof
    return False, None


def _allows_clean_home_without_codex_proof(backend: str | None, out: Mapping[str, Any]) -> bool:
    """Allow proof-less 200 ONLY for explicitly allowlisted stdio_resident clean-home backends."""
    if not isinstance(backend, str):
        return False
    norm = backend.strip().lower()
    if norm not in _CLEAN_HOME_STDIO_ZC_BACKENDS:
        return False
    if str(out.get("backend_kind") or "").strip().lower() != "stdio_resident":
        return False
    if norm == "qoder-acp" and out.get("zero_canon_clean_home") is not True:
        return False
    return True


def _prevalidate(handler: Any, out: Mapping[str, Any]) -> Any:
    """Fail-closed pre-commit validation; raises before any 200 status is sent."""
    if out.get("tool_calls"):
        raise ZeroCanonAdmissionError(
            "zero_canon_attestation_failed", "zero_canon_tool_calls_forbidden", http_status=502
        )
    present, proof = _attached_proof(handler, out)
    if not present:
        raise ZeroCanonAdmissionError(
            "zero_canon_attestation_failed", "missing_completion_proof", http_status=502
        )
    admission = getattr(proof, "admission", proof)
    thread_id = getattr(admission, "thread_id", None)
    if thread_id is not None and not is_valid_server_thread_id(thread_id):
        raise ZeroCanonAdmissionError(
            "zero_canon_attestation_failed", "invalid server-issued thread id", http_status=502
        )
    # Pure deterministic pre-validation: if this succeeds, the post-commit rebuild
    # inside emit_turn_headers cannot fail for policy reasons.
    _ = build_attestation_header(proof, phase="completed")
    return proof


def _frame(handler: Any, status: int, length: int) -> None:
    """Set status/telemetry, then send the status line and JSON framing headers."""
    handler._response_status = status
    handler._telemetry_note(length, first_byte=True)
    handler.send_response(status)
    handler.send_header("Content-Type", _JSON_CONTENT_TYPE)
    handler.send_header("Content-Length", str(length))


def _fail(
    handler: Any,
    trace_headers: Sequence[tuple[str, str]],
    pruned: tuple[str, str | None],
    body: bytes,
    status: int,
) -> bool:
    """Emit a clean deterministic error response with exact Content-Length."""
    _clear_proofs(handler)
    _frame(handler, status, len(body))
    emit_turn_headers(
        handler, getattr(handler, "_active_managed_turn", None), trace_headers, pruned, attestation=None
    )
    handler.wfile.write(body)
    return False


def emit_nonstream_headers(
    handler: Any,
    total: int,
    trace_headers: Sequence[tuple[str, str]],
    pruned: tuple[str, str | None],
    out: Mapping[str, Any],
    *,
    backend: str | None = None,
) -> bool:
    """Frame the non-stream response; True => caller writes the 200 body, False => done.

    Zero-Canon is derived explicitly from the review profile (never from proof presence).
    Attestation is validated before ``send_response(200)``; ValueError-family policy
    failures yield a deterministic 502, unexpected internal bugs yield a 500, and
    socket errors during the 200 commit propagate to the caller untouched.
    """
    zero_canon = is_zero_canon_profile(getattr(handler, "_review_profile", None))
    if not zero_canon:
        _frame(handler, 200, total)
        emit_turn_headers(
            handler, getattr(handler, "_active_managed_turn", None), trace_headers, pruned, attestation=None
        )
        return True
    has_proof, _ = _attached_proof(handler, out)
    if _allows_clean_home_without_codex_proof(backend, out) and not has_proof:
        if out.get("tool_calls"):
            body = error_body(
                "zero_canon_attestation_failed",
                "zero_canon_tool_calls_forbidden",
                err_type="upstream_error",
            )
            return _fail(handler, trace_headers, pruned, body, 502)
        _clear_proofs(handler)
        _frame(handler, 200, total)
        emit_turn_headers(
            handler, getattr(handler, "_active_managed_turn", None), trace_headers, pruned, attestation=None
        )
        return True
    try:
        proof = _prevalidate(handler, out)
    except ValueError as exc:
        body = error_body(
            "zero_canon_attestation_failed",
            str(exc) or "zero_canon_attestation_failed",
            err_type="upstream_error",
        )
        return _fail(handler, trace_headers, pruned, body, 502)
    except Exception:
        body = error_body("internal_error", "internal_attestation_error", err_type="server_error")
        return _fail(handler, trace_headers, pruned, body, 500)
    # Commit 200 OUTSIDE the pre-commit try/except: socket I/O errors are not swallowed.
    _frame(handler, 200, total)
    emit_turn_headers(
        handler,
        getattr(handler, "_active_managed_turn", None),
        trace_headers,
        pruned,
        attestation=(proof, "completed"),
    )
    return True
