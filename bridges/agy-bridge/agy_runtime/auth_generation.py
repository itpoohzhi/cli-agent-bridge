"""Opaque auth-generation токен и cooldown-bounded quota epoch (stdlib-only, os.stat)."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import final

_LOGGER = logging.getLogger(__name__)
AUTH_RELPATHS: tuple[str, ...] = (
    ".gemini/jetski-standalone-oauth-token",
    ".gemini/projects.json",
    ".gemini/antigravity-cli/antigravity-oauth-token",
    ".gemini/antigravity-cli/installation_id",
    ".gemini/antigravity-cli/jetski_state.pbtxt",
    ".gemini/antigravity-cli/antigravity-account.json",
    ".gemini/antigravity-cli/settings.json",
)
_COOLDOWN_ENV = "AGY_AUTH_QUOTA_BUMP_COOLDOWN_S"
_COOLDOWN_DEFAULT_S, _COOLDOWN_MAX_S, _MAX_RECORDS, _ABSENT = 60.0, 3600.0, 256, "-1:-1"
_MAX_TOMBSTONES = 4096


def _tkey(hkey: str) -> bytes:
    """Хэш-ключ tombstone: сырые пути в карте не хранятся."""
    return hashlib.sha256(hkey.encode("utf-8")).digest()[:12]


def _cooldown_s() -> float:
    try:
        value = float(os.environ.get(_COOLDOWN_ENV, ""))
    except ValueError:
        value = math.nan
    ok = math.isfinite(value)
    return min(max(value, 0.0), _COOLDOWN_MAX_S) if ok else _COOLDOWN_DEFAULT_S


def _stat_fp(home: str | Path | None) -> str:
    parts: list[str] = []
    for rel in AUTH_RELPATHS:
        try:
            st = os.stat(Path(home) / rel) if home else None
        except OSError:
            st = None
        parts.append(f"{st.st_mtime_ns}:{st.st_size}" if st else _ABSENT)
    return ",".join(parts)


def _home_key(home: str | Path | None) -> str:
    """Нормализованный ключ home: разные пути к одному каталогу дают один epoch."""
    return os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(home)))) if home else ""


@final
class _AuthEpochTracker:
    """Per-home epoch: квота одного аккаунта не меняет токен других home."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._epochs: OrderedDict[str, int] = OrderedDict()  # LRU, <= _MAX_RECORDS
        self._tombstones: OrderedDict[bytes, int] = OrderedDict()  # sha256-ключ -> epoch, <= _MAX_TOMBSTONES
        self._evicted_epoch_floor: int = 0  # монотонный пол вытеснений из _epochs
        self._tombstone_overflow_floor: int = 0  # монотонный пол вытеснений из _tombstones
        self._total_epoch: int = 0

    def _home_epoch_locked(self, hkey: str) -> int:
        """Epoch home (под self._lock); активный home закрепляется LRU-касанием.

        Неизвестный home получает `_tombstone_overflow_floor`: он равен 0, пока различимы все
        бампнутые home (<= 256 активных + <= 4096 tombstone = 4352), поэтому нетронутый home
        сохраняет токен/digest. После переполнения самой таблицы tombstone (>4352 home)
        fail-closed возвращает >= 1: pre-bump токен вытесненного home не повторится (no-ABA
        строже кэширования нетронутых home при экстремальном churn).
        """
        if hkey in self._epochs:
            self._epochs.move_to_end(hkey)
            return self._epochs[hkey]
        if (tk := _tkey(hkey)) in self._tombstones:  # вытесненный home не откатывается к 0
            self._tombstones.move_to_end(tk)
            return self._tombstones[tk]
        return self._tombstone_overflow_floor

    def _evict_oldest_locked(self) -> None:
        """Вытесняет старейший home в tombstone (хэш ключа), чистит его cooldown-записи."""
        old_h, old_ep = self._epochs.popitem(last=False)
        tk = _tkey(old_h)
        self._tombstones[tk] = max(self._tombstones.get(tk, 0), old_ep)
        self._tombstones.move_to_end(tk)
        self._evicted_epoch_floor = max(self._evicted_epoch_floor, old_ep)
        while len(self._tombstones) > _MAX_TOMBSTONES:
            _, gone_ep = self._tombstones.popitem(last=False)
            self._evicted_epoch_floor = max(self._evicted_epoch_floor, gone_ep)
            self._tombstone_overflow_floor = max(self._tombstone_overflow_floor, gone_ep)
        for rk in [k for k in self._records if k[0] == old_h]:
            del self._records[rk]

    def epoch(self, home: str | Path | None = None) -> int:
        """None -> суммарный счётчик бампов (телеметрия); иначе epoch конкретного home."""
        with self._lock:
            return self._total_epoch if home is None else self._home_epoch_locked(_home_key(home))

    def bump(self, home: str | Path = "", reason: str = "") -> int:
        fp, cooldown, now = _stat_fp(home), _cooldown_s(), time.monotonic()
        hkey = _home_key(home)
        key = (hkey, fp)  # home/fp никогда не логируются
        with self._lock:
            last = self._records.get(key)
            if last is not None and hkey in self._epochs and cooldown > 0 and (now - last) < cooldown:
                return self._home_epoch_locked(hkey)
            if hkey not in self._epochs and len(self._epochs) >= _MAX_RECORDS:
                self._evict_oldest_locked()
            self._records[key] = now
            self._records.move_to_end(key)
            while len(self._records) > _MAX_RECORDS:
                _ = self._records.popitem(last=False)
            tomb_ep = self._tombstones.pop(_tkey(hkey), 0)
            base = self._epochs[hkey] if hkey in self._epochs else max(tomb_ep, self._evicted_epoch_floor)
            ep = base + 1
            self._epochs[hkey] = ep
            self._epochs.move_to_end(hkey)
            self._total_epoch += 1
            _LOGGER.info("agy_auth_generation changed epoch=%d reason=%s", ep, reason)
            return ep


_TRACKER = _AuthEpochTracker()


def bump_auth_epoch(home: str | Path = "", reason: str = "") -> int:
    return _TRACKER.bump(home, reason)


def current_auth_epoch(home: str | Path | None = None) -> int:
    return _TRACKER.epoch(home)


def reset_auth_generation_state() -> None:
    """Сбрасывает глобальный tracker (изоляция тестов)."""
    global _TRACKER
    _TRACKER = _AuthEpochTracker()


def auth_generation_token(home: str | Path | None) -> str:
    fp, epoch = _stat_fp(home), _TRACKER.epoch(home or "")  # None -> бакет "", не суммарный
    if epoch == 0 and set(fp.split(",")) == {_ABSENT}:
        return ""
    return hashlib.sha256(f"epoch={epoch}|{fp}".encode("utf-8")).hexdigest()[:16]


def is_quota_exhausted(out: Mapping[str, object] | str) -> bool:
    is_str = isinstance(out, str)
    state = "" if is_str else str(out.get("state") or "").strip().lower()
    err = (out if is_str else str(out.get("err") or "")).lower()
    return state == "capacity_exhausted" or any(
        m in err for m in ("individual quota reached", "quota_exhausted")
    )


def note_turn_outcome(
    out: Mapping[str, object], *, home: str | Path = "", reason: str = "quota_exhausted"
) -> int:
    """Бампает epoch при исчерпании квоты; иначе возвращает текущий epoch."""
    hit = is_quota_exhausted(out)
    return bump_auth_epoch(home, reason) if hit else current_auth_epoch(home)
