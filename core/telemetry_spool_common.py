"""Общие примитивы NDJSON-спула телеметрии: конфиг, права 0o600, liveness PID и безопасный prune."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core import defaults as D
from core.runtime_env import DynamicFlagSource
from core.telemetry_contracts import SegmentKey
from core.telemetry_util import as_float, as_int

_BRIDGES_FLAG = DynamicFlagSource("BRIDGE_TELEMETRY_BRIDGES", default=False)
_SAFE_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_MAX_PID = (1 << 31) - 1
SEG_PREFIX = "spool-"
SEG_SUFFIX = ".ndjson"
CKPT_NAME = ".spool_checkpoint.json"
WRITER_KEYS = ("written", "dropped_overflow", "dropped_oversize", "io_errors")

SpoolRow = dict[str, Any]
SpoolOffset = tuple[int, int]
SpoolBatch = tuple[list[SpoolRow], dict[str, SpoolOffset], int, list[str]]
WriteFn = Callable[[list[SpoolRow]], int | None]
DropFn = Callable[[int], None]


def bridge_telemetry_enabled() -> bool:
    """Включена ли отправка и ингест телеметрии суб-мостов."""
    return _BRIDGES_FLAG.enabled()


def sanitize_source(bridge_source: str) -> str:
    """Нормализовать имя источника суб-моста для безопасного имени файла сегмента."""
    return (_SAFE_RE.sub("_", bridge_source.strip()).strip("._") or "bridge")[:32]


def write_600(path: str, data: bytes, *, append: bool) -> None:
    """Записать байты в файл с гарантированными правами 0o600."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    with os.fdopen(os.open(path, flags, 0o600), "ab" if append else "wb") as fh:
        os.chmod(path, 0o600)
        fh.write(data)


def list_segments(sdir: str) -> list[str]:
    """Отсортированный список файлов сегментов `spool-*.ndjson` в каталоге спула."""
    try:
        names = os.listdir(sdir)
    except OSError:
        return []
    return sorted(
        (n for n in names if n.startswith(SEG_PREFIX) and n.endswith(SEG_SUFFIX)), key=segment_sort_key
    )


def resolve_segment_path(spool_dir: str, rel_name: str) -> str:
    """Проверить, что `rel_name` не выходит за пределы `spool_dir`."""
    if not rel_name or rel_name in (".", "..") or "/" in rel_name or "\\" in rel_name or os.path.basename(rel_name) != rel_name:
        raise OSError(f"invalid segment name: {rel_name!r}")
    return os.path.join(spool_dir, rel_name)


def open_regular_ro(path: str) -> tuple[int, os.stat_result]:
    """Неблокирующе открыть регулярный файл read-only без следования по symlink."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError("segment is not a regular file")
        return fd, opened
    except BaseException:
        os.close(fd)
        raise


def _immutable_created_ns(st: os.stat_result) -> int:
    """Извлечь неизменяемый birthtime в нс (0 при отсутствии; никогда не st_ctime_ns)."""
    birth_ns = getattr(st, "st_birthtime_ns", None)
    if isinstance(birth_ns, int) and not isinstance(birth_ns, bool) and birth_ns > 0:
        return birth_ns
    birth_s = getattr(st, "st_birthtime", None)
    if isinstance(birth_s, (int, float)) and not isinstance(birth_s, bool) and math.isfinite(birth_s) and birth_s > 0.0:
        return int(round(birth_s * 1_000_000_000))
    return 0


def is_provisional_segment_key(key: SegmentKey) -> bool:
    """True, если первая строка сегмента не завершена (`\\n` не достигнут до 4096 B)."""
    return not key.first_line_sha256


def build_segment_key(spool_dir: str, rel_name: str) -> SegmentKey:
    """Снимок неизменяемого identity сегмента и sha256 завершённой первой строки <=4096 B (CLM-04)."""
    path = resolve_segment_path(spool_dir, rel_name)
    fd, opened = open_regular_ro(path)
    ident = (opened.st_dev, opened.st_ino)
    with os.fdopen(fd, "rb") as fh:
        first = fh.readline(4096)
    after = os.lstat(path)
    if not stat.S_ISREG(after.st_mode) or (after.st_dev, after.st_ino) != ident:
        raise OSError("segment replaced while reading")
    created_ns = _immutable_created_ns(opened)
    first_sha = hashlib.sha256(first).hexdigest() if (first.endswith(b"\n") or len(first) >= 4096) else ""
    uid = f"{opened.st_dev}:{opened.st_ino}:{created_ns}:{first_sha[:16] or 'provisional'}"
    return SegmentKey(uid, first_sha, created_ns, opened.st_ino, rel_name, opened.st_dev)


def parse_segment_meta(name: str) -> tuple[str, int, int] | None:
    """Разобрать `spool-<src>-<pid>-<gen>.ndjson` -> `(src, pid, gen)` или `None`."""
    if not (name.startswith(SEG_PREFIX) and name.endswith(SEG_SUFFIX)):
        return None
    parts = name[len(SEG_PREFIX) : -len(SEG_SUFFIX)].rsplit("-", 2)
    if len(parts) != 3 or not parts[0] or not all(p.isdigit() for p in parts[1:]):
        return None
    pid, gen = int(parts[1]), int(parts[2])
    return (parts[0], pid, gen) if 0 < pid <= _MAX_PID else None


def segment_sort_key(name: str) -> tuple[int, str, int, int, str]:
    """Ключ сортировки сегментов с числовым порядком `(pid, gen)` (защита от `'10' < '9'`)."""
    meta = parse_segment_meta(name)
    return (0, *meta, name) if meta is not None else (1, "", 0, 0, name)


def is_pid_alive(pid: int) -> bool:
    """Проверить живость процесса через `os.kill(pid, 0)`; невалидный PID считается мёртвым."""
    if not (0 < pid <= _MAX_PID):
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError, OverflowError, ValueError):
        return False


def is_dead_segment(name: str) -> bool:
    """True, если сегмент принадлежит валидному, но уже завершившемуся PID."""
    meta = parse_segment_meta(name)
    return meta is not None and not is_pid_alive(meta[1])


def count_source_segments(names: Sequence[str], src: str) -> int:
    """Число сегментов данного источника `src` в списке файлов спула."""
    return sum(1 for n in names if (m := parse_segment_meta(n)) and m[0] == src)


def read_ckpt_offsets(sdir: str) -> dict[str, SpoolOffset]:
    """Прочитать карту `{segment_name: (ino, offset)}` из `.spool_checkpoint.json` (read-only)."""
    ckpt_path = os.path.join(sdir, CKPT_NAME)
    try:
        with open(ckpt_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    offsets: dict[str, SpoolOffset] = {}
    for k, m in (data if isinstance(data, dict) else {}).items():
        if isinstance(k, str) and isinstance(m, dict):
            ino, off = as_int(m.get("ino"), -1), as_int(m.get("offset"), -1)
            if ino >= 0 and off >= 0:
                offsets[k] = (ino, off)
    return offsets


def _prune_candidates(names: Sequence[str]) -> list[str]:
    """Сегменты-кандидаты на удаление: ротированные `ns[:-1]` (по числовому `gen`) и `ns[-1]` мёртвого PID."""
    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(name.rsplit("-", 1)[0], []).append(name)
    cands: list[str] = []
    for ns in groups.values():
        ordered = sorted(ns, key=segment_sort_key)
        cands.extend(ordered[:-1])
        if ordered and is_dead_segment(ordered[-1]):
            cands.append(ordered[-1])
    return cands


def _try_unlink_ingested(sdir: str, name: str, offsets: dict[str, SpoolOffset], mutate: bool) -> bool:
    path = os.path.join(sdir, name)
    try:
        st = os.stat(path)
        if offsets.get(name) != (st.st_ino, st.st_size) and not (st.st_size == 0 and is_dead_segment(name)):
            return False
        os.unlink(path)
        if mutate:
            offsets.pop(name, None)
        return True
    except FileNotFoundError:
        return (offsets.pop(name, None) is not None) if mutate else False
    except OSError:
        return False


def prune_ingested_segments(sdir: str, offsets: dict[str, SpoolOffset], *, mutate_offsets: bool) -> int:
    """Удалить полностью вычитанные ротированные и dead-PID сегменты; вернуть число изменений."""
    names = list_segments(sdir)
    changed = sum(1 for c in _prune_candidates(names) if _try_unlink_ingested(sdir, c, offsets, mutate_offsets))
    if mutate_offsets:
        live_set = set(names)
        for key in [k for k in offsets if k not in live_set]:
            del offsets[key]
            changed += 1
    return changed


def inspect_spool_dir(
    sdir: str, offsets: Mapping[str, SpoolOffset], max_files: int, source_cap: int
) -> tuple[int, int, bool]:
    """Посчитать lag в байтах, число сегментов и признак overflow для каталога спула."""
    total, by_src = 0, dict[str, int]()
    names = list_segments(sdir)
    for name in names:
        if (meta := parse_segment_meta(name)) is not None:
            by_src[meta[0]] = by_src.get(meta[0], 0) + 1
        try:
            st = os.stat(os.path.join(sdir, name))
            ino, off = offsets.get(name, (st.st_ino, 0))
            used = off if ino == st.st_ino and st.st_size >= off else 0
            total += max(0, st.st_size - used)
        except OSError:
            pass
    overflow = len(names) >= max_files or any(c >= source_cap for c in by_src.values())
    return total, len(names), overflow


@dataclass(frozen=True)
class SpoolConfig:
    spool_dir: str
    max_file_bytes: int
    max_files: int
    max_line_bytes: int
    ingest_batch_size: int
    dedup_window: int
    enabled: bool | None = None
    max_files_per_source: int = 0
    poison_max_retries: int = 3
    poison_min_age_s: float = 5.0
    quarantine_max_bytes: int = 1 << 20

    def effective_source_cap(self) -> int:
        """Справедливая квота сегментов на один источник (защита от starvation других мостов)."""
        if self.max_files_per_source > 0:
            return min(self.max_files, self.max_files_per_source)
        return max(2, self.max_files // 2) if self.max_files >= 4 else self.max_files


def _resolve_dir(o: Mapping[str, Any], db_path: str | None) -> str:
    exp = o.get("spool_dir") or D.get_env_str("BRIDGE_TELEMETRY_SPOOL_DIR", "").strip()
    if exp:
        return os.path.expanduser(str(exp))
    base = db_path or o.get("db_path") or D.get_env_str("BRIDGE_TELEMETRY_DB_PATH", "")
    bdir = os.path.dirname(os.path.expanduser(str(base))) if base else ""
    out = os.path.join(bdir, "spool") if bdir else "~/.dsh/telemetry/spool"
    return os.path.expanduser(out)


def _pos(o: Mapping[str, Any], key: str, env: str, d: int) -> int:
    return max(1, as_int(o[key] if key in o else D.get_env_int(env, d), d))


def _nonneg(o: Mapping[str, Any], key: str, env: str, d: int) -> int:
    return max(0, as_int(o[key] if key in o else D.get_env_int(env, d), d))


def _nonneg_float(o: Mapping[str, Any], key: str, env: str, d: float) -> float:
    val = as_float(o[key] if key in o else D.get_env_float(env, d), d)
    return max(0.0, d if math.isnan(val) or math.isinf(val) else val)


def resolve_spool_config(cfg: Mapping[str, Any] | None = None, db_path: str | None = None) -> SpoolConfig:
    o, p = cfg or {}, "BRIDGE_TELEMETRY_SPOOL_"
    en = o.get("spool_enabled")
    return SpoolConfig(
        _resolve_dir(o, db_path),
        _pos(o, "spool_max_file_bytes", f"{p}MAX_FILE_BYTES", 4 << 20),
        _pos(o, "spool_max_files", f"{p}MAX_FILES", 8),
        _pos(o, "spool_max_line_bytes", f"{p}MAX_LINE_BYTES", 16384),
        _pos(o, "spool_ingest_batch_size", f"{p}INGEST_BATCH", 200),
        _pos(o, "spool_dedup_window", f"{p}DEDUP_WINDOW", 4096),
        None if en is None else bool(en),
        _nonneg(o, "spool_max_files_per_source", f"{p}MAX_FILES_PER_SOURCE", 0),
        _pos(o, "spool_poison_max_retries", f"{p}POISON_MAX_RETRIES", 3),
        _nonneg_float(o, "spool_poison_min_age_s", f"{p}POISON_MIN_AGE_S", 5.0),
        _pos(o, "spool_quarantine_max_bytes", f"{p}QUARANTINE_MAX_BYTES", 1 << 20),
    )
