"""Единые транспортные ключи и зеркало активного карантина в quota cache."""
from __future__ import annotations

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
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from core.quarantine_v2_format import safe_peek
from core.quarantine_v2_writer_gate import GateLayer, SqStoreBoundError, refuse_bound_cache, refuse_bound_process, refuse_bound_store

_Observe = Callable[[], tuple[float, float | None] | None]
_Admit = Callable[[Path, Mapping[str, object]], None]
_SAFE_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
_MIRROR_ERRORS = (OSError, ValueError, RuntimeError, SqStoreBoundError)

class QuotaCache(Protocol):
    """Минимальный контракт записи квотного запрета."""
    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None: ...

@dataclass(frozen=True, slots=True)
class _FileTarget:
    path: Path
    scope: str

@dataclass(frozen=True, slots=True)
class _WriteRequest:
    reason: str
    now: float
    observe: _Observe
    fenced: bool

@dataclass(frozen=True, slots=True)
class _MirrorDispatchRequest:
    scope: str
    cache: QuotaCache | None
    write: _WriteRequest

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
_b10_refusals = 0
_FAILURE_LOCK = threading.Lock()
_MIRROR_ORDER_LOCK = threading.Lock()
_MEM_MIRROR_VERSION: dict[tuple[int, str], tuple[float, QuotaCache]] = {}

def get_mirror_failure_count() -> int:
    """Возвращает число неудачных записей файлового зеркала."""
    with _FAILURE_LOCK:
        return _mirror_failures

def get_b10_refusal_count() -> int:
    """Возвращает число отказов B-10 (подмножество неудач зеркала)."""
    with _FAILURE_LOCK:
        return _b10_refusals

def _expiry(value: object) -> int | float | None:
    if not isinstance(value, dict):
        return None
    expires = cast(dict[str, object], value).get("expires_at")
    return expires if isinstance(expires, (int, float)) and not isinstance(expires, bool) else None

def _require_trusted(fd: int, what: str) -> None:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 or st.st_mode & 0o077:
        raise PermissionError(f"untrusted {what}")

def _live_entries(path: Path, now: float, admit: _Admit | None = None) -> dict[str, object]:
    try:
        fd = os.open(path, os.O_RDONLY | _SAFE_FLAGS)
    except FileNotFoundError:
        if admit is not None:
            admit(path, {})
        return {}
    try:
        with os.fdopen(fd, "rb") as stream:
            _require_trusted(stream.fileno(), "quota cache file")
            data = cast(object, json.load(stream))
        if not isinstance(data, dict):
            raise ValueError("quota cache must contain an object")
    except ValueError as exc:
        if admit is None:
            raise
        raise SqStoreBoundError("store_unreadable", GateLayer.STORE_UNREADABLE) from exc
    if admit is not None:
        admit(path, cast("dict[str, object]", data))
    return {k: v for k, v in cast("dict[str, object]", data).items() if (expires := _expiry(v)) is None or not expires <= now}
_DEFAULT_LIVE_ENTRIES = _live_entries

def _open_lock_fd(lock_path: Path) -> int:
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | _SAFE_FLAGS, 0o600)
    try:
        _require_trusted(fd, "quota cache lock file")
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
        except BlockingIOError as exc:  # EAGAIN/EWOULDBLOCK
            if (remaining := deadline - time.monotonic()) <= 0:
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
    global _mirror_failures, _b10_refusals
    with _FAILURE_LOCK:
        _mirror_failures += 1
        _b10_refusals += int(isinstance(exc, SqStoreBoundError))
    _LOGGER.warning("quota cache mirror failed for %s: %s", scope, exc)

def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None

def _observation(key: str, record: Mapping[str, object] | None, now: float,
                 state_dir: Path | None, version: float | None) -> tuple[float, float | None] | None:
    fresh = safe_peek(state_dir, key, read_only=True) if state_dir is not None else record
    if fresh is None or fresh.get("state") != "QUARANTINE":
        return None
    until = _number(fresh.get("quarantine_until"))
    revision = _number(version if version is not None and state_dir is None else fresh.get("last_event_at"))
    return (until, revision) if until is not None and until > now else None

def _write_file_429(target: _FileTarget, req: _WriteRequest) -> None:
    """Гейт B-10 и refresh/read-modify-replace через постоянный lock-файл."""
    try:
        refuse_bound_process(os.environ)
        real_path = Path(os.path.realpath(target.path.parent)) / target.path.name
        fd = _open_lock_fd(real_path.with_name(real_path.name + ".lock"))
        try:
            _acquire_lock(fd)
            entries = (_live_entries(real_path, req.now, lambda p, d: refuse_bound_store(p, d, os.environ))
                       if _live_entries is _DEFAULT_LIVE_ENTRIES else _live_entries(real_path, req.now))
            if (observation := req.observe()) is None:
                return
            until, version = observation
            old = cast("dict[str, object]", raw) if isinstance(raw := entries.get(target.scope), dict) else {}
            previous = _number(old.get("mirror_version"))
            if old.get("reason") == "quarantine_v2":
                if req.fenced and previous is not None and (version is None or previous > version):
                    return
            elif (_expiry(old) or 0) > until:
                return
            entries[target.scope] = {"expires_at": until, "reason": req.reason,
                                     **({} if version is None else {"mirror_version": version})}
            _replace_entries(real_path, entries)
        finally:
            os.close(fd)
    except _MIRROR_ERRORS as exc:
        _record_mirror_failure(target.scope, exc)

def _record_file_429(path: Path, scope: str, ttl_s: float, reason: str, now: float,
                     observe: _Observe | None = None, fenced: bool = True) -> None:
    _write_file_429(_FileTarget(path, scope), _WriteRequest(reason, now, observe or (lambda: (now + ttl_s, None)), fenced))

def _record_memory_429(cache: QuotaCache, scope: str, now: float, observe: _Observe, fenced: bool = True) -> None:
    try:
        refuse_bound_process(os.environ)
        refuse_bound_cache(cache, os.environ)
        with _MIRROR_ORDER_LOCK:
            if (observation := observe()) is None:
                return
            until, version = observation
            cache_key = (id(cache), scope)
            previous = _MEM_MIRROR_VERSION.get(cache_key)
            if fenced and previous is not None and (version is None or previous[0] > version):
                return
            cache.record_429(scope, until - now, "quarantine_v2")
            if version is not None:
                _MEM_MIRROR_VERSION[cache_key] = (version, cache)
    except _MIRROR_ERRORS as exc:
        _record_mirror_failure(scope, exc)

def _dispatch_mirror(req: _MirrorDispatchRequest) -> None:
    """Гейт процесса до выбора ветки, затем запись в memory- или файловое зеркало."""
    try:
        refuse_bound_process(os.environ)
    except _MIRROR_ERRORS as exc:
        return _record_mirror_failure(req.scope, exc)
    path, cache, write = os.environ.get("BRIDGE_QUOTA_CACHE_PATH"), req.cache, req.write
    if cache is None and not path:
        cache = next((c for n in ("__main__", "server") if (c := getattr(sys.modules.get(n), "_QUOTA_CB_CACHE", None)) is not None), None)
    if cache is not None:
        return _record_memory_429(cache, req.scope, write.now, write.observe, write.fenced)
    file_path = Path(path or "/tmp/cli-agent-bridge-429-cache.json")
    _record_file_429(file_path, req.scope, 0, write.reason, write.now, write.observe, write.fenced)

def mirror_quarantine(key: str, record: Mapping[str, object] | None, now: float, mode: str,
                      cache: QuotaCache | None = None, state_dir: Path | None = None, version: float | None = None) -> None:
    """Публикует свежий карантин под блокировкой соответствующего зеркала."""
    if mode != "enforcing" or (state_dir is None and _observation(key, record, now, None, version) is None):
        return
    model, transport = key.split("|", 1)
    write = _WriteRequest("quarantine_v2", now, lambda: _observation(key, record, now, state_dir, version), state_dir is None)
    _dispatch_mirror(_MirrorDispatchRequest(f"{model}@{canonical_transport(transport)}", cache, write))
