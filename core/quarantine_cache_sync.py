"""Единые транспортные ключи и зеркало активного карантина в quota cache."""
from __future__ import annotations

import errno
import fcntl
import json
import logging
import math
import os
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol, cast

from core.quarantine_v2_format import safe_peek


class QuotaCache(Protocol):
    """Минимальный контракт записи квотного запрета."""

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None: ...

def canonical_transport(transport: str) -> str:
    """HTTP-маршрут и адаптер используют одну транспортную пару."""
    return transport.removesuffix("-bridge-http")

def cooldown_floor() -> float:
    """Настраиваемая нижняя граница upstream reset TTL и legacy Retry-After."""
    return _nonnegative_env("BRIDGE_QUOTA_CACHE_MIN_TTL_S", 60.0)

def _nonnegative_env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
        if math.isfinite(value) and value >= 0:
            return value
    except ValueError:
        pass
    _LOGGER.warning("invalid %s; using default %s", name, default)
    return default

def _lock_timeout_s() -> float:
    return _nonnegative_env("BRIDGE_QUOTA_CACHE_LOCK_TIMEOUT_S", 0.5)


_LOGGER = logging.getLogger(__name__)
_mirror_failures = 0
_FAILURE_LOCK = threading.Lock()
_MIRROR_ORDER_LOCK = threading.Lock()
_MEM_MIRROR_VERSION: dict[tuple[int, str], tuple[float, QuotaCache]] = {}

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
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_nlink != 1 or (st.st_mode & 0o077)):
            raise PermissionError("untrusted quota cache file")
        data = cast(object, json.load(stream))
    if not isinstance(data, dict):
        raise ValueError("quota cache must contain an object")
    return {k: v for k, v in cast(dict[str, object], data).items()
            if (expires := _expiry(v)) is None or not expires <= now}

def _open_lock_fd(lock_path: Path) -> int:
    flags = (os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
    fd = os.open(lock_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_nlink != 1 or st.st_mode & 0o077):
            raise PermissionError("untrusted quota cache lock file")
        return fd
    except BaseException:
        os.close(fd)
        raise

def _acquire_lock(fd: int) -> None:
    deadline = time.monotonic() + _lock_timeout_s()
    poll = _nonnegative_env("BRIDGE_QUOTA_CACHE_LOCK_POLL_INTERVAL_S", 0.02)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if not isinstance(exc, BlockingIOError) and exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("quota cache lock busy") from exc
            time.sleep(min(poll, remaining))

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

def _record_mirror_failure(scope: str, exc: Exception) -> None:
    global _mirror_failures
    with _FAILURE_LOCK:
        _mirror_failures += 1
    _LOGGER.warning("quota cache mirror failed for %s: %s", scope, exc)

def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None

def _observation(
    key: str, record: Mapping[str, object] | None, now: float,
    state_dir: Path | None, version: float | None,
) -> tuple[float, float | None] | None:
    fresh = safe_peek(state_dir, key, read_only=True) if state_dir is not None else record
    if fresh is None or fresh.get("state") != "QUARANTINE":
        return None
    until = _number(fresh.get("quarantine_until"))
    revision = _number(version if version is not None and state_dir is None else fresh.get("last_event_at"))
    return (until, revision) if until is not None and until > now else None

def _record_file_429(
    path: Path, scope: str, ttl_s: float, reason: str, now: float,
    observe: Callable[[], tuple[float, float | None] | None] | None = None, fenced: bool = True,
) -> None:
    """Сериализует refresh/read-modify-replace через постоянный lock-файл."""
    try:
        fd = _open_lock_fd(path.with_name(path.name + ".lock"))
        try:
            _acquire_lock(fd)
            entries = _live_entries(path, now)
            observation = observe() if observe is not None else (now + ttl_s, None)
            if observation is None:
                return
            until, version = observation
            existing = entries.get(scope)
            old = cast(dict[str, object], existing) if isinstance(existing, dict) else {}
            previous = _number(old.get("mirror_version"))
            if old.get("reason") == "quarantine_v2":
                if fenced and previous is not None and (version is None or previous > version):
                    return
            elif (_expiry(old) or 0) > until:
                return
            entry: dict[str, object] = {"expires_at": until, "reason": reason}
            if version is not None:
                entry["mirror_version"] = version
            entries[scope] = entry
            _replace_entries(path, entries)
        finally:
            os.close(fd)
    except (OSError, ValueError, RuntimeError) as exc:
        _record_mirror_failure(scope, exc)

def _record_memory_429(
    cache: QuotaCache, scope: str, now: float,
    observe: Callable[[], tuple[float, float | None] | None], fenced: bool = True,
) -> None:
    try:
        with _MIRROR_ORDER_LOCK:
            observation = observe()
            if observation is None:
                return
            until, version = observation
            cache_key = (id(cache), scope)
            previous = _MEM_MIRROR_VERSION.get(cache_key)
            if fenced and previous is not None and (version is None or previous[0] > version):
                return
            cache.record_429(scope, until - now, "quarantine_v2")
            if version is not None:
                _MEM_MIRROR_VERSION[cache_key] = (version, cache)
    except (OSError, ValueError, RuntimeError) as exc:
        _record_mirror_failure(scope, exc)

def mirror_quarantine(
    key: str, record: Mapping[str, object] | None, now: float, mode: str,
    cache: QuotaCache | None = None, state_dir: Path | None = None, version: float | None = None,
) -> None:
    """Публикует свежий карантин под блокировкой соответствующего зеркала."""
    if mode != "enforcing" or (state_dir is None and _observation(key, record, now, None, version) is None):
        return
    model, transport = key.split("|", 1)
    scope = f"{model}@{canonical_transport(transport)}"
    path = os.environ.get("BRIDGE_QUOTA_CACHE_PATH")
    if cache is None and not path:
        for name in ("__main__", "server"):
            cache = getattr(sys.modules.get(name), "_QUOTA_CB_CACHE", None)
            if cache is not None:
                break
    def observe() -> tuple[float, float | None] | None:
        return _observation(key, record, now, state_dir, version)
    if cache is not None:
        _record_memory_429(cache, scope, now, observe, state_dir is None)
    else:
        _record_file_429(Path(path or "/tmp/cli-agent-bridge-429-cache.json"), scope, 0, "quarantine_v2", now, observe, state_dir is None)
