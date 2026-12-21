"""Хелпер мультиключевой авторизации hub-профиля (AD-002, OPEN-01).

Модуль не выполняет I/O, не обращается к сети и не читает os.environ:
окружение передаётся только параметром. Дополнительные ключи действуют
исключительно при явно включённом флаге (fail-closed).
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping

MULTI_KEY_FLAG: str = "BRIDGE_HUB_MULTI_KEY_AUTH_ENABLED"
EXTRA_KEYS_ENV: str = "BRIDGE_HUB_EXTRA_AUTH_KEYS"
BASE_KEY_NAMES: tuple[str, str] = ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY")

_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def is_multi_key_auth_enabled(env: Mapping[str, str]) -> bool:
    """Вернуть True только при явном truthy-значении флага мультиключевой авторизации.

    Допустимые значения: "1", "true", "yes", "on" (регистр не важен, крайние
    пробелы игнорируются). Отсутствие, пустая строка, "0", "false" и любое
    иное значение дают False.
    """
    raw = env.get(MULTI_KEY_FLAG)
    if raw is None:
        return False
    return raw.strip().lower() in _TRUTHY_VALUES


def extra_auth_key_names(env: Mapping[str, str]) -> tuple[str, ...]:
    """Разобрать список дополнительных имён ключей из EXTRA_KEYS_ENV.

    Значение делится по запятой, каждое имя нормализуется (strip, upper),
    пустые элементы отбрасываются, дубликаты удаляются с сохранением порядка.
    Результат не зависит от флага: фильтрация выполняется в auth_key_names.
    """
    raw = env.get(EXTRA_KEYS_ENV, "")
    names: list[str] = []
    for item in raw.split(","):
        name = item.strip().upper()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def auth_key_names(env: Mapping[str, str]) -> tuple[str, ...]:
    """Вернуть имена env-ключей, допустимых для авторизации в hub-профиле.

    Без явно включённого флага возвращает ровно BASE_KEY_NAMES. При включённом
    флаге к базовым именам добавляются дополнительные; базовые имеют приоритет
    и всегда идут первыми, дубликатов нет.
    """
    if not is_multi_key_auth_enabled(env):
        return BASE_KEY_NAMES
    names: list[str] = list(BASE_KEY_NAMES)
    for name in extra_auth_key_names(env):
        if name not in names:
            names.append(name)
    return tuple(names)


def secure_key_matches(provided: str, expected: str) -> bool:
    """Сравнить предъявленный и ожидаемый ключи за постоянное время.

    Использует hmac.compare_digest над UTF-8 байтами (устойчиво к не-ASCII).
    Пустой ожидаемый ключ никогда не совпадает (fail-closed).
    """
    if not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
