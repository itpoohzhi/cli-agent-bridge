"""Рантайм-резолв lossless-конфигурации и поля готовности для снимков адаптера (W2A)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from core.lossless_chunk_framing import is_chunk_framing_enabled
from core.lossless_config_policy import (
    LosslessConfigError,
    ResolvedLosslessConfig,
    is_strict_rollout_enabled,
    resolve_strict_lossless_config,
)
from core.lossless_contracts import LosslessLimits, resolve_lossless_limits

__all__ = [
    "LosslessRuntimeConfig",
    "build_lossless_health_fields",
    "resolve_chunk_framing",
    "resolve_lossless_runtime_config",
    "to_lossless_limits",
]


@dataclass(frozen=True, slots=True)
class LosslessRuntimeConfig:
    """Типизированный результат резолва lossless-домена одного снимка конфигурации."""

    lossless: LosslessLimits
    chunk_framing_enabled: bool
    config_revision: str = ""
    strict_rollout_enabled: bool = False
    ready: bool = True
    error: str = ""
    max_chunks_source: str = "default"


def _as_bool(data: Mapping[str, object], key: str, default: bool) -> bool:
    """Читает строго булево значение `key` из словаря, иначе бросает `ValueError`."""
    val = data.get(key, default)
    if not isinstance(val, bool):
        raise ValueError(f"{key} must be bool, got {val!r}")
    return val


def to_lossless_limits(
    resolved: ResolvedLosslessConfig, base: LosslessLimits
) -> LosslessLimits:
    """Копирует канонические lossless-поля из `resolved` поверх базовых лимитов."""
    return replace(
        base,
        lossless_enabled=resolved.lossless_enabled,
        safe_frame_bytes=resolved.safe_frame_bytes,
        hard_frame_clamp_bytes=resolved.hard_frame_clamp_bytes,
        max_chunks=resolved.max_chunks,
        chunk_ack_timeout_s=resolved.chunk_ack_timeout_s,
        final_turn_idle_timeout_s=resolved.final_turn_idle_timeout_s,
    )


def resolve_chunk_framing(
    agy_data: Mapping[str, object] | None,
    env: Mapping[str, str],
    *,
    parse_bool: Callable[[Mapping[str, object], str, bool], bool],
) -> bool:
    """AGY dynamic config JSON > startup env > default True (RATCHET-CONFIGSPLIT-001)."""
    if agy_data is not None and "chunk_framing_enabled" in agy_data:
        return parse_bool(agy_data, "chunk_framing_enabled", True)
    return is_chunk_framing_enabled(env)


def _safe_non_strict_revision(
    agy_data: Mapping[str, object] | None, env: Mapping[str, str]
) -> str:
    """Безопасно вычисляет детерминированную ревизию при выключенном strict rollout."""
    try:
        return resolve_strict_lossless_config(
            env, agy_data, strict_mode=False
        ).config_revision
    except (LosslessConfigError, ValueError):
        return ""


def resolve_lossless_runtime_config(
    agy_data: Mapping[str, object] | None, env: Mapping[str, str]
) -> LosslessRuntimeConfig:
    """Резолвит lossless-домен: strict (`dynamic > env > default`) или legacy fallback."""
    try:
        strict = is_strict_rollout_enabled(env, agy_data)
    except LosslessConfigError as exc:
        raise ValueError(str(exc)) from exc
    chunk_framing = resolve_chunk_framing(agy_data, env, parse_bool=_as_bool)
    if not strict:
        return LosslessRuntimeConfig(
            lossless=resolve_lossless_limits(env, agy_data),
            chunk_framing_enabled=chunk_framing,
            config_revision=_safe_non_strict_revision(agy_data, env),
            strict_rollout_enabled=False,
            ready=True,
        )
    try:
        resolved = resolve_strict_lossless_config(env, agy_data, strict_mode=True)
    except LosslessConfigError as exc:
        raise ValueError(str(exc)) from exc
    base_limits = resolve_lossless_limits(env, agy_data)
    return LosslessRuntimeConfig(
        lossless=to_lossless_limits(resolved, base_limits),
        chunk_framing_enabled=chunk_framing,
        config_revision=resolved.config_revision,
        strict_rollout_enabled=True,
        ready=True,
        max_chunks_source=resolved.max_chunks_source.value,
    )


def build_lossless_health_fields(cfg: LosslessRuntimeConfig) -> dict[str, object]:
    """Формирует потокобезопасный срез lossless-параметров и готовности для health."""
    return {
        "config_revision": cfg.config_revision,
        "max_chunks": cfg.lossless.max_chunks,
        "safe_frame_bytes": cfg.lossless.safe_frame_bytes,
        "chunk_framing_enabled": cfg.chunk_framing_enabled,
        "strict_rollout_enabled": cfg.strict_rollout_enabled,
        "ready": cfg.ready,
        "error": cfg.error,
        "max_chunks_source": cfg.max_chunks_source,
    }
