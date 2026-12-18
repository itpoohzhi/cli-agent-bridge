"""Контракт профиля движка: Hub (мультиадаптерный) vs Single-Adapter (например, agy-bridge).

Определяет, какие переменные окружения несут токен авторизации, какие
V1-возможности доступны на данном профиле и какой закрытый allowlist
заголовков адаптера разрешён к публикации — без обращения к сети и диску.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

__all__ = (
    "ENV_AGY_IN_PROCESS_ENABLED",
    "ENV_ZEN_IN_PROCESS_ENABLED",
    "HUB_ADAPTER_HEADER_ALLOWLIST",
    "AGY_ADAPTER_HEADER_ALLOWLIST",
    "ZEN_ADAPTER_HEADER_ALLOWLIST",
    "SingleAdapterKind",
    "HubProfile",
    "SingleAdapterProfile",
    "EngineProfile",
    "parse_agy_in_process_enabled",
    "parse_zen_in_process_enabled",
    "build_hub_profile",
    "build_single_adapter_profile",
    "resolve_expected_tokens",
    "verify_client_token",
)

ENV_AGY_IN_PROCESS_ENABLED: Final[str] = "BRIDGE_AGY_IN_PROCESS_ENABLED"
ENV_ZEN_IN_PROCESS_ENABLED: Final[str] = "BRIDGE_ZEN_IN_PROCESS_ENABLED"

SingleAdapterKind = Literal["agy", "opencode-zen"]

# Хаб обслуживает несколько адаптеров и не доверяет произвольным заголовкам
# ни одного из них — закрытый allowlist пуст намеренно.
HUB_ADAPTER_HEADER_ALLOWLIST: Final[frozenset[str]] = frozenset()

# Закрытый allowlist безопасных AGY-заголовков: без framing/CORS/cookie/auth,
# без имён класса Server/Date/X-Bridge-*.
AGY_ADAPTER_HEADER_ALLOWLIST: Final[frozenset[str]] = frozenset(
    {"x-agy-request-id", "x-agy-model-fallback", "x-agy-tool-cap"}
)

# Закрытый allowlist безопасных Zen-заголовков (без x-bridge-* и forbidden-имён).
ZEN_ADAPTER_HEADER_ALLOWLIST: Final[frozenset[str]] = frozenset(
    {"x-zen-tool-sanitized", "x-zen-catalog-mode", "x-zen-transport"}
)

_TRUE_TOKENS: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True, slots=True)
class HubProfile:
    """Профиль многоадаптерного хаба (классический `:9882`/`:9887`)."""

    kind: Literal["hub"] = "hub"
    auth_env_keys: tuple[str, ...] = ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY")
    supports_v1_observability: bool = True
    supports_v1_messages: bool = True
    supports_v1_drain: bool = True
    agy_in_process_enabled: bool = False
    zen_in_process_enabled: bool = False
    adapter_header_allowlist: frozenset[str] = HUB_ADAPTER_HEADER_ALLOWLIST


@dataclass(frozen=True, slots=True)
class SingleAdapterProfile:
    """Профиль одиночного адаптерного шлюза (например, agy-bridge)."""

    kind: Literal["single_adapter"] = "single_adapter"
    adapter_kind: SingleAdapterKind = "agy"
    auth_env_keys: tuple[str, ...] = ("AGY_BRIDGE_KEY",)
    supports_v1_observability: bool = False
    supports_v1_messages: bool = False
    supports_v1_drain: bool = True
    adapter_header_allowlist: frozenset[str] = AGY_ADAPTER_HEADER_ALLOWLIST


EngineProfile = HubProfile | SingleAdapterProfile


def parse_agy_in_process_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Fail-closed разбор launch-time флага in-process AGY-адаптера внутри хаба."""
    source: Mapping[str, str] = env if env is not None else {}
    raw = source.get(ENV_AGY_IN_PROCESS_ENABLED, "")
    return raw.strip().lower() in _TRUE_TOKENS


def parse_zen_in_process_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Fail-closed разбор launch-time флага in-process Zen-адаптера внутри хаба."""
    source: Mapping[str, str] = env if env is not None else {}
    raw = source.get(ENV_ZEN_IN_PROCESS_ENABLED, "")
    return raw.strip().lower() in _TRUE_TOKENS


def build_hub_profile(env: Mapping[str, str] | None = None) -> HubProfile:
    """Строит неизменяемый профиль хаба с учётом окружения запуска."""
    return HubProfile(
        agy_in_process_enabled=parse_agy_in_process_enabled(env),
        zen_in_process_enabled=parse_zen_in_process_enabled(env),
    )


def build_single_adapter_profile(adapter_kind: str = "agy") -> SingleAdapterProfile:
    """Строит профиль одиночного адаптера; поддержаны `agy` и `opencode-zen`."""
    if adapter_kind == "agy":
        return SingleAdapterProfile()
    if adapter_kind == "opencode-zen":
        return SingleAdapterProfile(
            adapter_kind="opencode-zen",
            auth_env_keys=("OPENCODE_ZEN_BRIDGE_KEY",),
            supports_v1_observability=False,
            supports_v1_messages=False,
            supports_v1_drain=True,
            adapter_header_allowlist=ZEN_ADAPTER_HEADER_ALLOWLIST,
        )
    raise ValueError(f"unsupported_single_adapter:{adapter_kind}")


def resolve_expected_tokens(profile: EngineProfile, env: Mapping[str, str]) -> tuple[str, ...]:
    """Извлекает непустые токены авторизации строго из ключей профиля.

    `HubProfile` никогда не читает `AGY_BRIDGE_KEY` (даже при включённом
    in-process AGY), а `SingleAdapterProfile("agy")` никогда не читает
    `BRIDGE_KEY` — ключи берутся исключительно из `profile.auth_env_keys`.
    """
    tokens: list[str] = []
    for key in profile.auth_env_keys:
        value = env.get(key, "").strip()
        if value:
            tokens.append(value)
    return tuple(tokens)


def verify_client_token(
    profile: EngineProfile,
    provided_token: str | None,
    expected_tokens: tuple[str, ...],
) -> bool:
    """Константное по времени сравнение токена клиента с ожидаемыми значениями."""
    del profile  # профиль уже учтён на этапе resolve_expected_tokens
    if not provided_token or not expected_tokens:
        return False
    provided_bytes = provided_token.encode("utf-8")
    return any(
        hmac.compare_digest(provided_bytes, expected.encode("utf-8"))
        for expected in expected_tokens
        if expected
    )
