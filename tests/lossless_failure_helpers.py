"""Shared fixtures for core.lossless_failure_policy unit tests (pure; no I/O)."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core import lossless_failure_policy as fp  # noqa: E402
from core.error_taxonomy import ClassifiedError  # noqa: E402
from core.lossless_contracts import LossReceipt, build_loss_receipt  # noqa: E402
from core.replay_policy import ReplayProof  # noqa: E402

REQ_ID = "req_b09a98234551dc1f"
LEGACY_ERR = "error: interrupted"


@dataclass(frozen=True)
class FakeResult:
    """Stand-in for ``ChunkDeliveryResult`` (core tests must not import bridges)."""

    ok: bool
    reason: str
    chunks_delivered: int
    receipt: LossReceipt | None = None
    had_progress: bool | None = None
    idle_window_s: float | None = None
    sliding_resets: int | None = None


def receipt(reason: str = "chunk_ack_timeout", index: int = 1) -> LossReceipt:
    return build_loss_receipt(
        reason=reason,
        http_status=400,
        prompt_raw=b"prompt",
        chunk_count=2,
        chunk_index=index,
        digest_mode="sha256",
    )


def proof(allow: bool) -> ReplayProof:
    return ReplayProof(
        bytes_sent_to_client=0,
        response_started=False,
        tool_calls_emitted=0,
        fail_stage="pre_stream",
        allow_retry=allow,
    )


def facts_of(
    reason: str = "chunk_ack_timeout", **kw: object
) -> fp.LosslessFailureFacts:
    base: dict[str, object] = {
        "reason": reason,
        "seq": 1,
        "chunks_delivered": 1,
        "had_progress": False,
        "out_bytes": 0,
        "response_started": False,
        "phase": "A",
        "pre_commit": True,
    }
    base.update(kw)
    return fp.LosslessFailureFacts(**base)  # type: ignore[arg-type]


def out_of(**kw: object) -> dict[str, object]:
    out: dict[str, object] = {
        "err": LEGACY_ERR,
        "out_bytes": 0,
        "response_started": False,
        "lossless_failure": {
            "reason": "chunk_ack_timeout",
            "seq": 1,
            "chunks_delivered": 1,
            "phase": "A",
        },
    }
    out.update(kw)
    return out


def classify(
    facts: fp.LosslessFailureFacts | None, **kw: object
) -> tuple[ClassifiedError, dict[str, object] | None]:
    """Call ``classify_lossless_failure`` with a ``FailureClassifyContext`` built from kw."""
    ctx = fp.FailureClassifyContext(**kw)  # type: ignore[arg-type]
    return fp.classify_lossless_failure(facts, ctx)
