# pyright: strict
"""Чистая схема ключей общего env-профиля моста (BND-001, Phase 1 thin blue/green).

Доменный слой без I/O: никаких `os.environ`, filesystem, subprocess, импортов из
`adapters`/`deploy`. Только stdlib. Конечные множества ключей, строгий построчный
разбор байтов общего env-файла (`KEY=<JSON-string>`) и иммутабельный результат.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, cast

MAX_COMMON_ENV_BYTES: Final[int] = 65536
"""Жёсткий потолок размера общего env-файла в байтах (64 КиБ)."""

MAX_COMMON_ENV_KEYS: Final[int] = 128
"""Жёсткий потолок числа записей общего env-файла."""

BridgeProfileName = Literal["hub", "agy"]
"""Имя профиля моста: `hub` (:9882) или `agy` (:9887)."""

_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
"""Ключ: заглавная буква, затем 1..63 символа из [A-Z0-9_]; всего 2..64."""

FORBIDDEN_COMMON_KEYS: Final[frozenset[str]] = frozenset({
    "PATH", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
    "PYTHONPATH", "PYTHONSTARTUP", "HOME", "SHELL", "USER", "TMPDIR", "ENV", "BASH_ENV",
})
"""Ключи, никогда не допустимые в общем env-файле (системные/служебные)."""

_SQ_PATH_KEYS: Final[frozenset[str]] = frozenset({
    "BRIDGE_QUOTA_CACHE_PATH", "BRIDGE_SQ_CHECKPOINT_PATH",
})

GENERATION_ONLY_KEYS: Final[frozenset[str]] = frozenset({
    *_SQ_PATH_KEYS,
    "BRIDGE_COMMON_ENV_FILE", "BRIDGE_PORT", "BRIDGE_STATE_DIR", "BRIDGE_WORKSPACE",
    "AGY_BRIDGE_PORT", "AGY_BRIDGE_WORKSPACE", "AGY_WORKSPACE", "AGY_BRIDGE_ROOT",
    "AGY_BRIDGE_CLEAN_HOME", "BRIDGE_GENERATION", "BRIDGE_RUNTIME_RECEIPT_PATH",
    "AGY_BRIDGE_DYNAMIC_CONFIG_PATH",
})
"""Поколенческие ключи: задаются в plist поколения и НЕ входят в общий env-файл."""

SHARED_ONLY_KEYS: Final[frozenset[str]] = frozenset({
    "BRIDGE_OPERATION_LEDGER_PATH", "BRIDGE_DURABLE_RETRY_LEDGER",
})
"""Ключи только общего env-файла; поколение не вправе их переопределять."""

SECRET_KEY_PATTERNS: Final[tuple[str, ...]] = (
    "BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY", "AGY_BRIDGE_KEY", "FACTORY_API_KEY",
    "BRIDGE_API_KEY", "INTERNAL_SERVICE_KEY", "META_API_KEY", "API_KEY",
    "_KEY", "_TOKEN", "_SECRET", "_PASSWORD",
)
"""Шаблоны секретных имён: точные имена и суффиксы (`*_KEY`, `*_TOKEN`, ...)."""

_SECRET_EXACT_NAMES: Final[frozenset[str]] = frozenset({
    "BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY", "AGY_BRIDGE_KEY", "FACTORY_API_KEY",
    "BRIDGE_API_KEY", "INTERNAL_SERVICE_KEY", "META_API_KEY", "API_KEY",
})
"""Точные секретные имена (не интерпретируются как суффикс)."""

_SECRET_SUFFIXES: Final[tuple[str, ...]] = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
"""Секретные суффиксы: имя, оканчивающееся на один из них, — секретное."""

SQ_THRESHOLD_ENV_DEFAULTS: Final[Mapping[str, str]] = MappingProxyType({
    "BRIDGE_SQ_WORKER_INTERVAL_S": "1.0",
    "BRIDGE_SQ_OLDEST_UNACKED_FAIL_CLOSED_S": "3.0",
    "BRIDGE_SQ_FLOCK_TIMEOUT_S": "0.5",
    "BRIDGE_SQ_CUTOVER_BUDGET_S": "10.0",
    "BRIDGE_SQ_MAX_PAIRS": "128",
})
SQ_THRESHOLD_ENV_KEYS: Final[frozenset[str]] = frozenset(SQ_THRESHOLD_ENV_DEFAULTS)

HUB_ALLOWED_COMMON_KEYS: Final[frozenset[str]] = frozenset({
    *SQ_THRESHOLD_ENV_KEYS,
    "BRIDGE_SLIDING_QUARANTINE_RESPECT_QUOTA_SIGNAL",
    "BRIDGE_SLIDING_QUARANTINE_QUOTA_CEILING_MAX_S",
    "BRIDGE_OPERATION_LEDGER_PATH", "BRIDGE_DURABLE_RETRY_LEDGER",
    "BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB", "BRIDGE_EXIT_TIMEOUT_S",
    "BRIDGE_MAX_CONCURRENT", "BRIDGE_MAX_HTTP_CONNECTIONS",
    "BRIDGE_NONSTREAM_FIRST_PROGRESS_TIMEOUT_S", "BRIDGE_INSTR_LIMIT",
    "BRIDGE_DYNAMIC_CONFIG_PATH", "AGY_CLI_BIN",
    "AGY_RESIDENT_MAX_SLOTS", "AGY_RESIDENT_MAX_RSS_MB",
    "BRIDGE_HUB_MULTI_KEY_AUTH_ENABLED", "BRIDGE_HUB_EXTRA_AUTH_KEYS",
})
"""Явный allowlist hub-профиля: безопасные несекретные ключи поверх префиксов."""

AGY_ALLOWED_COMMON_KEYS: Final[frozenset[str]] = frozenset({
    *SQ_THRESHOLD_ENV_KEYS,
    "BRIDGE_OPERATION_LEDGER_PATH", "BRIDGE_DURABLE_RETRY_LEDGER",
    "BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB", "AGY_RESIDENT_MAX_RSS_MB",
    "BRIDGE_EXIT_TIMEOUT_S", "BRIDGE_MAX_CONCURRENT", "BRIDGE_MAX_HTTP_CONNECTIONS",
    "BRIDGE_NONSTREAM_FIRST_PROGRESS_TIMEOUT_S", "BRIDGE_INSTR_LIMIT",
    "BRIDGE_DYNAMIC_CONFIG_PATH", "AGY_CLI_BIN",
})
"""Явный allowlist agy-профиля: безопасные несекретные ключи поверх префиксов."""

_HUB_ALLOWED_PREFIXES: Final[tuple[str, ...]] = ("BRIDGE_", "DROID_DSH_BRIDGE_")
"""Допустимые префиксы безопасных несекретных ключей hub-профиля."""

_AGY_ALLOWED_PREFIXES: Final[tuple[str, ...]] = ("AGY_", "BRIDGE_")
"""Допустимые префиксы безопасных несекретных ключей agy-профиля."""


class BridgeEnvError(ValueError):
    """Строгая ошибка домена схемы env: машинный `.code` + человекочитаемый `.message`."""

    code: str
    message: str

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def validate_quarantine_v2_binding(env: Mapping[str, str]) -> None:
    """B-10: запретить вторую запись из V2 при привязке хранилища SQ."""
    truthy = {"1", "true", "yes", "on"}
    if env.get("BRIDGE_QUARANTINE_V2_ENABLED", "").strip().lower() not in truthy:
        return
    # Приоритет имён совпадает с sq_config_adapter.
    enabled = env.get("BRIDGE_SLIDING_QUARANTINE_ENABLED", env.get("BRIDGE_SQ_ENABLED", ""))
    if enabled.strip().lower() in truthy or not _SQ_PATH_KEYS.isdisjoint(env):
        raise BridgeEnvError(
            "QUARANTINE_V2_FILE_WRITER_FORBIDDEN",
            "BRIDGE_QUARANTINE_V2_ENABLED conflicts with SQ storage binding",
        )


def is_secret_key(key: str) -> bool:
    """Секретный ли ключ: точное имя из `_SECRET_EXACT_NAMES` или секретный суффикс."""
    if key in _SECRET_EXACT_NAMES:
        return True
    return key.endswith(_SECRET_SUFFIXES)


def _is_allowed_key(key: str, profile: BridgeProfileName) -> bool:
    """Допустим ли ключ: безопасный префикс профиля + не запрещён/не поколенческий/не секретный.

    Allowlist широкий и безопасный: любой несекретный ключ с префиксом профиля
    (`hub`: `BRIDGE_*`, `DROID_DSH_BRIDGE_*`, плюс канонический `AGY_CLI_BIN`;
    `agy`: `AGY_*`, `BRIDGE_*`) допустим. `HUB_ALLOWED_COMMON_KEYS` и
    `AGY_ALLOWED_COMMON_KEYS` остаются экспортируемыми каноническими множествами
    известных ключей профилей.
    """
    if key in FORBIDDEN_COMMON_KEYS or key in GENERATION_ONLY_KEYS:
        return False
    if is_secret_key(key):
        return False
    if profile == "hub":
        return key.startswith(_HUB_ALLOWED_PREFIXES) or key in HUB_ALLOWED_COMMON_KEYS
    return key.startswith(_AGY_ALLOWED_PREFIXES) or key in AGY_ALLOWED_COMMON_KEYS


def _validate_key(key: str, profile: BridgeProfileName) -> None:
    """Проверка ключа: формат regex, принадлежность и допустимость для профиля."""
    if not _KEY_RE.fullmatch(key):
        raise BridgeEnvError("INVALID_KEY", f"key does not match {_KEY_RE.pattern!r}: {key!r}")
    if key in FORBIDDEN_COMMON_KEYS:
        raise BridgeEnvError("FORBIDDEN_KEY", f"forbidden common key: {key}")
    if key in GENERATION_ONLY_KEYS:
        raise BridgeEnvError("GENERATION_ONLY_KEY", f"generation-only key in common env: {key}")
    if is_secret_key(key):
        raise BridgeEnvError("SECRET_KEY_FORBIDDEN", f"secret key forbidden in common env: {key}")
    if not _is_allowed_key(key, profile):
        raise BridgeEnvError("DISALLOWED_KEY", f"key not allowed for profile {profile!r}: {key!r}")


@dataclass(frozen=True)
class ParsedCommonEnv:
    """Иммутабельный результат разбора: отсортированные пары `entries` + `sha256`."""

    entries: tuple[tuple[str, str], ...]
    sha256: str

    def as_dict(self) -> dict[str, str]:
        """Снимок пар в виде словаря (ключи уникальны)."""
        return dict(self.entries)


def parse_common_env(raw_bytes: bytes, *, profile: BridgeProfileName) -> ParsedCommonEnv:
    """Строгий разбор байтов общего env-файла (чистая функция, без I/O).

    - размер не более `MAX_COMMON_ENV_BYTES`; строгое UTF-8 декодирование;
    - пропуск пустых строк и полнострочных комментариев `#`;
    - каждая непустая строка обязана быть строгой `KEY=<JSON-string>`;
    - ключ по `_KEY_RE`, дубликаты запрещены (`DUPLICATE_KEY`);
    - значение — JSON-строка (иные типы — ошибка), без `\\x00`/`\\n`/`\\r`;
    - запрещённые/поколенческие/секретные/вне-allowlist ключи отклоняются;
    - не более `MAX_COMMON_ENV_KEYS` записей.

    Возвращает отсортированные по ключу пары и SHA-256 исходных байтов.
    """
    size = len(raw_bytes)
    if size > MAX_COMMON_ENV_BYTES:
        raise BridgeEnvError("ENV_TOO_LARGE", f"common env size {size} exceeds {MAX_COMMON_ENV_BYTES} bytes")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BridgeEnvError("INVALID_UTF8", f"common env is not strict UTF-8: {exc}") from exc

    entries = _parse_common_entries(text, profile)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return ParsedCommonEnv(entries=entries, sha256=digest)


def _parse_common_entries(text: str, profile: BridgeProfileName) -> tuple[tuple[str, str], ...]:
    seen: dict[str, str] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, raw_val = stripped.partition("=")
        if not sep or not key or not raw_val:
            raise BridgeEnvError("MALFORMED_LINE", f"line {lineno}: expected strict KEY=<JSON-string>, got {line!r}")
        if key.startswith("export ") or key != key.strip():
            raise BridgeEnvError("MALFORMED_LINE", f"line {lineno}: export/padding not allowed: {line!r}")
        if ";" in raw_val or "`" in raw_val or "$(" in raw_val:
            raise BridgeEnvError("MALFORMED_LINE", f"line {lineno}: shell expansion/junk forbidden: {line!r}")
        _validate_key(key, profile)
        if key in seen:
            raise BridgeEnvError("DUPLICATE_KEY", f"line {lineno}: duplicate key {key!r}")
        try:
            parsed: object = cast(object, json.loads(raw_val))
        except json.JSONDecodeError as exc:
            raise BridgeEnvError("INVALID_JSON_VALUE", f"line {lineno}: {key!r}: {exc}") from exc
        if not isinstance(parsed, str):
            raise BridgeEnvError("INVALID_VALUE_TYPE", f"line {lineno}: {key!r} value must be JSON string, got {type(parsed).__name__}")
        if "\x00" in parsed or "\n" in parsed or "\r" in parsed:
            raise BridgeEnvError("CONTROL_CHAR", f"line {lineno}: {key!r} contains control char")
        seen[key] = parsed

    if len(seen) > MAX_COMMON_ENV_KEYS:
        raise BridgeEnvError("TOO_MANY_KEYS", f"common env has {len(seen)} keys, limit is {MAX_COMMON_ENV_KEYS}")
    return tuple(sorted(seen.items()))
