"""Неблокирующий NDJSON-спул для единого DuckDB-писателя телеметрии (хаб :9882)."""

from __future__ import annotations

import collections
import json
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from core import defaults as D
from core.runtime_env import DynamicFlagSource
from core.telemetry_util import as_int

_BRIDGES_FLAG = DynamicFlagSource("BRIDGE_TELEMETRY_BRIDGES", default=False)
_SAFE_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_SEG_P, _SEG_S, _CKPT = "spool-", ".ndjson", ".spool_checkpoint.json"
_WKEYS = ("written", "dropped_overflow", "dropped_oversize", "io_errors")
_Row = dict[str, Any]
_Off = tuple[int, int]
_Batch = tuple[list[_Row], dict[str, _Off], int, list[str]]
_Parsed = tuple[list[_Row], list[str], int, int]
_SegOut = tuple[list[_Row], list[str], int, _Off | None]
_WriteFn = Callable[[list[_Row]], int | None]


def bridge_telemetry_enabled() -> bool:
    return _BRIDGES_FLAG.enabled()


def _write_600(path: str, data: bytes, *, append: bool) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    with os.fdopen(os.open(path, flags, 0o600), "ab" if append else "wb") as fh:
        os.chmod(path, 0o600)
        fh.write(data)


def _segments(sdir: str) -> list[str]:
    try:
        names = os.listdir(sdir)
    except OSError:
        return []
    return sorted(n for n in names if n.startswith(_SEG_P) and n.endswith(_SEG_S))


@dataclass(frozen=True)
class SpoolConfig:
    spool_dir: str
    max_file_bytes: int
    max_files: int
    max_line_bytes: int
    ingest_batch_size: int
    dedup_window: int
    enabled: bool | None = None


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


def resolve_spool_config(
    cfg: Mapping[str, Any] | None = None, db_path: str | None = None
) -> SpoolConfig:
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
    )


class SpoolWriter:
    def __init__(self, bridge_source: str, config: SpoolConfig) -> None:
        clean = _SAFE_RE.sub("_", bridge_source.strip()).strip("._")
        self._src, self._cfg = (clean or "bridge")[:32], config
        self._lock, self._pid = threading.Lock(), os.getpid()
        self._gen = self._seq = 0
        self._counters: dict[str, int] = dict.fromkeys(_WKEYS, 0)

    def _select_target(self, line_len: int) -> str | None:
        sdir = self._cfg.spool_dir
        created = not os.path.isdir(sdir)
        os.makedirs(sdir, mode=0o700, exist_ok=True)
        if created:
            os.chmod(sdir, 0o700)
        pref = os.path.join(sdir, f"{_SEG_P}{self._src}-{self._pid}-")
        path = f"{pref}{self._gen:06d}{_SEG_S}"
        size = os.stat(path).st_size if os.path.exists(path) else -1
        if size > 0 and size + line_len > self._cfg.max_file_bytes:
            self._gen += 1
            path, size = f"{pref}{self._gen:06d}{_SEG_S}", -1
        capped = size < 0 and len(_segments(sdir)) >= self._cfg.max_files
        return None if capped else path

    def write_event(self, payload: Mapping[str, Any]) -> bool:
        try:
            with self._lock:
                self._seq += 1
                sid = f"{self._pid}-{self._seq}-{time.time_ns()}"
                rec = {"_spool_id": sid, **payload}
                raw = json.dumps(
                    rec, ensure_ascii=False, separators=(",", ":")
                ).encode()
                raw += b"\n"
                if len(raw) > self._cfg.max_line_bytes:
                    self._counters["dropped_oversize"] += 1
                    return False
                if (path := self._select_target(len(raw))) is None:
                    self._counters["dropped_overflow"] += 1
                    return False
                _write_600(path, raw, append=True)
                self._counters["written"] += 1
                return True
        except (OSError, TypeError, ValueError):
            with self._lock:
                self._counters["io_errors"] += 1
            return False

    def counters(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counters)


class SpoolIngester:
    def __init__(self, config: SpoolConfig) -> None:
        self._cfg, self._ckpt = config, os.path.join(config.spool_dir, _CKPT)
        self._lock, self._ingest_lock = threading.Lock(), threading.Lock()
        self._offsets: dict[str, _Off] = {}
        self._seen: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._ingested = self._errors = 0
        self._ckpt_loaded = False

    def is_enabled(self) -> bool:
        en = self._cfg.enabled
        return bridge_telemetry_enabled() if en is None else en

    def _load_ckpt(self) -> None:
        if self._ckpt_loaded:
            return
        self._ckpt_loaded = True
        try:
            with open(self._ckpt, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        for k, m in (data if isinstance(data, dict) else {}).items():
            if isinstance(k, str) and isinstance(m, dict):
                ino, off = as_int(m.get("ino"), -1), as_int(m.get("offset"), -1)
                if ino >= 0 and off >= 0:
                    self._offsets[k] = (ino, off)

    def _save_ckpt(self) -> None:
        if not os.path.isdir(self._cfg.spool_dir):
            return
        body = {k: {"ino": v[0], "offset": v[1]} for k, v in self._offsets.items()}
        tmp = f"{self._ckpt}.{os.getpid()}.tmp"
        try:
            _write_600(tmp, json.dumps(body).encode(), append=False)
            os.replace(tmp, self._ckpt)
        except OSError:
            self._errors += 1

    def _parse(self, data: bytes, limit: int, seen: set[str]) -> _Parsed:
        evs, sids, errs, pos = [], [], 0, 0
        while len(evs) < limit and (nl := data.find(b"\n", pos)) >= 0:
            raw, pos = data[pos : nl + 1], nl + 1
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                obj = None
            if not isinstance(obj, dict):
                errs += 1
                continue
            if isinstance(sid := obj.get("_spool_id"), str) and sid:
                if sid in self._seen or sid in seen:
                    continue
                seen.add(sid)
                sids.append(sid)
            evs.append(obj)
        return evs, sids, errs, pos

    def _read_seg(self, name: str, limit: int, seen: set[str]) -> _SegOut:
        path = os.path.join(self._cfg.spool_dir, name)
        try:
            st = os.stat(path)
            ino, off = self._offsets.get(name, (st.st_ino, 0))
            off = 0 if ino != st.st_ino or st.st_size < off else off
            if off >= st.st_size:
                return [], [], 0, None
            with open(path, "rb") as fh:
                fh.seek(off)
                cap = min(max(self._cfg.max_line_bytes * limit, 65536), 4 << 20)
                chunk = fh.read(cap)
        except OSError:
            return [], [], 1, None
        ev, sids, errs, used = self._parse(chunk, limit, seen)
        return ev, sids, errs, ((st.st_ino, off + used) if used > 0 else None)

    def read_batch(self, max_events: int | None = None) -> _Batch:
        if not self.is_enabled():
            return [], {}, 0, []
        lim = max(1, as_int(max_events, self._cfg.ingest_batch_size))
        with self._lock:
            self._load_ckpt()
            evs, sids, offs, errs, seen = [], [], {}, 0, set[str]()
            for name in _segments(self._cfg.spool_dir):
                if len(evs) >= lim:
                    break
                ev, ids, err, new_off = self._read_seg(name, lim - len(evs), seen)
                evs, sids, errs = evs + ev, sids + ids, errs + err
                if new_off is not None:
                    offs[name] = new_off
            return evs, offs, errs, sids

    def _prune_old(self) -> None:
        groups: dict[str, list[str]] = {}
        for name in _segments(self._cfg.spool_dir):
            groups.setdefault(name.rsplit("-", 1)[0], []).append(name)
        for old in (n for ns in groups.values() for n in ns[:-1]):
            path = os.path.join(self._cfg.spool_dir, old)
            try:
                st = os.stat(path)
                if self._offsets.get(old) == (st.st_ino, st.st_size):
                    os.unlink(path)
                    self._offsets.pop(old, None)
            except OSError:
                self._offsets.pop(old, None)

    def commit_batch(self, batch: _Batch, ingested: int) -> None:
        _, offs, errs, sids = batch
        with self._lock:
            self._offsets.update(offs)
            self._ingested += max(0, ingested)
            self._errors += max(0, errs)
            self._seen.update((s, None) for s in sids)
            while len(self._seen) > self._cfg.dedup_window:
                self._seen.popitem(last=False)
            if offs:
                self._prune_old()
                self._save_ckpt()

    def ingest_batches(self, fn: _WriteFn, bs: int, max_b: int | None = None) -> int:
        if not self.is_enabled():
            return 0
        total, done = 0, 0
        with self._ingest_lock:
            while max_b is None or done < max_b:
                b = self.read_batch(bs)
                if not b[0] and not b[1]:
                    break
                w = fn(b[0]) if b[0] else 0
                if w is None:
                    break
                self.commit_batch(b, w)
                total, done = total + w, done + 1
        return total

    def lag_bytes(self) -> int:
        total = 0
        with self._lock:
            self._load_ckpt()
            for name in _segments(self._cfg.spool_dir):
                try:
                    st = os.stat(os.path.join(self._cfg.spool_dir, name))
                    ino, off = self._offsets.get(name, (st.st_ino, 0))
                    used = off if ino == st.st_ino and st.st_size >= off else 0
                    total += max(0, st.st_size - used)
                except OSError:
                    pass
        return total

    def status_snapshot(self) -> dict[str, Any]:
        en = self.is_enabled()
        with self._lock:
            out: dict[str, Any] = {"enabled": en, "spool_ingested": self._ingested}
            out["spool_errors"] = self._errors
        out["spool_lag_bytes"] = self.lag_bytes() if en else 0
        return out
