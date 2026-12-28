"""Legacy 429 cooldowns sharing a generation's cache file with Sliding Quarantine."""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Self

from core.quarantine_cache_sync import _nonnegative_env, _replace_entries
from core.sq_cache_lock import LockedCacheMirror, _encode_snapshot
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_mirror_fsm import (
    RESERVED_KEYS,
    TOMBSTONES_KEY,
    MirrorSnapshot,
    Record,
    Records,
    is_owned_record,
    record_expiry,
    record_stamp,
)

_LOG = logging.getLogger(__name__)
_DEFAULT_TTL_S = _nonnegative_env("BRIDGE_QUOTA_COOLDOWN_DEFAULT_S", 1800.0)
_FileSignature = tuple[int, int, int, int]


def _quota_keys(model_id: str) -> set[str]:
    base = re.sub(r"-(?:minimal|low|medium|high|xhigh|max)$", "", model_id)
    return {key for key in (model_id, base) if key.strip() and key not in RESERVED_KEYS}


def _lookup_keys(model_id: str) -> set[str]:
    keys = _quota_keys(model_id)
    # Слот может быть собственной quota-областью; чужие model@scope не смешиваем.
    if model_id in keys and "@" not in model_id and not model_id.startswith("scope:"):
        keys.add(f"{model_id}@{model_id}")
    return keys


def _prior_expiry(previous: Record, entry: Record) -> float:
    """Only an unstamped quarantine_v2 refresh can shorten its own deadline."""
    if entry.get("reason") == previous.get("reason") == "quarantine_v2" and record_stamp(previous) is None:
        return 0.0
    return record_expiry(previous)


def _extend(records: Records, key: str, entry: Record) -> bool:
    previous = records.get(key)
    if previous is not None and _prior_expiry(previous, entry) >= record_expiry(entry):
        return False
    records[key] = entry
    return True


def _merge_quota(snapshot: MirrorSnapshot, key: str, entry: Record) -> None:
    """Keep SQ stamps independent, including when a legacy reason denotes SQ."""
    projection = snapshot.owned.get(key)
    if projection is not None and record_stamp(projection) is None:
        # A pre-stamp projection cannot be encoded as a stamped SQ overlay.
        old = _prior_expiry(projection, entry)
        if old > record_expiry(entry):
            entry = dict(entry, expires_at=old)
        del snapshot.owned[key]
    if is_owned_record(entry):
        if key not in snapshot.owned and key not in snapshot.tombstones and key not in snapshot.unowned:
            snapshot.owned[key] = entry
            return
        # Only an unowned reason can coexist with a stamped overlay on disk.
        entry = dict(entry, reason="429_quota")
    _ = _extend(snapshot.unowned, key, entry)


class _CooldownStore(LockedCacheMirror):
    """Use the mirror's bounded flock, validated codec and atomic 0600 replace."""

    def signature(self) -> _FileSignature | None:
        try:
            info = self.cache_path.lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    def load(self) -> tuple[Records, _FileSignature | None]:
        with self._locked():
            snapshot, _ = self._read()
            return snapshot.unowned, self.signature()

    def _publish(self, snapshot: MirrorSnapshot) -> None:
        # Only SQ may migrate tombstones to overlays. Keep the legacy overlap
        # readable by both generations until SQ next applies its own deltas.
        if snapshot.unowned.keys().isdisjoint(snapshot.tombstones):
            self._write(snapshot)
            return
        data = _encode_snapshot(replace(snapshot, tombstones={}))
        data[TOMBSTONES_KEY] = snapshot.tombstones
        self._check_path(self.cache_path)
        self._check_path(self.lock_path)
        _replace_entries(self.cache_path, data)

    def save(
        self, updates: Records, *, remove: str | None = None, clear: bool = False
    ) -> tuple[Records, _FileSignature | None]:
        with self._locked():
            snapshot, _ = self._read()
            now = time.time()
            for key, entry in updates.items():
                if record_expiry(entry) > now:
                    _merge_quota(snapshot, key, entry)
            for key in tuple(snapshot.unowned):
                if clear or key == remove or record_expiry(snapshot.unowned[key]) <= now:
                    del snapshot.unowned[key]
            self._publish(snapshot)
            # A local quarantine_v2 publication is visible to its caller only.
            for key in updates:
                projection = snapshot.owned.get(key)
                if projection is not None and record_stamp(projection) is None:
                    snapshot.unowned[key] = projection
            return snapshot.unowned, self.signature()


class QuotaCircuitBreakerCache:
    """Wall-clock deadlines with a RAM fallback until the next successful save."""

    def __init__(self, path: Path | None = None) -> None:
        self.path: Path = Path(path or os.environ.get(
            "BRIDGE_QUOTA_CACHE_PATH", "/tmp/cli-agent-bridge-429-cache.json"
        ))
        config = SlidingQuarantineConfigAdapter().current()
        self._store: _CooldownStore = _CooldownStore(
            self.path,
            file_lock_timeout_s=config.file_lock_timeout_s,
            file_lock_poll_s=config.file_lock_poll_s,
        )
        self.lock: threading.Lock = threading.Lock()
        self.entries: Records = {}
        self._pending: Records = {}
        self._file_sig: _FileSignature | None = None
        self._load()

    @classmethod
    def for_generation(cls, directory: Path) -> Self:
        """Bind to an explicit generation directory without consulting a shared path."""
        return cls(directory / "cooldowns.v2.json")

    @property
    def cache_path(self) -> Path:
        return self.path

    def _load(self) -> None:
        try:
            signature = self._store.signature()
            if signature == self._file_sig:
                return
            records, signature = self._store.load() if signature is not None else ({}, None)
        except OSError as exc:
            _LOG.warning("Cannot refresh quota cache (%s), keeping RAM state", type(exc).__name__)
            return
        now = time.time()
        self.entries = {key: entry for key, entry in records.items() if record_expiry(entry) > now}
        for key, entry in self._pending.items():
            if record_expiry(entry) > now:
                _ = _extend(self.entries, key, entry)
        self._file_sig = signature

    def _save(self, *, remove: str | None = None, clear: bool = False) -> None:
        try:
            self.entries, self._file_sig = self._store.save(self._pending, remove=remove, clear=clear)
        except OSError as exc:
            _LOG.warning("Cannot persist quota cache (%s), keeping RAM state", type(exc).__name__)
        else:
            self._pending.clear()

    def clear(self) -> None:
        """Clear legacy deadlines without clearing SQ ownership or generation fences."""
        with self.lock:
            self._pending.clear()
            self.entries.clear()
            self._save(clear=True)

    def remove(self, key: str) -> None:
        with self.lock:
            _ = self._pending.pop(key, None)
            _ = self.entries.pop(key, None)
            self._save(remove=key)

    def record_429(
        self,
        model_id: str,
        ttl_s: float = _DEFAULT_TTL_S,
        reason: str = "429_quota",
        *,
        expires_at: float | None = None,
    ) -> None:
        if expires_at is not None and math.isfinite(expires_at):
            # Сохраняем абсолютный дедлайн без сдвига на время записи.
            expires = float(expires_at)
        else:
            if not math.isfinite(ttl_s):
                ttl_s = _DEFAULT_TTL_S
            expires = time.time() + max(0.0, ttl_s)
        with self.lock:
            for key in _quota_keys(model_id):
                entry: Record = {"expires_at": expires, "reason": reason}
                if _extend(self.entries, key, entry):
                    self._pending[key] = entry
            # A covered deadline needs neither a stat nor a lock-file open.
            if self._pending:
                self._save()

    def read_active(self, now_s: float | None = None) -> Records:
        """Return a detached view of active legacy cooldowns only."""
        with self.lock:
            self._load()
            now = time.time() if now_s is None else now_s
            return {key: entry.copy() for key, entry in self.entries.items() if record_expiry(entry) > now}

    def expires_at_cached(self, model_id: str, now_s: float | None = None) -> float:
        """Вернуть максимальный активный срок cooldown из RAM-кэша без I/O."""
        keys = _lookup_keys(model_id)
        with self.lock:
            now = time.time() if now_s is None else now_s
            latest: float | None = None
            for key in keys:
                entry = self.entries.get(key)
                if entry is None or is_owned_record(entry):
                    continue
                expiry = record_expiry(entry)
                if expiry > now and (latest is None or expiry > latest):
                    latest = expiry
            return 0.0 if latest is None else latest

    def remaining_seconds_cached(self, model_id: str, now_s: float | None = None) -> float:
        """Вернуть остаток активного cooldown из RAM-кэша в секундах без I/O."""
        now = time.time() if now_s is None else now_s
        return max(0.0, self.expires_at_cached(model_id, now) - now)

    def is_in_cooldown(self, model_id: str, now_s: float | None = None) -> bool:
        keys = _lookup_keys(model_id)
        with self.lock:
            self._load()
            now = time.time() if now_s is None else now_s
            return any(
                record_expiry(entry) > now
                for key in keys
                if (entry := self.entries.get(key)) is not None
            )

    def is_blocked(self, model_id: str) -> bool:
        return self.is_in_cooldown(model_id)
