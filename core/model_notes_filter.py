"""Pure domain filter and non-blocking snapshot cache for model-notes.md."""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from core.model_blocks_ssot import (
    BlockEntry,
    active_patterns_for_transport,
    is_pair_blocked,
    normalize_transport,
    parse_section1_blocks,
    resolve_notes_path_pure,
    section2_denied_sets,
    strip_effort,
)

_DEFAULT_TTL_S = 0.0
_DEFAULT_BUDGET_S = 0.02
_MAX_BUDGET_S = 0.04


class NotesSnapshot(NamedTuple):
    """Immutable snapshot of parsed §1/§2 model-notes rules and stat signature."""

    entries: tuple[BlockEntry, ...]
    ban_models: frozenset[str]
    ban_prefixes: tuple[str, ...]
    ban_transports: frozenset[str]
    signature: tuple[int, int, int, int] | None


def _empty_snapshot() -> NotesSnapshot:
    return NotesSnapshot((), frozenset(), (), frozenset(), None)


def _parse_snapshot(
    text: str,
    signature: tuple[int, int, int, int],
) -> NotesSnapshot:
    entries = parse_section1_blocks(text, now_utc=None)
    ban_models, ban_prefixes, ban_transports = section2_denied_sets(text)
    return NotesSnapshot(
        entries=entries,
        ban_models=ban_models,
        ban_prefixes=tuple(sorted(ban_prefixes)),
        ban_transports=ban_transports,
        signature=signature,
    )


def _resolve_ttl_s(explicit_ttl: float | None) -> float:
    raw: float | str = (
        explicit_ttl
        if explicit_ttl is not None
        else os.environ.get("BRIDGE_MODEL_NOTES_CACHE_TTL_S", "0")
    )
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TTL_S
    return value if math.isfinite(value) and value >= 0.0 else _DEFAULT_TTL_S


def _resolve_read_budget_s() -> float:
    raw = os.environ.get("BRIDGE_MODEL_NOTES_READ_BUDGET_S", "0.02")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_BUDGET_S
    if not math.isfinite(value):
        return _DEFAULT_BUDGET_S
    return min(_MAX_BUDGET_S, max(0.0, value))


def _stat_signature(path: Path) -> tuple[int, int, int, int]:
    st = path.stat()
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)


def _is_s2_model_banned(snap: NotesSnapshot, model: str) -> bool:
    low = str(model).strip().lower()
    if not low:
        return False
    base = strip_effort(low)
    if low in snap.ban_models or base in snap.ban_models:
        return True
    return any(bool(prefix) and low.startswith(prefix) for prefix in snap.ban_prefixes)


def _is_s2_transport_banned(snap: NotesSnapshot, transport: str | None) -> bool:
    if transport is None:
        return False
    return normalize_transport(transport) in snap.ban_transports


def parse_blocked_models(
    text: str,
    now_utc: float | None = None,
    *,
    transport: str | None = None,
) -> frozenset[str]:
    """Проекция активных §1 моделей/шаблонов (по now_utc и transport) + §2 ban_models."""
    effective_now = time.time() if now_utc is None else now_utc
    entries = parse_section1_blocks(text, now_utc=effective_now)
    s1_models = active_patterns_for_transport(entries, transport=transport)
    ban_models, _, _ = section2_denied_sets(text)
    return frozenset(s1_models) | ban_models


class ModelNotesFilter:
    """Stat-проверяемый снимок model-notes.md с non-blocking bounded-budget reload."""

    def __init__(
        self,
        path: Path | None = None,
        ttl_s: float | None = None,
        *,
        quota_check: Callable[[str], bool] | None = None,
        transport_resolver: Callable[[str], str | None] | None = None,
    ) -> None:
        if path is None:
            resolved, _ = resolve_notes_path_pure(None, os.environ, str(Path.home()))
            self.path = Path(resolved).expanduser()
        else:
            self.path = Path(path)
        self._warned_errors: set[tuple[Path, str]] = set()
        self.ttl_s = ttl_s
        self._quota_check = quota_check
        self._transport_resolver = transport_resolver
        self._lock = threading.Lock()
        self._snapshot = _empty_snapshot()
        self._expires_at = 0.0
        self._loading: threading.Event | None = None

    @property
    def expires_at(self) -> float:
        with self._lock:
            value = self._expires_at
        return value

    @expires_at.setter
    def expires_at(self, value: float) -> None:
        with self._lock:
            self._expires_at = float(value)

    def _load_snapshot(self, prev: NotesSnapshot) -> NotesSnapshot:
        try:
            sig = _stat_signature(self.path)
            if sig == prev.signature:
                return prev
            text = self.path.read_text(encoding="utf-8")
            snapshot = _parse_snapshot(text, sig)
        except (OSError, UnicodeError, ValueError) as exc:
            self._warn_load_error(exc)
            return _empty_snapshot()
        self._warned_errors.clear()
        return snapshot

    def _warn_load_error(self, exc: Exception) -> None:
        key = (self.path, type(exc).__name__)
        if key in self._warned_errors:
            return
        self._warned_errors.add(key)
        logging.getLogger(__name__).warning(
            "model-notes unavailable, filter is fail-open: path=%s error=%s: %s",
            self.path,
            key[1],
            exc,
        )

    def _refresh_worker(
        self,
        prev: NotesSnapshot,
        ttl: float,
        done: threading.Event,
    ) -> None:
        updated = _empty_snapshot()
        try:
            updated = self._load_snapshot(prev)
        finally:
            with self._lock:
                self._snapshot = updated
                self._expires_at = time.monotonic() + ttl
                self._loading = None
            done.set()

    def _start_refresh(
        self,
        prev: NotesSnapshot,
        ttl: float,
        done: threading.Event,
    ) -> bool:
        try:
            threading.Thread(
                target=self._refresh_worker,
                args=(prev, ttl, done),
                daemon=True,
                name="model-notes-refresh",
            ).start()
            return True
        except RuntimeError:
            with self._lock:
                self._loading = None
            done.set()
            return False

    def _get_snapshot(self) -> NotesSnapshot:
        ttl = _resolve_ttl_s(self.ttl_s)
        now = time.monotonic()
        with self._lock:
            snap = self._snapshot
            if ttl > 0.0 and now < self._expires_at:
                return snap
            if self._loading is not None:
                return snap
            done = threading.Event()
            self._loading = done
        if not self._start_refresh(snap, ttl, done):
            return snap
        done.wait(_resolve_read_budget_s())
        with self._lock:
            latest = self._snapshot
        return latest

    def _resolve_transport(
        self,
        model: str,
        transport: str | None,
    ) -> str | None:
        if transport is not None:
            return transport
        resolver = self._transport_resolver
        try:
            return resolver(model) if resolver is not None else None
        except Exception:
            return None

    def is_blocked(
        self, model: str, transport: str | None = None, *, check_quota: bool = True
    ) -> bool:
        # При явном transport проверяем только scoped-ключ, не блокируя здоровые sibling-транспорты.
        if check_quota and self._quota_check is not None:
            raw_tr = transport.strip() if transport else ""
            norm = normalize_transport(raw_tr) if raw_tr else ""
            quota_key = f"{model}@{norm}" if norm and "@" not in model else model
            if self._quota_check(quota_key):
                return True
        snap = self._get_snapshot()
        if _is_s2_model_banned(snap, model):
            return True
        resolved = self._resolve_transport(model, transport)
        if _is_s2_transport_banned(snap, resolved):
            return True
        now = time.time()
        active = tuple(
            entry
            for entry in snap.entries
            if entry.expires_utc is None or entry.expires_utc > now
        )
        if is_pair_blocked(active, model, "bridge"):
            return True
        if resolved is None:
            return False
        norm_transport = normalize_transport(resolved)
        return norm_transport != "bridge" and is_pair_blocked(
            active, model, norm_transport
        )
