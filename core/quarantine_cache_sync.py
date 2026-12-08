"""Единые транспортные ключи и зеркало активного карантина в quota cache."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, cast


class QuotaCache(Protocol):
    """Минимальный контракт записи квотного запрета."""

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None: ...


def canonical_transport(transport: str) -> str:
    """HTTP-маршрут и адаптер используют одну транспортную пару."""
    return transport.removesuffix("-bridge-http")


def cooldown_floor() -> float:
    """Настраиваемая нижняя граница TTL зеркала и legacy Retry-After."""
    return max(0.0, float(os.environ.get("BRIDGE_QUOTA_CACHE_MIN_TTL_S", "60")))


_LOGGER = logging.getLogger(__name__)
_mirror_failures = 0
_FAILURE_LOCK = threading.Lock()


def get_mirror_failure_count() -> int:
    """Возвращает число неудачных записей файлового зеркала."""
    with _FAILURE_LOCK:
        return _mirror_failures


def _expiry(value: object) -> int | float | None:
    if not isinstance(value, dict):
        return None
    expires = cast(dict[str, object], value).get("expires_at")
    return expires if isinstance(expires, (int, float)) and not isinstance(expires, bool) else None


def _live_entries(path: Path, now: float) -> dict[str, object]:
    try:
        data = cast(object, json.loads(path.read_bytes()))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("quota cache must contain an object")
    return {k: v for k, v in cast(dict[str, object], data).items()
            if (expires := _expiry(v)) is None or not expires <= now}


def _replace_entries(path: Path, entries: dict[str, object]) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", delete=False,
        ) as stream:
            temporary = stream.name
            os.fchmod(stream.fileno(), 0o600)
            json.dump(entries, stream)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _record_file_429(path: Path, scope: str, ttl_s: float, reason: str, now: float) -> None:
    """Сериализует весь read-modify-replace через постоянный lock-файл."""
    global _mirror_failures
    try:
        lock_path = path.with_name(path.name + ".lock")
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            entries = _live_entries(path, now)
            expires = _expiry(entries.get(scope)) or 0
            entries[scope] = {"expires_at": max(expires, now + ttl_s), "reason": reason}
            _replace_entries(path, entries)
    except (OSError, ValueError) as exc:
        with _FAILURE_LOCK:
            _mirror_failures += 1
        _LOGGER.warning("quota cache mirror failed for %s: %s", scope, exc)


def mirror_quarantine(
    key: str, record: Mapping[str, object] | None, now: float, mode: str,
    cache: QuotaCache | None = None,
) -> None:
    """Зеркалирует только действующий enforcing-карантин, сохраняя изоляцию пути."""
    if mode != "enforcing" or record is None or record.get("state") != "QUARANTINE":
        return
    until = record.get("quarantine_until")
    if not isinstance(until, (int, float)) or until <= now:
        return
    model, transport = key.split("|", 1)
    scope, ttl_s = f"{model}@{canonical_transport(transport)}", max(cooldown_floor(), until - now)
    path = os.environ.get("BRIDGE_QUOTA_CACHE_PATH")
    if cache is None and not path:
        for name in ("__main__", "server"):
            cache = getattr(sys.modules.get(name), "_QUOTA_CB_CACHE", None)
            if cache is not None:
                break
    if cache is not None:
        cache.record_429(scope, ttl_s, "quarantine_v2")
    else:
        _record_file_429(Path(path or "/tmp/cli-agent-bridge-429-cache.json"), scope, ttl_s, "quarantine_v2", now)
