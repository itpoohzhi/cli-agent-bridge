"""Agent-agnostic fail-closed wire error for a detected output repetition loop."""

from __future__ import annotations

from core.lossless_contracts import build_loss_receipt

REPETITION_ERROR_CODE = "repetition_loop_detected"


def build_repetition_error(
    *, prompt: str, delivered_bytes: int = 0
) -> dict[str, object]:
    """Reject incomplete output without exposing prompt or output in diagnostics.

    Streaming may already have delivered a prefix; the error replaces the normal
    completion, and the receipt explicitly marks the interrupted generation.
    """
    receipt = build_loss_receipt(
        reason=REPETITION_ERROR_CODE,
        http_status=502,
        prompt_raw=prompt.encode("utf-8"),
        delivered_bytes=delivered_bytes,
        digest_mode="omitted",
        truncated=True,
    )
    return {
        "error": {
            "type": "proxy_error",
            "code": REPETITION_ERROR_CODE,
            "message": "Upstream repetition loop detected; response is incomplete",
            "x_bridge_loss": receipt.to_wire_dict(),
        }
    }
