"""Безопасная диагностика причин сбоя компиляции каталога (только stdlib)."""

from __future__ import annotations

import json

# Закрытый список допустимых кодов причин (исключает утечку путей и секретов в логи).
_ALLOWED_CAUSE_CODES: frozenset[str] = frozenset(
    {
        # Коды ManifestError
        "yaml_unavailable",
        "provider_yaml_invalid",
        "provider_argv_placeholder_invalid",
        "provider_argv_value_invalid",
        # Коды CompileError
        "header_invalid",
        "header_key_unknown",
        "schema_version_invalid",
        "header_unreadable",
        "provider_bridge_missing",
        # Безопасные коды стандартной библиотеки
        "file_not_found",
        "permission_denied",
        "json_decode_error",
    }
)


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Собирает цепочку исключений от внешнего к глубочайшему с защитой от циклов."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        next_exc = current.__cause__
        if next_exc is None:
            next_exc = current.__context__
        current = next_exc
    return chain


def _deepest_allowed_slug(chain: list[BaseException]) -> str | None:
    """Ищет самое глубокое исключение в цепочке с разрешённым строковым `.slug`."""
    for item in reversed(chain):
        slug: object = getattr(item, "slug", None)
        if isinstance(slug, str) and slug and slug in _ALLOWED_CAUSE_CODES:
            return slug
    return None


def _leaf_cause_code(leaf: BaseException) -> str:
    """Возвращает безопасный код причины по типу глубочайшего исключения (без `str(leaf)`)."""
    if isinstance(leaf, ImportError) and getattr(leaf, "name", None) == "yaml":
        return "yaml_unavailable"
    if isinstance(leaf, FileNotFoundError):
        return "file_not_found"
    if isinstance(leaf, PermissionError):
        return "permission_denied"
    if isinstance(leaf, json.JSONDecodeError):
        return "json_decode_error"
    return type(leaf).__name__


def root_cause_code(exc: BaseException) -> str:
    """Извлекает безопасный код первопричины сбоя компиляции без текста исключения."""
    chain = _exception_chain(exc)
    slug = _deepest_allowed_slug(chain)
    if slug is not None:
        return slug
    return _leaf_cause_code(chain[-1])
