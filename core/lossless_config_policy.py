"""Чистая политика строгого разрешения конфигурации lossless-доставки (0 I/O)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum
from types import MappingProxyType
from typing import Final

from core.lossless_delivery_policy import (
    DEFAULT_CHUNK_ACK_TIMEOUT_S,
    DEFAULT_FINAL_TURN_IDLE_TIMEOUT_S,
)

DEFAULT_SAFE_FRAME_BYTES: Final[int] = 90112
HARD_FRAME_CLAMP_BYTES: Final[int] = 98304
MIN_FRAME_BYTES: Final[int] = 16384
DEFAULT_MAX_CHUNKS: Final[int] = 16
MIN_CHUNKS: Final[int] = 1
MAX_CHUNKS: Final[int] = 64
MIN_TIMEOUT_S: Final[float] = 0.1
MAX_TIMEOUT_S: Final[float] = 3600.0
DEFAULT_REVISION_ALGORITHM: Final[str] = "lossless-v1"
_TIMEOUT_BOUNDS: Final[tuple[float, float]] = (MIN_TIMEOUT_S, MAX_TIMEOUT_S)
_INT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[+-]?[0-9]+")
_BOOL_TOKENS: Final[Mapping[str, bool]] = MappingProxyType({
    "1": True, "true": True, "yes": True, "on": True,
    "0": False, "false": False, "no": False, "off": False,
})


class ConfigSource(str, Enum):
    """Источник значения поля конфигурации."""

    DYNAMIC_CONFIG = "dynamic_config"
    ENV = "env"
    DEFAULT = "default"


class LosslessConfigError(ValueError):
    """Ошибка строгой валидации конфигурации lossless-доставки."""

    def __init__(self, field: str, source: str, reason: str) -> None:
        """Инициализировать ошибку с указанием поля, источника и причины."""
        self.field: str = field
        self.source: str = source
        self.reason: str = reason
        super().__init__(f"{field} ({source}): {reason}")


@dataclass(frozen=True)
class ResolvedLosslessConfig:
    """Неизменяемый снимок строго разрешённой конфигурации lossless-доставки."""

    lossless_enabled: bool
    safe_frame_bytes: int
    hard_frame_clamp_bytes: int
    max_chunks: int
    max_chunks_source: ConfigSource
    chunk_ack_timeout_s: float
    final_turn_idle_timeout_s: float
    resident_chunking_enabled: bool
    config_revision: str
    sources: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _FieldSpec:
    """Ключи поиска одного параметра в dynamic_cfg и env."""

    field: str
    dyn_keys: tuple[str, ...]
    env_keys: tuple[str, ...]


_SPEC_ENABLED: Final[_FieldSpec] = _FieldSpec("lossless_enabled", ("lossless_delivery_enabled", "lossless_enabled"), ("AGY_BRIDGE_LOSSLESS_ENABLED",))
_SPEC_CLAMP: Final[_FieldSpec] = _FieldSpec("hard_frame_clamp_bytes", ("hard_frame_clamp_bytes",), ("AGY_BRIDGE_HARD_FRAME_CLAMP_BYTES",))
_SPEC_SAFE: Final[_FieldSpec] = _FieldSpec("safe_frame_bytes", ("safe_frame_bytes",), ("AGY_BRIDGE_SAFE_FRAME_BYTES",))
_SPEC_CHUNKS: Final[_FieldSpec] = _FieldSpec("lossless_max_chunks", ("lossless_max_chunks",), ("AGY_BRIDGE_LOSSLESS_MAX_CHUNKS",))
_SPEC_ACK: Final[_FieldSpec] = _FieldSpec("chunk_ack_timeout_s", ("chunk_ack_timeout_s",), ("AGY_BRIDGE_LOSSLESS_CHUNK_ACK_TIMEOUT_S", "AGY_BRIDGE_CHUNK_ACK_TIMEOUT_S"))
_SPEC_IDLE: Final[_FieldSpec] = _FieldSpec("final_turn_idle_timeout_s", ("final_turn_idle_timeout_s",), ("AGY_BRIDGE_LOSSLESS_FINAL_TURN_IDLE_TIMEOUT_S", "AGY_BRIDGE_FINAL_TURN_IDLE_TIMEOUT_S"))
_SPEC_RESIDENT: Final[_FieldSpec] = _FieldSpec("resident_chunking_enabled", ("resident_chunking_enabled",), ("BRIDGE_RESIDENT_CHUNKING_ENABLED", "AGY_BRIDGE_RESIDENT_CHUNKING_ENABLED"))
_SPEC_ROLLOUT: Final[_FieldSpec] = _FieldSpec("lossless_strict_rollout_enabled", ("lossless_strict_rollout_enabled", "strict_rollout_enabled"), ("BRIDGE_LOSSLESS_STRICT_ROLLOUT_ENABLED",))


def parse_strict_int(raw: object, field: str, source: str, *, min_value: int, max_value: int) -> int:
    """Строго разобрать целое число (запрещены bool, float, пустые/нечисловые строки)."""
    if isinstance(raw, bool):
        raise LosslessConfigError(field, source, "булево значение недопустимо для целого поля")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise LosslessConfigError(field, source, "пустая строка недопустима для целого поля")
        if _INT_PATTERN.fullmatch(text) is None:
            raise LosslessConfigError(field, source, f"невалидное целое значение: {raw!r}")
        value = int(text, 10)
    else:
        raise LosslessConfigError(field, source, f"ожидалось целое число, получено {type(raw).__name__}")
    if value < min_value or value > max_value:
        raise LosslessConfigError(field, source, f"значение {value} вне диапазона [{min_value}, {max_value}]")
    return value


def parse_strict_bool(raw: object, field: str, source: str) -> bool:
    """Строго разобрать булево значение без скрытого отката к дефолту."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        token = raw.strip().lower()
        if token in _BOOL_TOKENS:
            return _BOOL_TOKENS[token]
        raise LosslessConfigError(field, source, f"невалидное булево значение: {raw!r}")
    raise LosslessConfigError(field, source, f"ожидалось булево значение, получено {type(raw).__name__}")


def _parse_strict_float(raw: object, field: str, source: str, *, min_value: float, max_value: float) -> float:
    """Строго разобрать конечное вещественное число в заданных границах."""
    if isinstance(raw, bool):
        raise LosslessConfigError(field, source, "булево значение недопустимо для числового поля")
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise LosslessConfigError(field, source, "пустая строка недопустима для числового поля")
        try:
            value = float(text)
        except ValueError as exc:
            raise LosslessConfigError(field, source, f"невалидное числовое значение: {raw!r}") from exc
    else:
        raise LosslessConfigError(field, source, f"ожидалось число, получено {type(raw).__name__}")
    if not math.isfinite(value) or value < min_value or value > max_value:
        raise LosslessConfigError(field, source, f"значение {value} вне допустимого диапазона [{min_value}, {max_value}]")
    return value


def _pick_explicit(env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None, spec: _FieldSpec) -> tuple[object, ConfigSource]:
    """Выбрать первое явное значение с приоритетом dynamic_config > env > default."""
    if dynamic_cfg is not None:
        for key in spec.dyn_keys:
            if key in dynamic_cfg and dynamic_cfg[key] is not None:
                return dynamic_cfg[key], ConfigSource.DYNAMIC_CONFIG
    for key in spec.env_keys:
        raw = env.get(key)
        if raw is not None and raw.strip() != "":
            return raw, ConfigSource.ENV
    return None, ConfigSource.DEFAULT


def _resolve_bool(env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None, spec: _FieldSpec, default: bool) -> tuple[bool, ConfigSource]:
    """Разрешить булево поле с сохранением источника."""
    raw, source = _pick_explicit(env, dynamic_cfg, spec)
    if source is ConfigSource.DEFAULT:
        return default, source
    return parse_strict_bool(raw, spec.field, source.value), source


def _resolve_int(env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None, spec: _FieldSpec, default: int, bounds: tuple[int, int]) -> tuple[int, ConfigSource]:
    """Разрешить целочисленное поле в границах bounds."""
    raw, source = _pick_explicit(env, dynamic_cfg, spec)
    if source is ConfigSource.DEFAULT:
        return default, source
    return parse_strict_int(raw, spec.field, source.value, min_value=bounds[0], max_value=bounds[1]), source


def _resolve_float(env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None, spec: _FieldSpec, default: float, bounds: tuple[float, float]) -> tuple[float, ConfigSource]:
    """Разрешить вещественное поле в границах bounds."""
    raw, source = _pick_explicit(env, dynamic_cfg, spec)
    if source is ConfigSource.DEFAULT:
        return default, source
    return _parse_strict_float(raw, spec.field, source.value, min_value=bounds[0], max_value=bounds[1]), source


def compute_config_revision(cfg: ResolvedLosslessConfig, algorithm_version: str = DEFAULT_REVISION_ALGORITHM) -> str:
    """Вычислить детерминированную ревизию конфигурации формата lossless-<12hex>."""
    payload: dict[str, object] = {
        "algorithm_version": algorithm_version, "chunk_ack_timeout_s": cfg.chunk_ack_timeout_s,
        "final_turn_idle_timeout_s": cfg.final_turn_idle_timeout_s, "hard_frame_clamp_bytes": cfg.hard_frame_clamp_bytes,
        "lossless_enabled": cfg.lossless_enabled, "max_chunks": cfg.max_chunks,
        "resident_chunking_enabled": cfg.resident_chunking_enabled, "safe_frame_bytes": cfg.safe_frame_bytes,
    }
    raw_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return f"lossless-{hashlib.sha256(raw_bytes).hexdigest()[:12]}"


def is_strict_rollout_enabled(env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None = None) -> bool:
    """Проверить флаг строгого rollout BRIDGE_LOSSLESS_STRICT_ROLLOUT_ENABLED (default False)."""
    enabled, _ = _resolve_bool(env, dynamic_cfg, _SPEC_ROLLOUT, False)
    return enabled


def resolve_strict_lossless_config(
    env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None = None, *, strict_mode: bool = False
) -> ResolvedLosslessConfig:
    """Строго разрешить конфигурацию lossless-доставки (dynamic_cfg > env > default)."""
    enabled, enabled_src = _resolve_bool(env, dynamic_cfg, _SPEC_ENABLED, True)
    clamp, clamp_src = _resolve_int(env, dynamic_cfg, _SPEC_CLAMP, HARD_FRAME_CLAMP_BYTES, (MIN_FRAME_BYTES, HARD_FRAME_CLAMP_BYTES))
    safe_frame, safe_src = _resolve_int(env, dynamic_cfg, _SPEC_SAFE, min(DEFAULT_SAFE_FRAME_BYTES, clamp), (MIN_FRAME_BYTES, clamp))
    max_chunks, chunks_src = _resolve_int(env, dynamic_cfg, _SPEC_CHUNKS, DEFAULT_MAX_CHUNKS, (MIN_CHUNKS, MAX_CHUNKS))
    if strict_mode and chunks_src is ConfigSource.DEFAULT:
        raise LosslessConfigError(
            _SPEC_CHUNKS.field, ConfigSource.DEFAULT.value,
            "в строгом режиме требуется явное lossless_max_chunks / AGY_BRIDGE_LOSSLESS_MAX_CHUNKS",
        )
    ack_s, ack_src = _resolve_float(env, dynamic_cfg, _SPEC_ACK, DEFAULT_CHUNK_ACK_TIMEOUT_S, _TIMEOUT_BOUNDS)
    idle_s, idle_src = _resolve_float(env, dynamic_cfg, _SPEC_IDLE, DEFAULT_FINAL_TURN_IDLE_TIMEOUT_S, _TIMEOUT_BOUNDS)
    resident, resident_src = _resolve_bool(env, dynamic_cfg, _SPEC_RESIDENT, False)
    draft = ResolvedLosslessConfig(
        lossless_enabled=enabled, safe_frame_bytes=safe_frame, hard_frame_clamp_bytes=clamp,
        max_chunks=max_chunks, max_chunks_source=chunks_src,
        chunk_ack_timeout_s=ack_s, final_turn_idle_timeout_s=idle_s,
        resident_chunking_enabled=resident, config_revision="",
        sources=(
            ("lossless_enabled", enabled_src.value), ("hard_frame_clamp_bytes", clamp_src.value),
            ("safe_frame_bytes", safe_src.value), ("max_chunks", chunks_src.value),
            ("chunk_ack_timeout_s", ack_src.value), ("final_turn_idle_timeout_s", idle_src.value),
            ("resident_chunking_enabled", resident_src.value),
        ),
    )
    return replace(draft, config_revision=compute_config_revision(draft))
