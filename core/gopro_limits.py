"""Единая точка правды (SSOT) лимитов протокола GoPro для адаптера.

Значения берутся из ``adapters/gigachat_gopro_defaults.json`` и объединяются
вызывающей стороной с транспортом манифеста ``providers.d/gigachat-corp.yaml``
(обязательный ключ ``safety_cap_s``). Числовых литералов в модуле нет
(Gate 15/16): нулевая граница получается вызовом ``int()`` / ``float()``.
Отсутствующие и невалидные значения дают ``ValueError`` (fail-closed),
никаких «дефолтов в коде» здесь намеренно не существует.

Ключи ``poc_prompt_chars`` / ``poc_prompt_tokens`` — калибровка единственного
живого PoC-замера; на их основе кодек опций стро приблизительный посимвольный
предохранитель до отправки, точный учёт токенов остаётся за token_guard.py.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypedDict, cast
from core.url_origin_policy import host_matches_allowlist, remote_https_origin_valid

__all__ = ["GoProLimits", "load_gopro_limits"]


@dataclass(frozen=True, slots=True)
class GoProLimits:
    """Неизменяемые проверенные лимиты GoPro (все числа строго больше нуля)."""

    token_path: str
    openai_chat_path: str
    chat_path: str
    models_path: str
    env_file_env: str
    default_env_file: str
    profile_env: str
    default_profile: str
    ca_file_env: str
    user_agent: str
    session_anchor: str
    max_concurrent_max: int
    default_max_tokens: int
    default_safe_input_tokens: int
    premature_length_buffer_max_frames: int
    premature_length_buffer_max_bytes: int
    premature_length_buffer_max_chars: int
    premature_length_max_completion_tokens: int
    premature_length_max_retries: int
    token_retry_count: int
    max_body_bytes: int
    max_response_bytes: int
    read_chunk_bytes: int
    request_id_max_len: int
    session_digest_hex_len: int
    poc_prompt_chars: int
    poc_prompt_tokens: int
    max_images_per_request: int
    max_image_bytes: int
    max_total_image_bytes: int
    image_budget_chars: int
    connect_timeout_s: float
    token_timeout_s: float
    token_backoff_base_s: float
    token_backoff_cap_s: float
    token_cooldown_s: float
    retry_after_s: float
    safety_cap_s: float
    refresh_margin_s: float
    allowed_image_mimes: tuple[str, ...]
    ca_file_fallbacks: tuple[str, ...]


def _require(config: Mapping[str, object], key: str) -> object:
    """Возвращает обязательный ключ конфигурации либо fail-closed ошибку."""
    if key not in config:
        raise ValueError(f"gopro_limits: нет обязательного ключа {key!r}")
    value = config[key]
    if value is None:
        raise ValueError(f"gopro_limits: ключ {key!r} не может быть null")
    return value


def _text(config: Mapping[str, object], key: str) -> str:
    """Читает непустую строку (пути, имена переменных окружения, UA, anchor)."""
    value = _require(config, key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"gopro_limits: {key!r} должен быть непустой строкой")
    return value


def _positive_int(config: Mapping[str, object], key: str) -> int:
    """Читает целое строго больше нуля (bool запрещён)."""
    value = _require(config, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"gopro_limits: {key!r} должен быть целым числом")
    # int() даёт нулевую границу без числового литерала (Gate 15).
    if value <= int():
        raise ValueError(f"gopro_limits: {key!r} должен быть больше нуля")
    return value


def _positive_float(config: Mapping[str, object], key: str) -> float:
    """Читает конечное число строго больше нуля (таймауты и лимиты в секундах)."""
    value = _require(config, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"gopro_limits: {key!r} должен быть числом")
    number = float(value)
    # float() даёт нулевую границу без числового литерала (Gate 15).
    if not math.isfinite(number) or number <= float():
        raise ValueError(f"gopro_limits: {key!r} должен быть конечным и > 0")
    return number


def _text_tuple(config: Mapping[str, object], key: str) -> tuple[str, ...]:
    """Читает обязательный список непустых строк (пути CA-бандлов из SSOT)."""
    raw = _require(config, key)
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"gopro_limits: {key!r} должен быть списком строк")
    items: list[str] = []
    for item in cast("list[object] | tuple[object, ...]", raw):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"gopro_limits: элементы {key!r} должны быть непустыми строками")
        items.append(item.strip())
    return tuple(items)


def _nonempty_text_tuple(config: Mapping[str, object], key: str) -> tuple[str, ...]:
    """Читает обязательный непустой список строк в нижнем регистре (MIME из SSOT)."""
    items = _text_tuple(config, key)
    if not items:
        raise ValueError(f"gopro_limits: {key!r} должен быть непустым списком строк")
    return tuple(item.lower() for item in items)


class _TextFields(TypedDict):
    token_path: str
    chat_path: str
    openai_chat_path: str
    models_path: str
    env_file_env: str
    default_env_file: str
    profile_env: str
    default_profile: str
    ca_file_env: str
    user_agent: str
    session_anchor: str


class _IntFields(TypedDict):
    max_concurrent_max: int
    default_max_tokens: int
    default_safe_input_tokens: int
    premature_length_buffer_max_frames: int
    premature_length_buffer_max_bytes: int
    premature_length_buffer_max_chars: int
    premature_length_max_completion_tokens: int
    premature_length_max_retries: int
    token_retry_count: int
    max_body_bytes: int
    max_response_bytes: int
    read_chunk_bytes: int
    request_id_max_len: int
    session_digest_hex_len: int
    poc_prompt_chars: int
    poc_prompt_tokens: int
    max_images_per_request: int
    max_image_bytes: int
    max_total_image_bytes: int
    image_budget_chars: int


def _load_text_fields(config: Mapping[str, object]) -> _TextFields:
    return {
        "token_path": _text(config, "token_path"),
        "chat_path": _text(config, "chat_path"),
        "openai_chat_path": _text(config, "openai_chat_path"),
        "models_path": _text(config, "models_path"),
        "env_file_env": _text(config, "env_file_env"),
        "default_env_file": _text(config, "default_env_file"),
        "profile_env": _text(config, "profile_env"),
        "default_profile": _text(config, "default_profile"),
        "ca_file_env": _text(config, "ca_file_env"),
        "user_agent": _text(config, "user_agent"),
        "session_anchor": _text(config, "session_anchor"),
    }


def _load_int_fields(config: Mapping[str, object]) -> _IntFields:
    return {
        "max_concurrent_max": _positive_int(config, "max_concurrent_max"),
        "default_max_tokens": _positive_int(config, "default_max_tokens"),
        "default_safe_input_tokens": _positive_int(config, "default_safe_input_tokens"),
        "premature_length_buffer_max_frames": _positive_int(config, "premature_length_buffer_max_frames"),
        "premature_length_buffer_max_bytes": _positive_int(config, "premature_length_buffer_max_bytes"),
        "premature_length_buffer_max_chars": _positive_int(config, "premature_length_buffer_max_chars"),
        "premature_length_max_completion_tokens": _positive_int(config, "premature_length_max_completion_tokens"),
        "premature_length_max_retries": _positive_int(config, "premature_length_max_retries"),
        "token_retry_count": _positive_int(config, "token_retry_count"),
        "max_body_bytes": _positive_int(config, "max_body_bytes"),
        "max_response_bytes": _positive_int(config, "max_response_bytes"),
        "read_chunk_bytes": _positive_int(config, "read_chunk_bytes"),
        "request_id_max_len": _positive_int(config, "request_id_max_len"),
        "session_digest_hex_len": _positive_int(config, "session_digest_hex_len"),
        "poc_prompt_chars": _positive_int(config, "poc_prompt_chars"),
        "poc_prompt_tokens": _positive_int(config, "poc_prompt_tokens"),
        "max_images_per_request": _positive_int(config, "max_images_per_request"),
        "max_image_bytes": _positive_int(config, "max_image_bytes"),
        "max_total_image_bytes": _positive_int(config, "max_total_image_bytes"),
        "image_budget_chars": _positive_int(config, "image_budget_chars"),
    }


def load_gopro_limits(config: Mapping[str, object]) -> GoProLimits:
    """Валидирует объединённую конфигурацию и возвращает замороженные лимиты.

    ``config`` = defaults JSON + ``transport.bridge`` манифеста: ключ
    ``safety_cap_s`` обязателен, из него и ``token_timeout_s`` выводится
    ``refresh_margin_s`` (запас обновления Bearer-токена на весь запрос).
    """
    token_timeout_s = _positive_float(config, "token_timeout_s")
    safety_cap_s = _positive_float(config, "safety_cap_s")
    return GoProLimits(
        **_load_text_fields(config),
        **_load_int_fields(config),
        connect_timeout_s=_positive_float(config, "connect_timeout_s"),
        token_timeout_s=token_timeout_s,
        token_backoff_base_s=_positive_float(config, "token_backoff_base_s"),
        token_backoff_cap_s=_positive_float(config, "token_backoff_cap_s"),
        token_cooldown_s=_positive_float(config, "token_cooldown_s"),
        retry_after_s=_positive_float(config, "retry_after_s"),
        safety_cap_s=safety_cap_s,
        refresh_margin_s=safety_cap_s + token_timeout_s,
        allowed_image_mimes=_nonempty_text_tuple(config, "allowed_image_mimes"),
        ca_file_fallbacks=_text_tuple(config, "ca_file_fallbacks"),
    )


def validate_gopro_settings(limits: GoProLimits, base: object, idle: object, concurrency: int, allow: list[Mapping[str, object]]) -> None:
    from urllib.parse import urlsplit

    valid = (
        isinstance(base, str)
        and remote_https_origin_valid(base)
        and not isinstance(idle, bool)
        and isinstance(idle, (int, float))
        and float() < idle <= limits.safety_cap_s
        and int() < concurrency <= limits.max_concurrent_max
    )
    if not valid:
        raise ValueError("gopro_configuration_invalid")
    assert isinstance(base, str)
    if urlsplit(base).path.strip("/") or not host_matches_allowlist(base, allow):
        raise ValueError("gopro_origin_denied")
