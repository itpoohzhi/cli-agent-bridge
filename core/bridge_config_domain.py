# pyright: strict
"""Чистый домен конфигурации моста (Phase 1 thin blue/green, V-3 Winner).

Без I/O: никаких `os.environ`, filesystem, subprocess, импортов из
`adapters`/`deploy`. Только stdlib. Строит `EffectiveBridgeConfig` слиянием
`defaults < common_env < generation_env`, строгий разбор булева флага и
детерминированный SHA-256 несекретного снимка эффективного окружения.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from core.bridge_env_schema import (
    BridgeEnvError,
    BridgeProfileName,
    ParsedCommonEnv,
    SHARED_ONLY_KEYS,
    is_secret_key,
)

_TRUE_VALUES: Final[frozenset[str]] = frozenset({"true", "1", "yes", "on"})
"""Строгие истинные значения флага (регистр не важен)."""

_FALSE_VALUES: Final[frozenset[str]] = frozenset({"false", "0", "no", "off"})
"""Строгие ложные значения флага (регистр не важен)."""


def parse_bool_flag(raw: str | None, *, default: bool = False, key: str = "") -> bool:
    """Строгий разбор булева флага: `true/1/yes/on` vs `false/0/no/off` (case-insensitive).

    Пустое/`None` значение даёт `default`; любой мусор поднимает
    `BridgeEnvError("INVALID_BOOL", ...)`.
    """
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise BridgeEnvError("INVALID_BOOL", f"invalid boolean for {key!r}: {raw!r}")


@dataclass(frozen=True)
class EffectiveBridgeConfig:
    """Эффективная конфигурация моста: профиль, слияние env, ledger-настройки, несекретный снимок."""

    profile: BridgeProfileName
    managed: bool
    """True, когда был загружен общий env-файл (`BRIDGE_COMMON_ENV_FILE`)."""
    common_env_path: str | None
    common_env_sha256: str | None
    merged_env: tuple[tuple[str, str], ...]
    operation_ledger_path: str | None
    durable_retry_ledger: bool
    non_secret_snapshot_sha256: str
    """Детерминированный SHA-256 по отсортированным несекретным парам эффективного env."""

    def env_dict(self) -> dict[str, str]:
        """Снимок эффективного окружения в виде словаря."""
        return dict(self.merged_env)

    def non_secret_snapshot(self) -> dict[str, str]:
        """Отсортированный несекретный снимок пар (исключая секретные ключи)."""
        return {k: v for k, v in self.merged_env if not is_secret_key(k)}


def _merge_pairs(
    generation_env: Mapping[str, str],
    common_env: ParsedCommonEnv | None,
    common_env_path: str | None,
    defaults: Mapping[str, str] | None,
) -> tuple[dict[str, str], bool, str | None, str | None]:
    """Слияние `defaults < common_env < generation_env`; возвращает пары и managed-флаг."""
    merged: dict[str, str] = {}
    if defaults is not None:
        merged.update(defaults)
    managed = False
    common_path: str | None = common_env_path
    common_sha: str | None = None
    if common_env is not None:
        managed = True
        merged.update(common_env.as_dict())
        common_sha = common_env.sha256
        for key in SHARED_ONLY_KEYS:
            if key in generation_env:
                raise BridgeEnvError(
                    "GENERATION_OVERRIDE_FORBIDDEN",
                    f"generation plist must not override shared-only key {key!r} when common env is active",
                )
    merged.update(generation_env)
    return merged, managed, common_path, common_sha


def merge_bridge_env(
    *,
    profile: BridgeProfileName,
    generation_env: Mapping[str, str],
    common_env: ParsedCommonEnv | None,
    common_env_path: str | None = None,
    defaults: Mapping[str, str] | None = None,
) -> EffectiveBridgeConfig:
    """Слияние окружения моста (чистая функция, без I/O).

    Legacy (`common_env is None`): `defaults < generation_env`, `managed=False`,
    `durable_retry_ledger` парсится с `default=False`.

    Managed thin blue/green (`common_env is not None`): отклоняет переопределение
    shared-only ключей поколением (`GENERATION_OVERRIDE_FORBIDDEN`); приоритет
    `defaults < common_env < generation_env`; `durable_retry_ledger` строго (default
    `False`); Phase 1 invariant (`OPEN-01`, `CLM-04`) — для agy при
    `durable_retry_ledger is True` поднимается `AGY_DURABLE_LEDGER_UNSUPPORTED_PHASE1`.
    Несекретный снимок — SHA-256 по отсортированным несекретным парам.
    """
    merged, managed, common_path, common_sha = _merge_pairs(
        generation_env, common_env, common_env_path, defaults
    )

    ledger_path = merged.get("BRIDGE_OPERATION_LEDGER_PATH")
    durable_raw = merged.get("BRIDGE_DURABLE_RETRY_LEDGER")
    durable = parse_bool_flag(durable_raw, default=False, key="BRIDGE_DURABLE_RETRY_LEDGER")
    if profile == "agy" and durable:
        raise BridgeEnvError(
            "AGY_DURABLE_LEDGER_UNSUPPORTED_PHASE1",
            "agy durable retry ledger is not supported in Phase 1 thin blue/green",
        )

    snapshot_items = tuple(sorted((k, v) for k, v in merged.items() if not is_secret_key(k)))
    snapshot_bytes = "\n".join(f"{k}={v}" for k, v in snapshot_items).encode("utf-8")
    snapshot_sha = hashlib.sha256(snapshot_bytes).hexdigest()

    return EffectiveBridgeConfig(
        profile=profile,
        managed=managed,
        common_env_path=common_path,
        common_env_sha256=common_sha,
        merged_env=tuple(sorted(merged.items())),
        operation_ledger_path=ledger_path,
        durable_retry_ledger=durable,
        non_secret_snapshot_sha256=snapshot_sha,
    )
