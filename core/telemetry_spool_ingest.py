"""Хаб-ингестер NDJSON-спула: чекпойнт, SegmentKey-чтение, dead-PID prune, torn-tail reaper и poison-retry."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import IO, Any

from core import telemetry_spool_common as _sc, telemetry_spool_quarantine as _sq
from core.telemetry_contracts import SegmentKey
from core.telemetry_util import as_int

__all__ = ("SegmentBatch", "SpoolIngester")
_STAT_KEYS = ("spool_ingested", "spool_errors", "spool_db_failures", "spool_poison_skipped", "spool_poison_dropped_rows", "spool_quarantine_errors")
_SegOut = tuple[list[_sc.SpoolRow], list[str], int, _sc.SpoolOffset | None, int]

@dataclass(frozen=True, slots=True)
class SegmentBatch:
    """Порция событий одного сегмента спула с его SegmentKey и байтовым диапазоном."""
    segment_key: SegmentKey
    events: tuple[_sc.SpoolRow, ...]
    start_offset: int
    end_offset: int
    parse_errors: int = 0
    spool_ids: tuple[str, ...] = ()

def _invoke_write(fn: _sc.WriteFn, events: list[_sc.SpoolRow]) -> int | None:
    try:
        res = fn(events) if events else 0
    except Exception:  # noqa: BLE001
        return None
    return None if res is None else max(0, int(res))

def _lstat_if_same(path: str, st: os.stat_result) -> os.stat_result | None:
    try:
        after = os.lstat(path)
        return after if stat.S_ISREG(after.st_mode) and (after.st_dev, after.st_ino) == (st.st_dev, st.st_ino) else None
    except OSError:
        return None

def _same_fd_key(fh: IO[bytes], st: os.stat_result, key: SegmentKey) -> bool:
    first = fh.readline(4096) if (st.st_dev, st.st_ino) == (key.dev, key.inode) else None
    return first is not None and (hashlib.sha256(first).hexdigest() if (first.endswith(b"\n") or len(first) >= 4096) else "") == key.first_line_sha256

def _apply_tail_reap(path: str, name: str, st: os.stat_result, info: tuple[int, int, int, int, int]) -> tuple[int, int]:
    off, clen, cap, used, errs = info
    eof = off + clen >= st.st_size
    if eof and _sc.is_dead_segment(name):
        st2 = _lstat_if_same(path, st)
        return (clen, errs + 1) if (st2 is not None and st2.st_size == st.st_size) else (used, errs)
    return (clen, errs + 1) if (not eof and used == 0 and clen >= cap) else (used, errs)

class SpoolIngester:
    """Читатель сегментов спула для единого писателя БД и fan-out координатора."""
    def __init__(self, config: _sc.SpoolConfig, *, clock: Callable[[], float] | None = None) -> None:
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._cfg, self._clock, self._ckpt_loaded = config, (time.monotonic if clock is None else clock), False
        self._ckpt, self._lock, self._ingest_lock = os.path.join(config.spool_dir, _sc.CKPT_NAME), threading.Lock(), threading.Lock()
        self._offsets: dict[str, _sc.SpoolOffset] = {}
        self._seen: dict[str, None] = {}
        self._poison_gate, self._qtarget = _sq.PoisonRetryGate(), _sq.QuarantineTarget(config.spool_dir, config.quarantine_max_bytes)
        self._stats: dict[str, int] = dict.fromkeys(_STAT_KEYS, 0)
    @property
    def config(self) -> _sc.SpoolConfig: return self._cfg
    def is_enabled(self) -> bool: return _sc.bridge_telemetry_enabled() if self._cfg.enabled is None else self._cfg.enabled
    def _load_ckpt(self) -> None:
        if not self._ckpt_loaded:
            self._ckpt_loaded = True
            self._offsets.update(_sc.read_ckpt_offsets(self._cfg.spool_dir))
    def _save_ckpt(self) -> None:
        if os.path.isdir(self._cfg.spool_dir):
            tmp = f"{self._ckpt}.{os.getpid()}.tmp"
            try:
                _sc.write_600(tmp, json.dumps({k: {"ino": v[0], "offset": v[1]} for k, v in self._offsets.items()}).encode(), append=False)
                os.replace(tmp, self._ckpt)
            except OSError:
                self._stats["spool_errors"] += 1
    def _parse(self, data: bytes, limit: int, seen: set[str], *, check_global: bool = True) -> tuple[list[_sc.SpoolRow], list[str], int, int]:
        evs, sids, errs, pos = [], [], 0, 0
        while len(evs) < limit and (nl := data.find(b"\n", pos)) >= 0:
            raw, pos = data[pos : nl + 1], nl + 1
            try:
                obj = json.loads(raw.decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError
            except (UnicodeDecodeError, ValueError):
                errs += 1
                continue
            if isinstance(sid := obj.get("_spool_id"), str) and sid:
                if (check_global and sid in self._seen) or sid in seen:
                    continue
                seen.add(sid)
                sids.append(sid)
            evs.append(obj)
        return evs, sids, errs, pos
    def _read_seg(self, name: str, limit: int, seen: set[str], spec: tuple[int | None, SegmentKey | None, bool] | int | None = None) -> _SegOut:
        start_offset, expected_key, keyed_offset = spec if isinstance(spec, tuple) else (spec, None, False)
        try:
            path = _sc.resolve_segment_path(self._cfg.spool_dir, name)
            fd, st = _sc.open_regular_ro(path)
            with os.fdopen(fd, "rb") as fh:
                if expected_key is not None and not _same_fd_key(fh, st, expected_key):
                    return [], [], 0, None, 0
                ino, cur = self._offsets.get(name, (st.st_ino, 0))
                req = cur if start_offset is None else start_offset
                if (off := 0 if (not keyed_offset and ino != st.st_ino) or req < 0 or st.st_size < req else req) >= st.st_size:
                    return [], [], 0, None, off
                cap = min(max(self._cfg.max_line_bytes * limit, 65536), 4 << 20)
                _ = fh.seek(off)
                chunk = fh.read(cap)
            if expected_key is not None and _lstat_if_same(path, st) is None:
                return [], [], 0, None, 0
        except OSError:
            return [], [], 1, None, 0
        ev, sids, errs, used = self._parse(chunk, limit, seen, check_global=(start_offset is None))
        if len(ev) < limit and used < len(chunk):
            used, errs = _apply_tail_reap(path, name, st, (off, len(chunk), cap, used, errs))
        return ev, sids, errs, ((st.st_ino, off + used) if used > 0 else None), off
    def _scan_locked(self, max_events: int | None, offsets: Mapping[str, int] | None, keyed: bool) -> list[tuple[str, SegmentKey | None, _SegOut]]:
        self._load_ckpt()
        lim, rows, seen, count = max(1, as_int(max_events, self._cfg.ingest_batch_size)), list[tuple[str, SegmentKey | None, _SegOut]](), set[str](), 0
        for name in _sc.list_segments(self._cfg.spool_dir):
            if count >= lim:
                break
            try:
                key = _sc.build_segment_key(self._cfg.spool_dir, name) if keyed else None
            except OSError:
                continue
            uid_hit = bool(offsets is not None and key and key.segment_uid in offsets)
            start = None if offsets is None else (offsets[key.segment_uid] if uid_hit and key else offsets.get(name, 0))
            out = self._read_seg(name, lim - count, seen, (start, key, uid_hit))
            rows.append((name, key, out))
            count += len(out[0])
        return rows
    def read_batch(self, max_events: int | None = None) -> _sc.SpoolBatch:
        if not self.is_enabled():
            return [], {}, 0, []
        with self._lock:
            evs, sids, offs, errs = [], [], {}, 0
            for name, _, (ev, ids, err, new_off, _) in self._scan_locked(max_events, None, False):
                evs, sids, errs = evs + ev, sids + ids, errs + err
                if new_off is not None:
                    offs[name] = new_off
            return evs, offs, errs, sids
    def read_batch_with_keys(self, max_events: int | None = None, *, offsets: Mapping[str, int] | None = None) -> list[SegmentBatch]:
        if not self.is_enabled():
            return []
        with self._lock:
            rows = self._scan_locked(max_events, offsets, True)
            return [SegmentBatch(k, tuple(ev), a, no[1] if no else a, e, tuple(ids)) for _, k, (ev, ids, e, no, a) in rows if k and (ev or no)]
    def commit_batch(self, batch: _sc.SpoolBatch, ingested: int) -> None:
        _, offs, errs, sids = batch
        with self._lock:
            self._offsets.update(offs)
            self._stats["spool_ingested"], self._stats["spool_errors"] = self._stats["spool_ingested"] + max(0, ingested), self._stats["spool_errors"] + max(0, errs)
            self._seen.update((s, None) for s in sids)
            while len(self._seen) > self._cfg.dedup_window:
                del self._seen[next(iter(self._seen))]
            pruned = _sc.prune_ingested_segments(self._cfg.spool_dir, self._offsets, mutate_offsets=True)
            if offs or pruned > 0:
                self._save_ckpt()
    def _hol_key(self, offs: Mapping[str, _sc.SpoolOffset]) -> _sq.HolKey:
        if not offs:
            return ("", 0, 0)
        name = min(offs, key=_sc.segment_sort_key)
        (ino, new_off), (cur_ino, cur_off) = offs[name], self._offsets.get(name, (offs[name][0], 0))
        return (name, ino, cur_off if cur_ino == ino and cur_off <= new_off else 0)
    def _handle_write_failure(self, batch: _sc.SpoolBatch, fn: _sc.WriteFn, on_drop: _sc.DropFn | None, is_db_healthy: _sq.HealthFn | None = None) -> tuple[bool, int]:
        with self._lock:
            self._stats["spool_db_failures"] += 1
            key = self._hol_key(batch[1])
            triggered = self._poison_gate.record_failure(key, float(self._clock()), self._cfg.poison_max_retries, self._cfg.poison_min_age_s)
            prior = set(self._poison_gate.saved_indices(key))
        if not triggered:
            return False, 0
        res = _sq.isolate_poison_batch(batch[0], lambda rows: _invoke_write(fn, rows), self._qtarget, is_db_healthy=is_db_healthy, saved_indices=prior)
        if res.systemic_outage or (res.poison > 0 and res.quarantined < res.poison):
            with self._lock:
                self._poison_gate.mark_saved(key, res.saved_indices)
                self._stats["spool_ingested"], self._stats["spool_quarantine_errors"] = self._stats["spool_ingested"] + res.saved, self._stats["spool_quarantine_errors"] + (0 if res.systemic_outage else 1)
            return False, res.saved
        self.commit_batch(batch, res.saved)
        with self._lock:
            self._poison_gate.clear()
            self._stats["spool_poison_skipped"], self._stats["spool_poison_dropped_rows"] = self._stats["spool_poison_skipped"] + int(res.poison > 0), self._stats["spool_poison_dropped_rows"] + res.poison
        if res.poison > 0 and on_drop is not None:
            on_drop(res.poison)
        return True, res.saved
    def ingest_batches(self, fn: _sc.WriteFn, bs: int, max_b: int | None = None, *, on_drop: _sc.DropFn | None = None, is_db_healthy: _sq.HealthFn | None = None) -> int:
        if not self.is_enabled():
            return 0
        total, done = 0, 0
        with self._ingest_lock:
            while max_b is None or done < max_b:
                if not (b := self.read_batch(bs))[0] and not b[1]:
                    self.commit_batch(b, 0)
                    break
                with self._lock:
                    already = self._poison_gate.saved_indices(self._hol_key(b[1]))
                if (w := _invoke_write(fn, _sq.filter_unsaved_rows(b[0], already))) is None:
                    resolved, saved = self._handle_write_failure(b, fn, on_drop, is_db_healthy)
                    total += saved
                    if not resolved:
                        break
                else:
                    self.commit_batch(b, w)
                    with self._lock:
                        self._poison_gate.clear()
                    total += w
                done += 1
        return total
    def _inspect_dir(self) -> tuple[int, int, bool]:
        with self._lock:
            self._load_ckpt()
            return _sc.inspect_spool_dir(self._cfg.spool_dir, self._offsets, self._cfg.max_files, self._cfg.effective_source_cap())
    def lag_bytes(self) -> int: return self._inspect_dir()[0]
    def status_snapshot(self) -> dict[str, Any]:
        en = self.is_enabled()
        lag, segs, overflow = self._inspect_dir() if en else (0, 0, False)
        with self._lock:
            return {"enabled": en, "spool_lag_bytes": lag, "spool_segments": segs, "spool_overflow": overflow, **self._stats}
