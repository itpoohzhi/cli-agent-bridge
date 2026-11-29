"""Потокобезопасный учёт дайджестов канона (B-14) и dual-digest переход canon-bridge/v1."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Callable, Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import hash_dual_run as _hdr

_CANON_PREFIX = "v1:"
_ENTRY_RE = re.compile(r"(?:v1:)?[0-9a-f]{64}")
_REMINDER_CLOSE = "</system-reminder>"


class CanonPersistError(Exception):
    """История канонов не записана на диск (fail-closed)."""


@dataclass(frozen=True, slots=True)
class CanonPersistCfg:
    """Поздние колбэки записи и логирования хоста."""

    path_fn: Callable[[], Path]
    write_fn: Callable[[Path, bytes], None]
    log_fn: Callable[[str], None]
    keep_fn: Callable[[], int]
    err_summary_fn: Callable[[BaseException, int], str]


def dual_canon_digest(text: str) -> _hdr.DualDigestResult:
    """Вычисляет legacy и/или `canon-bridge/v1` дайджест текста канона."""
    return _hdr.compute_dual_digest(
        "canon_body", text, lambda: hashlib.sha256(text.encode()).hexdigest()
    )


def _canon_key(digest: str) -> str:
    return f"{_CANON_PREFIX}{digest}" if digest else ""


def canon_seen_load(seen: dict[str, Any], lock: threading.Lock, path: Path) -> None:
    """Загрузить дайджесты прошлых запусков; нечитаемый файл -> пустая история."""
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return
    with lock:
        for d in data if isinstance(data, list) else ():
            if isinstance(d, str) and _ENTRY_RE.fullmatch(d):
                seen[d] = None


def _trim(seen: dict[str, Any], keep: int) -> None:
    limit = max(1, keep)
    for is_canon in (False, True):
        keys = [k for k in seen if k.startswith(_CANON_PREFIX) is is_canon]
        for key in keys[: max(0, len(keys) - limit)]:
            del seen[key]


def canon_seen_add(
    seen: dict[str, Any],
    lock: threading.Lock,
    digests: str | Sequence[str],
    cfg: CanonPersistCfg,
) -> None:
    """Атомарно запомнить дайджест(ы) канона и сохранить на диск (fail-closed)."""
    items = (digests,) if isinstance(digests, str) else tuple(digests)
    with lock:
        missing = [d for d in items if d and d not in seen]
        if not missing:
            return
        snap = dict(seen)
        seen.update(dict.fromkeys(missing))
        _trim(seen, int(cfg.keep_fn()))
        try:
            cfg.write_fn(cfg.path_fn(), json.dumps(list(seen)).encode("utf-8"))
        except OSError as exc:
            seen.clear()
            seen.update(snap)
            cfg.log_fn(f"canon_seen_persist_failed err={cfg.err_summary_fn(exc, 80)!r}")
            raise CanonPersistError("canon_seen.json is not writable") from exc


def read_canon_digest(
    canon_path: str | Path,
    cache: dict[str, Any],
    lock: threading.Lock,
    add_fn: Callable[[str | Sequence[str]], None],
) -> str:
    """Дайджест канона с кэшем `(path, mtime_ns, size, enforce)` и `.strip()` (B-14)."""
    enforce = _hdr.is_canon_hash_enforce_enabled()
    try:
        st = os.stat(canon_path)
        key = (str(canon_path), st.st_mtime_ns, st.st_size, enforce)
        with lock:
            if cache.get("key") == key:
                return str(cache.get("digest") or "")
        text = Path(canon_path).read_bytes().decode("utf-8", "replace").strip()
    except OSError:
        return ""
    res = dual_canon_digest(text)
    add_fn(
        (res.legacy_digest, _canon_key(res.canon_digest))
        if res.enforce
        else res.active_digest
    )
    with lock:
        cache.update(key=key, digest=res.active_digest)
    return res.active_digest


def canon_snapshot(
    seen: Mapping[str, Any], lock: threading.Lock, current: str
) -> frozenset[str]:
    """Потокобезопасный снимок множества известных дайджестов канона (B-14)."""
    with lock:
        items = set(seen)
    items.add(current)
    items.discard("")
    return frozenset(items)


def body_matches_canon(clean_body: str, canon_digests: AbstractSet[str]) -> bool:
    """Проверяет совпадение тела с каноном (dual-read legacy при ENFORCE=1)."""
    res = dual_canon_digest(clean_body)
    if not res.enforce:
        return res.legacy_digest in canon_digests
    candidates = (_canon_key(res.canon_digest), res.canon_digest, res.legacy_digest)
    return any(d in canon_digests for d in candidates)


def block_is_canon_only(
    text: str, section_re: re.Pattern[str], canon_digests: AbstractSet[str]
) -> bool:
    """Все секции блока — копии канона (текущего или сохранённого ранее)."""
    heads = list(section_re.finditer(text))
    if not canon_digests or not heads:
        return False
    for idx, head in enumerate(heads):
        end = heads[idx + 1].start() if idx + 1 < len(heads) else len(text)
        body = text[head.end() : end].strip().removesuffix(_REMINDER_CLOSE).strip()
        if not body_matches_canon(body, canon_digests):
            return False
    return True
