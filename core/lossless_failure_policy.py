"""Pure lossless failure policy: facts, reason priority, classification (W1).

THREAT-001: wire metadata is allow-listed; no prompt payload, secrets or digests.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from core.error_taxonomy import (
    ClassifiedError,
    classify_upstream_error,
    sanitize_error_text,
)
from core.pre_turn_failure_policy import PRE_TURN_STARTUP_REASON

if TYPE_CHECKING:
    from core.replay_policy import ReplayProof

ACK_TIMEOUT_REASONS: Final[frozenset[str]] = frozenset(
    {"chunk_ack_timeout", "ack_phase_timeout", "chunk_ack_eof", "ack_reader_stuck"}
)
STDIN_FAILURE_CODES: Final[Mapping[str, str]] = {
    "stdin_write_failed": "upstream_stdin_write_failed",
    "stdin_unavailable": "upstream_stdin_unavailable",
}
PRECOMMIT_FAILURE_REASONS: Final[frozenset[str]] = (
    ACK_TIMEOUT_REASONS
    | frozenset(STDIN_FAILURE_CODES)
    | frozenset({PRE_TURN_STARTUP_REASON})
)
_SPECIFIC_REASONS: Final[frozenset[str]] = frozenset(
    {
        "chunk_ack_timeout",
        "chunk_ack_eof",
        "stdin_write_failed",
        "stdin_unavailable",
        "ack_reader_stuck",
    }
)
_GENERAL_REASON: Final[str] = "ack_phase_timeout"
_ACK_TIMEOUT_CODE: Final[str] = "upstream_ack_timeout"


def _rank(reason: str, seq: int | None) -> int:
    if reason in _SPECIFIC_REASONS:
        return 0 if seq is not None else 1
    if reason == _GENERAL_REASON:
        return 2
    return 3


def pick_primary_reason(
    *candidates: tuple[str | None, int | None],
) -> tuple[str, int | None]:
    """Choose the most specific non-empty ``(reason, seq)`` candidate."""
    best: tuple[str, int | None] | None = None
    best_rank = 0
    for reason, seq in candidates:
        if not isinstance(reason, str) or not reason:
            continue
        rank = _rank(reason, seq)
        if best is None or rank < best_rank:
            best, best_rank = (reason, seq), rank
    return best if best is not None else ("", None)


@dataclass(frozen=True, slots=True)
class LosslessFailureFacts:
    """Immutable facts about one lossless delivery failure."""

    reason: str
    seq: int | None
    chunks_delivered: int
    had_progress: bool
    out_bytes: int
    response_started: bool
    phase: str
    pre_commit: bool
    idle_window_s: float | None = None
    sliding_resets: int = 0

    def to_wire_dict(self) -> dict[str, object]:
        """Allow-listed ``x_lossless_failure`` metadata."""
        return {
            "reason": self.reason,
            "seq": self.seq,
            "chunks_delivered": self.chunks_delivered,
            "had_progress": self.had_progress,
            "out_bytes": self.out_bytes,
            "pre_commit": self.pre_commit,
            "phase": self.phase,
        }


def _safe_nonneg_int(raw: object, default: int = 0) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    return raw if raw >= 0 else default


def _safe_seq(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def _safe_float(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if math.isfinite(raw) and raw >= 0 else None


def _first_present(key: str, *sources: object) -> object:
    """First non-``None`` ``key`` among mappings/objects."""
    for src in sources:
        if isinstance(src, Mapping):
            val = cast("Mapping[str, object]", src).get(key)
        else:
            val = getattr(src, key, None)
        if val is not None:
            return val
    return None


def _candidates(
    failure: Mapping[str, object], result: object
) -> list[tuple[str | None, int | None]]:
    cands: list[tuple[str | None, int | None]] = []
    fail_reason = failure.get("reason")
    cands.append(
        (
            fail_reason if isinstance(fail_reason, str) else None,
            _safe_seq(failure.get("seq")),
        )
    )
    if getattr(result, "ok", True) is False:
        receipt = getattr(result, "receipt", None)
        res_reason = getattr(result, "reason", None)
        cands.append((res_reason if isinstance(res_reason, str) else None, None))
        rc_reason = getattr(receipt, "reason", None)
        rc_seq = getattr(receipt, "chunk_index", None)
        if isinstance(rc_reason, str):
            cands.append((rc_reason, _safe_seq(rc_seq)))
    return cands


def _resolve_had_progress(
    failure: Mapping[str, object], result: object, out: Mapping[str, object]
) -> bool:
    raw = failure.get("had_progress")
    if isinstance(raw, bool):
        return raw
    res_raw = getattr(result, "had_progress", None)
    if isinstance(res_raw, bool):
        return res_raw
    return bool(out.get("had_progress", False))


def extract_lossless_failure_facts(
    out: Mapping[str, object], *, result: object = None
) -> LosslessFailureFacts | None:
    """Build facts from structured failure data; ``None`` for legacy failures."""
    raw_failure = out.get("lossless_failure")
    failure: Mapping[str, object] = (
        cast("Mapping[str, object]", raw_failure)
        if isinstance(raw_failure, Mapping)
        else {}
    )
    reason, seq = pick_primary_reason(*_candidates(failure, result))
    if not reason:
        return None
    out_bytes = _safe_nonneg_int(out.get("out_bytes"), 0)
    response_started = bool(out.get("response_started", False))
    raw_phase = failure.get("phase")
    phase = raw_phase if isinstance(raw_phase, str) and raw_phase else ""
    if not phase and reason in PRECOMMIT_FAILURE_REASONS:
        phase = "A"
    delivered = _safe_nonneg_int(_first_present("chunks_delivered", result, failure), 0)
    pre_commit = (
        phase == "A"
        and out_bytes == 0
        and not response_started
        and reason in PRECOMMIT_FAILURE_REASONS
    )
    return LosslessFailureFacts(
        reason=reason,
        seq=seq,
        chunks_delivered=delivered,
        had_progress=_resolve_had_progress(failure, result, out),
        out_bytes=out_bytes,
        response_started=response_started,
        phase=phase,
        pre_commit=pre_commit,
        idle_window_s=_safe_float(_first_present("idle_window_s", failure, result)),
        sliding_resets=_safe_nonneg_int(
            _first_present("sliding_resets", failure, result), 0
        ),
    )


def _format_failure_message(facts: LosslessFailureFacts, raw_error: object) -> str:
    head = f"lossless delivery failed: reason={facts.reason}"
    if facts.seq is not None:
        head += f" seq={facts.seq}"
    return f"{head} phase={facts.phase or 'unknown'}; {sanitize_error_text(raw_error)}"


@dataclass(frozen=True, slots=True)
class FailureClassifyContext:
    """Upstream error context for failure classification."""

    raw_error: object = ""
    status_code: int | None = None
    headers: Mapping[str, object] | None = None
    request_id: object = ""
    replay_proof: ReplayProof | None = None
    detail_enabled: bool = True


def _precommit_error(
    facts: LosslessFailureFacts,
    code: str,
    subtype: str | None,
    ctx: FailureClassifyContext,
) -> ClassifiedError:
    proof = ctx.replay_proof
    return ClassifiedError(
        category="TRANSPORT",
        http_status=502,
        type="agy_error",
        code=code,
        message=_format_failure_message(facts, ctx.raw_error),
        retryable=bool(proof is not None and proof.allow_retry),
        retry_after=None,
        request_id=classify_upstream_error("x", request_id=ctx.request_id).request_id,
        cancellation_subtype=subtype,
    )


def classify_lossless_failure(
    facts: LosslessFailureFacts | None,
    ctx: FailureClassifyContext | None = None,
) -> tuple[ClassifiedError, dict[str, object] | None]:
    """Classify a failure; only pre-commit ACK/stdin failures may be retryable."""
    ctx = ctx if ctx is not None else FailureClassifyContext()
    if not ctx.detail_enabled or facts is None:
        legacy = classify_upstream_error(
            ctx.raw_error,
            ctx.status_code,
            ctx.headers,
            ctx.request_id,
            replay_proof=ctx.replay_proof,
        )
        return legacy, None
    if facts.pre_commit and facts.reason in ACK_TIMEOUT_REASONS:
        return _precommit_error(facts, _ACK_TIMEOUT_CODE, "timeout", ctx), (
            facts.to_wire_dict()
        )
    if facts.pre_commit and facts.reason in STDIN_FAILURE_CODES:
        code = STDIN_FAILURE_CODES[facts.reason]
        return _precommit_error(facts, code, None, ctx), facts.to_wire_dict()
    terminal = classify_upstream_error(
        ctx.raw_error,
        ctx.status_code,
        ctx.headers,
        ctx.request_id,
        replay_proof=ctx.replay_proof,
    )
    return terminal, facts.to_wire_dict()


def telemetry_fields(facts: LosslessFailureFacts, *, req_id: str) -> dict[str, object]:
    """Fields for ``format_lossless_event("delivery_result", ...)``."""
    return {
        "record": "lossless_failure",
        "req_id": req_id,
        "reason": facts.reason,
        "seq": facts.seq if facts.seq is not None else "none",
        "chunks_delivered": facts.chunks_delivered,
        "had_progress": facts.had_progress,
        "out_bytes": facts.out_bytes,
        "pre_commit": facts.pre_commit,
        "phase": facts.phase or "unknown",
        "sliding_resets": facts.sliding_resets,
        "idle_window_s": facts.idle_window_s
        if facts.idle_window_s is not None
        else "none",
    }
