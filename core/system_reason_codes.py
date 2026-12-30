"""Единый листовой SSOT системных кодов ошибок и событий (не секреты, маскировщик логов их не трогает).

Модуль stdlib-only и не импортирует `core.*`/`adapters.*`/`bridges.*`: его безопасно подключать
из `core.log_redaction`, политик и мостов без циклов. Доменные модули могут держать свои копии
(`TURN_REASON_CODES`, `_SAFE_ERROR_CODES`, `_LOG_EVENT_NAMES`), синхронность закреплена тестами.
"""

from __future__ import annotations

from typing import Final

ERR_TOOL_EVENT_FORBIDDEN: Final[str] = "zero_canon_tool_event_forbidden"

# Ключи `ERROR_TAXONOMY` (core.codex_zero_canon_policy); синхронность закреплена тестом.
ERROR_TAXONOMY_CODES: Final[frozenset[str]] = frozenset(
    (
        "credential_unavailable",
        "context_length_exceeded",
        "slot_lease_timeout",
        "all_routes_open",
        "server_overloaded",
        "rate_limit_transient",
        "quota_exhausted",
        "rate_limit_unknown",
        "resident_protocol_failed",
        "upstream_incomplete_stream",
        "first_progress_timeout",
        "idle_timeout",
        "safety_cap_timeout",
        "turn_timeout",
        "bridge_draining",
        ERR_TOOL_EVENT_FORBIDDEN,
    )
)

# Дополнительные безопасные коды SSE-моста (поверх ключей таксономии).
SSE_BRIDGE_EXTRA_SAFE_CODES: Final[frozenset[str]] = frozenset(
    (
        "zero_canon_unsupported_by_driver",
        "zero_canon_attestation_failed",
        "invalid_review_profile",
        "unsupported_model_effort",
        "output_limit_exceeded",
        "resident_turn_failed",
        "rate_limit_exceeded",
    )
)

# Копия `core.stream_interruption_recovery.TURN_REASON_CODES` (`turn-resolved reason=…`).
TURN_REASON_CODES: Final[frozenset[str]] = frozenset(
    (
        "clean_done",
        "self_healed_after_transient_interruption",
        "self_healed_after_malformed_function_call",
        "self_heal_disabled",
        "non_transient_result_error",
        "unclassified_nonzero_rc",
        "drain_incomplete",
        "unclosed_tool_call",
        "not_recovered",
        "transient_pre_delivery_retry",
        "retry_blocked",
        "graceful_partial_close",
        "graceful_blocked",
    )
)

# Копия `core.agy_capacity_guard.CAPACITY_REASON`.
CAPACITY_REASON: Final[str] = "model_capacity_exhausted"

# Имена cache-полей usage (>= 24 символов) — не секреты: маскировать нельзя.
CLAUDE_CACHE_FIELD_CODES: Final[frozenset[str]] = frozenset(
    (
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "ephemeral_5m_input_tokens",
        "ephemeral_1h_input_tokens",
    )
)

# Копия `core.stdio_resident.turn_error_sse._SAFE_ERROR_CODES` без ключей таксономии
# (надмножество `SSE_BRIDGE_EXTRA_SAFE_CODES`; дубли литералов не повторяем).
TURN_ERROR_EXTRA_SAFE_CODES: Final[frozenset[str]] = SSE_BRIDGE_EXTRA_SAFE_CODES | frozenset(
    (
        "auth_required",
        "forbidden",
        "invalid_request",
        "invalid_principal_hash",
        "warm_slot_mismatch_after_retry",
        "invalid_upstream_encoding",
        "empty_result",
        "usage_limit_exceeded",
        "session_budget_exceeded",
    )
)

# Копия `_LOG_EVENT_NAMES` из `bridges/agy-bridge/server.py`.
AGY_LOG_EVENT_NAMES: Final[frozenset[str]] = frozenset(
    (
        "sqlite_snapshot_divergence",
        "sqlite_transcript_divergence",
        "image_input_not_supported",
        "unsupported_reasoning_effort",
        "invalid_reasoning_effort",
        "unsupported_image_type",
        "invalid_image_content",
        "invalid_image_base64",
        "image_url_not_allowed",
        "image_type_mismatch",
        "image_proof_invalid",
        "images_too_large",
        "image_too_large",
        "too_many_images",
        "image_spool_error",
        "image_cleanup_error",
        "image_sweep_removed",
        "usage-cumulative-fallback",
        "usage-step-ledger-incomplete",
        "media-degradation-reserve",
    )
)

# Прочие коды, не входящие в подмножества выше (их дубли здесь не повторяем).
_MISC_SYSTEM_CODES: Final[frozenset[str]] = frozenset(
    (
        "PROFILE_MAXBYTES_UNREADABLE",
        "drain_subagents_grace_start",
        "spi_v2_contract_violation",
        "BULKHEAD_CAPACITY_EXCEEDED",
        "context_required_exceeds_budget",
        "model_not_in_provider_scope",
        "internal_model_forbidden",
        "upstream_repetition_loop",
        "upstream_response_too_large",
        "upstream_stream_error",
        "tool_call_parse_error",
        "live_prefix_invalidated",
        "resident_precommit_refusal",
        "agy_resident_pool_decision",
        "agy_resident_pool_retire",
        "resident_turn_timing",
        "turn_phase_span_start",
        "turn_phase_span_finish",
        "effective_json_repair_enabled",
        "resident_admission_release_failed",
        "resident_standby_release_failed",
        "agy_slot_factory_release_claimed_failed",
        "resident_live_parser_error",
        "native_tool_early_stop",
    )
)

# Дополнительные безопасные коды отказа маршрутов для телеметрии `route_failure`.
REFUSAL_TELEMETRY_EXTRA_SAFE_CODES: Final[frozenset[str]] = frozenset(
    (
        "empty_result",
        "bad_gateway",
        "client_disconnected",
        "upstream_http_502",
        "upstream_unavailable",
        "upstream_stream_error",
        "proxy_connect_failed",
        "model_penalized",
    )
)

REFUSAL_TELEMETRY_SAFE_CODES: Final[frozenset[str]] = (
    ERROR_TAXONOMY_CODES | REFUSAL_TELEMETRY_EXTRA_SAFE_CODES
)

SYSTEM_REASON_CODES: Final[frozenset[str]] = (
    _MISC_SYSTEM_CODES
    | ERROR_TAXONOMY_CODES
    | SSE_BRIDGE_EXTRA_SAFE_CODES
    | TURN_REASON_CODES
    | frozenset((CAPACITY_REASON,))
    | CLAUDE_CACHE_FIELD_CODES
    | TURN_ERROR_EXTRA_SAFE_CODES
    | REFUSAL_TELEMETRY_EXTRA_SAFE_CODES
    | AGY_LOG_EVENT_NAMES
)

__all__ = (
    "AGY_LOG_EVENT_NAMES",
    "CAPACITY_REASON",
    "CLAUDE_CACHE_FIELD_CODES",
    "ERROR_TAXONOMY_CODES",
    "ERR_TOOL_EVENT_FORBIDDEN",
    "REFUSAL_TELEMETRY_EXTRA_SAFE_CODES",
    "REFUSAL_TELEMETRY_SAFE_CODES",
    "SSE_BRIDGE_EXTRA_SAFE_CODES",
    "SYSTEM_REASON_CODES",
    "TURN_ERROR_EXTRA_SAFE_CODES",
    "TURN_REASON_CODES",
)
