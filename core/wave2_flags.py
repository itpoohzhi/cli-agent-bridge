from __future__ import annotations

import os
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

FLAG_ERROR_CODE_V2: Final[str] = "BRIDGE_ERROR_CODE_V2"
FLAG_REQUEST_ID_V2: Final[str] = "BRIDGE_REQUEST_ID_V2"
FLAG_CONFIG_LOCK_MODE: Final[str] = "BRIDGE_CONFIG_LOCK_MODE"
FLAG_SPI_V2_MODE: Final[str] = "BRIDGE_SPI_V2_MODE"
FLAG_RECEIPT_ENFORCE_MODE: Final[str] = "BRIDGE_RECEIPT_ENFORCE_MODE"
FLAG_SSE_DIGEST_MODE: Final[str] = "BRIDGE_SSE_DIGEST_MODE"
FLAG_TURN_DEDUP_V2: Final[str] = "BRIDGE_TURN_DEDUP_V2"
FLAG_MUSE_OWNER_POLICY_V2: Final[str] = "BRIDGE_MUSE_OWNER_POLICY_V2"
FLAG_CONTRACT_SHADOW: Final[str] = "BRIDGE_CONTRACT_SHADOW"
FLAG_CONTRACT_ENFORCE: Final[str] = "BRIDGE_CONTRACT_ENFORCE"
FLAG_SSE_DIGEST_LEGACY_GRACE: Final[str] = "BRIDGE_SSE_DIGEST_LEGACY_GRACE"
FLAG_MUSE_OWNER_LEGACY_GRACE: Final[str] = "BRIDGE_MUSE_OWNER_LEGACY_GRACE"

WAVE2_MODE_FLAGS: Final[tuple[str, ...]] = (
    FLAG_ERROR_CODE_V2,
    FLAG_REQUEST_ID_V2,
    FLAG_CONFIG_LOCK_MODE,
    FLAG_SPI_V2_MODE,
    FLAG_RECEIPT_ENFORCE_MODE,
    FLAG_SSE_DIGEST_MODE,
    FLAG_TURN_DEDUP_V2,
    FLAG_MUSE_OWNER_POLICY_V2,
)

SEAM_FACADES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "single_flag": (
            "core.config_lock:startup",
            "core.error_code_v2:rewrite_error_payload",
            "core.error_code_v2:reject_code",
            "core.error_code_v2:event_code",
            "core.spi_v2_gateway:dispatch",
            "core.receipt_v2:observe",
            "core.turn_key_v2:resolve",
            "core.turn_owner_shadow:check",
            "core.wave2_seam:resolve_trace_fields",
        ),
        "multi_flag": (
            "core.wave2_seam:egress",
            "core.wave2_seam:startup",
            "core.bridge_response_seam:finalize",
        ),
        "excluded": ("core.wave2_seam:request_scope", "core.wave2_seam:end_request"),
    }
)


def _raw_mode(flag: str, env: Mapping[str, str]) -> str:
    raw = env.get(flag, "").strip().lower()
    if raw == "warn":
        raw = "shadow"
    if raw == "canary" and flag == FLAG_SPI_V2_MODE:
        return raw
    return raw if raw in ("off", "shadow", "enforce") else "off"


def resolved_mode(flag: str, env: Mapping[str, str] | None = None) -> str:
    src = os.environ if env is None else env
    raw = _raw_mode(flag, src)
    if (
        flag == FLAG_SPI_V2_MODE
        and raw in ("canary", "enforce")
        and _raw_mode(FLAG_ERROR_CODE_V2, src) != "enforce"
    ):
        return "shadow"
    return raw


def is_truthy(flag: str, env: Mapping[str, str] | None = None) -> bool:
    src = os.environ if env is None else env
    return src.get(flag, "").strip().lower() in ("1", "true", "yes", "on")


def grace_enabled(flag: str, env: Mapping[str, str] | None = None) -> bool:
    return is_truthy(flag, env)


def shadow_active(flag: str, env: Mapping[str, str] | None = None) -> bool:
    return resolved_mode(flag, env) in ("shadow", "enforce")


def observation_active(flag: str, env: Mapping[str, str] | None = None) -> bool:
    if flag == FLAG_RECEIPT_ENFORCE_MODE:
        return shadow_active(flag, env) and (
            is_truthy(FLAG_CONTRACT_SHADOW, env) or is_truthy(FLAG_CONTRACT_ENFORCE, env)
        )
    return shadow_active(flag, env)


def report(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    src = os.environ if env is None else env
    degraded: list[str] = []
    spi_raw = _raw_mode(FLAG_SPI_V2_MODE, src)
    if spi_raw in ("canary", "enforce") and _raw_mode(FLAG_ERROR_CODE_V2, src) != "enforce":
        degraded.append("spi_v2_downgraded_to_shadow_error_code_not_enforce")
    receipt_observation = observation_active(FLAG_RECEIPT_ENFORCE_MODE, src)
    if resolved_mode(FLAG_RECEIPT_ENFORCE_MODE, src) != "off" and not receipt_observation:
        degraded.append("receipt_shadow_export_disabled")
    return {
        "modes": {flag: resolved_mode(flag, src) for flag in WAVE2_MODE_FLAGS},
        "receipt_observation_active": receipt_observation,
        "degraded": degraded,
    }
