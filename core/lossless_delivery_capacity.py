"""Pure agent-agnostic lossless delivery capacity SSOT & preflight (BND-001: zero I/O)."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from core.context_overflow_wire import OVERFLOW_ERROR_CODE, OVERFLOW_HTTP_STATUS
from core.lossless_chunker import ChunkLimitExceededError
from core.lossless_contracts import LosslessLimits
from core.lossless_turn_delivery import build_cold_turn_frames
from core.resident_identity import ResidentRequestError

__all__ = (
    "FLAG_CAPACITY_SSOT",
    "REASON_MAX_CHUNKS_EXCEEDED",
    "DeliveryCapacityDecision",
    "evaluate_delivery_capacity",
    "is_delivery_capacity_ssot_enabled",
    "resolve_limit_source",
)

FLAG_CAPACITY_SSOT: Final[str] = "BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED"
REASON_MAX_CHUNKS_EXCEEDED: Final[str] = "lossless_max_chunks_exceeded"
_REASON_SINGLE_FRAME_CLAMP: Final[str] = "single_frame_clamp_exceeded"
_DEFAULT_ENV_MAX_CHUNKS_KEY: Final[str] = "AGY_BRIDGE_LOSSLESS_MAX_CHUNKS"
_DEFAULT_DYN_MAX_CHUNKS_KEY: Final[str] = "lossless_max_chunks"
_TRUTHY_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


def is_delivery_capacity_ssot_enabled(
    env: Mapping[str, str] | None = None,
) -> bool:
    """Opt-in kill-switch for lossless delivery capacity SSOT preflight (default False)."""
    source: Mapping[str, str] = os.environ if env is None else env
    raw = str(source.get(FLAG_CAPACITY_SSOT, "")).strip().lower()
    return raw in _TRUTHY_VALUES


@dataclass(frozen=True, slots=True)
class DeliveryCapacityDecision:
    """Immutable preflight capacity verdict without any raw prompt payload."""

    allowed: bool
    http_status: int | None
    chunk_count: int
    required_chunks_at_least: int
    safe_frame_bytes: int
    hard_frame_clamp_bytes: int
    max_chunks: int
    prompt_bytes: int
    limit_source: str
    truncated: bool = False
    reason: str = ""

    def to_error_payload(self) -> dict[str, object]:
        """Return redacted metadata-only payload for HTTP 413 (0 bytes of prompt)."""
        status = (
            self.http_status
            if self.http_status is not None
            else OVERFLOW_HTTP_STATUS
        )
        safe_src = (
            self.limit_source
            if self.limit_source in ("env", "file", "default")
            else "default"
        )
        return {
            "code": OVERFLOW_ERROR_CODE,
            "http_status": status,
            "reason": self.reason or REASON_MAX_CHUNKS_EXCEEDED,
            "truncated": self.truncated,
            "chunk_count": self.chunk_count,
            "required_chunks_at_least": self.required_chunks_at_least,
            "max_chunks": self.max_chunks,
            "safe_frame_bytes": self.safe_frame_bytes,
            "hard_frame_clamp_bytes": self.hard_frame_clamp_bytes,
            "prompt_bytes": self.prompt_bytes,
            "limit_source": safe_src,
        }


def _has_config_value(raw: object) -> bool:
    if raw is None or isinstance(raw, bool):
        return False
    if isinstance(raw, str):
        return bool(raw.strip())
    return True


def resolve_limit_source(
    env: Mapping[str, str],
    dynamic_cfg: Mapping[str, object] | None,
    *,
    env_key: str = _DEFAULT_ENV_MAX_CHUNKS_KEY,
    dyn_key: str = _DEFAULT_DYN_MAX_CHUNKS_KEY,
) -> tuple[str, bool]:
    """Diagnose effective limit source (`env` > `file` > `default`) and shadowing."""
    has_env = bool(env.get(env_key, "").strip())
    raw_dyn = dynamic_cfg.get(dyn_key) if dynamic_cfg is not None else None
    has_file = _has_config_value(raw_dyn)
    if has_env:
        return ("env", has_file)
    if has_file:
        return ("file", False)
    return ("default", False)


def _build_rejected_decision(
    limits: LosslessLimits,
    prompt_bytes: int,
    limit_source: str,
    required_chunks: int,
    reason: str,
) -> DeliveryCapacityDecision:
    return DeliveryCapacityDecision(
        allowed=False,
        http_status=OVERFLOW_HTTP_STATUS,
        chunk_count=0,
        required_chunks_at_least=required_chunks,
        safe_frame_bytes=limits.safe_frame_bytes,
        hard_frame_clamp_bytes=limits.hard_frame_clamp_bytes,
        max_chunks=limits.max_chunks,
        prompt_bytes=prompt_bytes,
        limit_source=limit_source,
        truncated=False,
        reason=reason,
    )


def _build_allowed_decision(
    limits: LosslessLimits,
    chunk_count: int,
    prompt_bytes: int,
    limit_source: str,
) -> DeliveryCapacityDecision:
    return DeliveryCapacityDecision(
        allowed=True,
        http_status=None,
        chunk_count=chunk_count,
        required_chunks_at_least=chunk_count,
        safe_frame_bytes=limits.safe_frame_bytes,
        hard_frame_clamp_bytes=limits.hard_frame_clamp_bytes,
        max_chunks=limits.max_chunks,
        prompt_bytes=prompt_bytes,
        limit_source=limit_source,
        truncated=False,
        reason="",
    )


def evaluate_delivery_capacity(
    prompt: str,
    *,
    single_frame_encoder: Callable[[str], bytes],
    limits: LosslessLimits,
    framing_enabled: bool = True,
    tool_emulation: bool = True,
    limit_source: str = "default",
) -> DeliveryCapacityDecision:
    """Evaluate lossless delivery capacity via the canonical cold-turn framer."""
    try:
        plan = build_cold_turn_frames(
            prompt,
            single_frame_encoder=single_frame_encoder,
            limits=limits,
            framing_enabled=framing_enabled,
            tool_emulation=tool_emulation,
        )
    except ChunkLimitExceededError as exc:
        return _build_rejected_decision(
            limits,
            len(prompt.encode("utf-8")),
            limit_source,
            exc.estimated_chunks,
            REASON_MAX_CHUNKS_EXCEEDED,
        )
    except ResidentRequestError as exc:
        if exc.http_status == OVERFLOW_HTTP_STATUS and exc.code == OVERFLOW_ERROR_CODE:
            return _build_rejected_decision(
                limits,
                len(prompt.encode("utf-8")),
                limit_source,
                2,
                _REASON_SINGLE_FRAME_CLAMP,
            )
        raise
    return _build_allowed_decision(
        limits, plan.chunk_count, plan.total_prompt_bytes, limit_source
    )
