"""Классификация временной блокировки DuckDB-файла другим процессом."""

from __future__ import annotations

_LOCK_CONFLICT_MARKERS = ("Could not set lock on file", "Conflicting lock is held")


class BackendLockedError(RuntimeError):
    """DuckDB-файл временно заблокирован другим процессом; открытие можно повторить."""


def is_lock_conflict_error(exc: BaseException) -> bool:
    text = str(exc)
    return any(marker in text for marker in _LOCK_CONFLICT_MARKERS)


def maybe_raise_locked(exc: BaseException, reason: str) -> None:
    if is_lock_conflict_error(exc):
        raise BackendLockedError(reason) from exc
