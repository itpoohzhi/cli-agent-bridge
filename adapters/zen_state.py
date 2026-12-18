"""Instance-owned состояние адаптера `opencode-zen` (Фаза 4, M-MOD-I4)."""
from __future__ import annotations
import errno
import fcntl
import io
import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast, final
__all__ = [
    "FORBIDDEN_LEGACY_ZEN_MODULES", "ZEN_DENYLIST", "ZEN_DEFAULT_ALIAS_TARGET", "ZEN_DEPRECATED_ALIASES", "ZenModelSpec", "STATIC_FALLBACK_MODELS", "ZenNamespaceLockError", "ZenNamespaceLock", "ZenAdmissionState", "ZenCatalogState", "ZenBreakerState", "ZenLeaseState", "ZenAdapterState",
]
FORBIDDEN_LEGACY_ZEN_MODULES: Final[tuple[str, ...]] = (
    "bridges.opencode_zen_bridge.server", "zen_bridge.adapters.serve_helper_cli", "zen_bridge.adapters.http_upstream", "zen_bridge.adapters.cli_fallback", "zen_catalog", "sync_dsh_models",
)
ZEN_DENYLIST: Final[frozenset[str]] = frozenset({"jev-1.13", "jev-1.13-free", "test", "claude-opus-5-5-backup", "glm-5.3-flash-free"})
ZEN_DEFAULT_ALIAS_TARGET: Final[str] = "deepseek-v4.1-flash-free"
ZEN_DEPRECATED_ALIASES: Final[dict[str, str]] = dict.fromkeys((
    "glm-5.3-flash-free", "minimax-m3.1-flash-free", "longcat-2.5-preview-free", "muse-spark-1.3-contributor-free", "qwen3.6-plus-free", "trinity-large-preview-free", "nemotron-3-super-free", "mimo-v2-pro-free", "mimo-v2-omni-free", "gpt-5-nano", "k2p5"), ZEN_DEFAULT_ALIAS_TARGET)
_MODEL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,63}$")
@dataclass(frozen=True, slots=True)
class ZenModelSpec:
    model_id: str
    display_name: str
    efforts: tuple[str, ...]
    context_length: int
    max_output: int
STATIC_FALLBACK_MODELS: Final[tuple[ZenModelSpec, ...]] = (
    ZenModelSpec("big-pickle", "Big Pickle", (), 160000, 32000), ZenModelSpec("deepseek-v4.1-flash-free", "DeepSeek V4.1 Flash Free", ("low", "high", "max"), 200000, 32000),
    ZenModelSpec("flint-40b-free", "Flint 40B Free", ("low", "medium", "high", "xhigh", "max"), 262144, 65536), ZenModelSpec("mimo-v2.6-flash-free", "MiMo-V2.6-Flash Free", (), 200000, 32000),
    ZenModelSpec("nemotron-3.5-lightning-free", "Nemotron 3.5 Lightning Free", (), 262144, 262144), ZenModelSpec("nemotron-3.5-super-vl-free", "Nemotron 3.5 Super VL Free", ("none", "minimal", "low", "medium", "high", "xhigh"), 1048576, 131072),
    ZenModelSpec("muse-ember-1.1-free", "Muse Ember 1.1 Free", ("minimal", "low", "medium", "high", "xhigh", "max"), 1048576, 270000),
)
class ZenNamespaceLockError(RuntimeError):
    """Другой экземпляр уже держит lock на этом Zen namespace."""
class ZenNamespaceLock:
    def __init__(self, namespace_dir: Path) -> None:
        self._path: Path = namespace_dir / ".zen-namespace.lock"
        self._fh: io.TextIOWrapper | None = None
    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise ZenNamespaceLockError(f"namespace уже занят: {self._path}") from exc
            raise
        self._fh = fh
    def release(self) -> None:
        if (fh := self._fh) is not None:
            self._fh = None
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()
def _fallback_models() -> dict[str, ZenModelSpec]:
    return {s.model_id: s for s in STATIC_FALLBACK_MODELS if s.model_id not in ZEN_DENYLIST}
def _stat_regular_mtime_ns(path: Path) -> int | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_mtime_ns if stat.S_ISREG(st.st_mode) else None
def _read_json_nofollow(path: Path) -> dict[str, object] | None:
    fd = -1
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            parsed = cast("object", json.loads(handle.read().decode("utf-8")))
        return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
def _pos_int(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None
def _parse_model_spec(item: object) -> ZenModelSpec | None:
    if not isinstance(item, dict):
        return None
    e = cast("dict[str, object]", item)
    mid = e.get("id", e.get("model_id"))
    if not isinstance(mid, str) or _MODEL_ID_RE.match(mid) is None or mid in ZEN_DENYLIST:
        return None
    b, c = (cast("dict[str, object]", e["bridge"]) if isinstance(e.get("bridge"), dict) else {}), (cast("dict[str, object]", e["cordis"]) if isinstance(e.get("cordis"), dict) else {})
    ctx, out = _pos_int(b.get("context_length", e.get("context_length", c.get("contextWindow")))), _pos_int(b.get("max_output", e.get("max_output", c.get("maxTokens"))))
    if ctx is None or out is None:
        return None
    rn, re_val = e.get("display_name", e.get("api_name", e.get("name", mid))), e.get("efforts", e.get("effort_values"))
    name = rn.strip() if isinstance(rn, str) and rn.strip() else mid
    efforts = tuple(v for v in cast("list[object]", re_val) if isinstance(v, str)) if isinstance(re_val, list) else ()
    return ZenModelSpec(mid, name, efforts, ctx, out)
def _parse_catalog_payload(payload: dict[str, object]) -> tuple[dict[str, ZenModelSpec], dict[str, str], bool] | None:
    if not isinstance((raw_models := payload.get("models")), list):
        return None
    models = {s.model_id: s for item in cast("list[object]", raw_models) if (s := _parse_model_spec(item)) is not None}
    if not models:
        return None
    aliases = {k: v for k, v in ZEN_DEPRECATED_ALIASES.items() if k not in models}
    if isinstance((ra := payload.get("aliases")), dict):
        aliases.update({k: v for k, v in cast("dict[object, object]", ra).items() if isinstance(k, str) and isinstance(v, str) and k not in models})
    return models, aliases, bool(payload.get("degraded", False))
@dataclass(slots=True)
class ZenAdmissionState:
    """Приём запросов и drain-линеаризация адаптера `opencode-zen`."""
    max_concurrent: int = 128
    active: int = 0
    draining: bool = False
    total_requests: int = 0
    rejected_draining: int = 0
    rejected_overloaded: int = 0
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    def acquire(self, max_concurrent: int | None = None) -> bool:
        with self._lock:
            self.total_requests += 1
            limit = self.max_concurrent if max_concurrent is None else max_concurrent
            if self.draining or self.active >= limit:
                self.rejected_draining += int(self.draining)
                self.rejected_overloaded += int(not self.draining)
                return False
            self.active += 1
            return True
    def release(self) -> None:
        with self._lock:
            self.active = max(0, self.active - 1)
    def begin_drain(self) -> int:
        with self._lock:
            self.draining = True
            return self.active
    def reset(self) -> None:
        with self._lock:
            self.active = self.total_requests = self.rejected_draining = self.rejected_overloaded = 0
            self.draining = False
@dataclass(slots=True)
class ZenCatalogState:
    """Каталог моделей с ленивым `O_NOFOLLOW`-обновлением и fail-closed fallback."""
    catalog_path: Path | None = None
    stat_interval_s: float = 5.0
    models: dict[str, ZenModelSpec] = field(default_factory=_fallback_models)
    aliases: dict[str, str] = field(default_factory=lambda: dict(ZEN_DEPRECATED_ALIASES))
    mode: str = "fallback"
    source: str = "fallback"
    degraded: bool = True
    last_mtime_ns: int = -1
    last_stat_monotonic: float = float("-inf")
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    def _apply_fallback(self, mtime_ns: int = -1) -> None:
        self.models = _fallback_models()
        self.aliases = {k: v for k, v in ZEN_DEPRECATED_ALIASES.items() if k not in self.models}
        self.mode, self.source, self.degraded, self.last_mtime_ns = "fallback", "fallback", True, mtime_ns
    def _load_locked(self, mtime_ns: int | None) -> None:
        payload = _read_json_nofollow(self.catalog_path) if self.catalog_path is not None and mtime_ns is not None else None
        parsed = _parse_catalog_payload(payload) if payload is not None else None
        if parsed is None:
            self._apply_fallback(mtime_ns if mtime_ns is not None else -1)
            return
        self.models, self.aliases, self.degraded = parsed
        self.mode, self.source, self.last_mtime_ns = "dynamic", "file", cast("int", mtime_ns)
    def maybe_reload(self, now: float) -> bool:
        with self._lock:
            if self.catalog_path is None or now - self.last_stat_monotonic < self.stat_interval_s:
                return False
            self.last_stat_monotonic = now
            mtime = _stat_regular_mtime_ns(self.catalog_path)
            if mtime == self.last_mtime_ns or (mtime is None and self.mode == "fallback" and self.last_mtime_ns == -1):
                return False
            self._load_locked(mtime)
            return True
    def reload_now(self) -> dict[str, object]:
        with self._lock:
            self.last_stat_monotonic = time.monotonic()
            self._load_locked(_stat_regular_mtime_ns(self.catalog_path) if self.catalog_path is not None else None)
            return {"ok": True, "source": self.source, "mode": self.mode, "models": sorted(self.models), "aliases": dict(self.aliases), "degraded": self.degraded}
    def resolve_model(self, requested: str) -> tuple[str | None, bool]:
        with self._lock:
            mid = requested.strip()
            if mid in self.models:
                return mid, False
            target = self.aliases.get(mid) or ZEN_DEPRECATED_ALIASES.get(mid)
            if target is None:
                return None, False
            if target in self.models:
                return target, True
            if ZEN_DEFAULT_ALIAS_TARGET in self.models:
                return ZEN_DEFAULT_ALIAS_TARGET, True
            return (sorted(self.models)[0], True) if self.models else (None, False)
    def reset(self) -> None:
        with self._lock:
            self._apply_fallback(-1)
            self.last_stat_monotonic = float("-inf")
@dataclass(slots=True)
class ZenBreakerState:
    """Circuit breaker и ProxyRack 429 cooldown tracker экземпляра адаптера."""
    fail_threshold: int = 1_000_000
    reset_s: float = 1.0
    failures: int = 0
    opened_at: float | None = None
    proxy_cooldowns: dict[str, float] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    def record_failure(self, now: float) -> bool:
        with self._lock:
            self.failures += 1
            tripped = self.failures >= max(1, self.fail_threshold)
            self.opened_at = now if tripped else self.opened_at
            return tripped
    def record_success(self) -> None:
        with self._lock:
            self.failures, self.opened_at = 0, None
    def is_open(self, now: float) -> bool:
        with self._lock:
            if self.opened_at is not None and now - self.opened_at >= self.reset_s:
                self.opened_at, self.failures = None, 0
            return self.opened_at is not None
    def quarantine_proxy(self, proxy_id: str, cooldown_s: float, now: float) -> float:
        with self._lock:
            until = now + max(0.0, cooldown_s)
            self.proxy_cooldowns[proxy_id] = max(self.proxy_cooldowns.get(proxy_id, 0.0), until)
            return self.proxy_cooldowns[proxy_id]
    def is_proxy_quarantined(self, proxy_id: str, now: float) -> bool:
        with self._lock:
            until = self.proxy_cooldowns.get(proxy_id)
            quarantined = until is not None and now < until
            if until is not None and not quarantined:
                _ = self.proxy_cooldowns.pop(proxy_id, None)
            return quarantined
    def reset(self) -> None:
        with self._lock:
            self.failures, self.opened_at = 0, None
            self.proxy_cooldowns.clear()
@dataclass(slots=True)
class ZenLeaseState:
    """Учёт активных PGID-аренд и сессий экземпляра адаптера."""
    sessions: dict[str, str] = field(default_factory=dict)
    leases: dict[str, int] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    def register_lease(self, lease_id: str, pgid: int, session_id: str | None = None) -> None:
        with self._lock:
            self.leases[lease_id] = pgid
            if session_id is not None:
                self.sessions[lease_id] = session_id
    def release_lease(self, lease_id: str) -> int | None:
        with self._lock:
            _ = self.sessions.pop(lease_id, None)
            return self.leases.pop(lease_id, None)
    def active_pgids(self) -> frozenset[int]:
        with self._lock:
            return frozenset(self.leases.values())
    def reset(self) -> None:
        with self._lock:
            self.sessions.clear()
            self.leases.clear()
@final
class ZenAdapterState:
    """Корневой держатель всех 4 субконтейнеров состояния одного экземпляра Zen."""
    def __init__(self, instance_id: str, namespace_dir: Path, *, catalog_path: Path | None = None, max_concurrent: int = 128, cb_fail_threshold: int = 1_000_000, cb_reset_s: float = 1.0, stat_interval_s: float = 5.0) -> None:
        self.instance_id, self.namespace_dir = instance_id, namespace_dir
        self.lock: ZenNamespaceLock = ZenNamespaceLock(namespace_dir)
        self.admission: ZenAdmissionState = ZenAdmissionState(max_concurrent=max_concurrent)
        self.catalog: ZenCatalogState = ZenCatalogState(catalog_path=catalog_path, stat_interval_s=stat_interval_s)
        self.breaker: ZenBreakerState = ZenBreakerState(fail_threshold=cb_fail_threshold, reset_s=cb_reset_s)
        self.leases: ZenLeaseState = ZenLeaseState()
        self.boot_monotonic, self._closed, self._close_lock = time.monotonic(), False, threading.RLock()
    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            for sub in (self.admission, self.catalog, self.breaker, self.leases):
                sub.reset()
            self.lock.release()
