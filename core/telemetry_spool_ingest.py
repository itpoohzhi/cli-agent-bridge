"""Хаб-ингестер NDJSON-спула: чекпойнт, dead-PID prune, torn-tail reaper и anti-HOL poison retry."""

from __future__ import annotations

import collections
import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from core import telemetry_spool_common as _sc
from core.telemetry_spool_quarantine import (
    HealthFn,
    HolKey,
    PoisonRetryGate,
    isolate_poison_batch,
)
from core.telemetry_util import as_int

_Parsed = tuple[list[_sc.SpoolRow], list[str], int, int]
_SegOut = tuple[list[_sc.SpoolRow], list[str], int, _sc.SpoolOffset | None]


class SpoolIngester:
    """Читатель сегментов спула для единого писателя БД с liveness-prune и bounded poison-quarantine."""

    def __init__(
        self, config: _sc.SpoolConfig, *, clock: Callable[[], float] | None = None
    ) -> None:
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._cfg = config
        self._clock: Callable[[], float] = time.monotonic if clock is None else clock
        self._ckpt = os.path.join(config.spool_dir, _sc.CKPT_NAME)
        self._lock, self._ingest_lock = threading.Lock(), threading.Lock()
        self._offsets: dict[str, _sc.SpoolOffset] = {}
        self._seen: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._poison_gate = PoisonRetryGate()
        self._ingested = self._errors = self._db_failures = 0
        self._poison_skipped = self._poison_dropped_rows = self._quarantine_errors = 0
        self._ckpt_loaded = False

    def is_enabled(self) -> bool:
        en = self._cfg.enabled
        return _sc.bridge_telemetry_enabled() if en is None else en

    def _load_ckpt(self) -> None:
        if self._ckpt_loaded:
            return
        self._ckpt_loaded = True
        self._offsets.update(_sc.read_ckpt_offsets(self._cfg.spool_dir))

    def _save_ckpt(self) -> None:
        if not os.path.isdir(self._cfg.spool_dir):
            return
        body = {k: {"ino": v[0], "offset": v[1]} for k, v in self._offsets.items()}
        tmp = f"{self._ckpt}.{os.getpid()}.tmp"
        try:
            _sc.write_600(tmp, json.dumps(body).encode(), append=False)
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

    def _can_reap_torn_tail(self, path: str, name: str, st: os.stat_result) -> bool:
        if not _sc.is_dead_segment(name):
            return False
        try:
            st2 = os.stat(path)
        except OSError:
            return False
        return st2.st_ino == st.st_ino and st2.st_size == st.st_size

    def _apply_tail_reap(
        self,
        path: str,
        name: str,
        st: os.stat_result,
        info: tuple[int, int, int, int, int],
    ) -> tuple[int, int]:
        off, chunk_len, cap, used, errs = info
        eof = off + chunk_len >= st.st_size
        if eof and self._can_reap_torn_tail(path, name, st):
            return chunk_len, errs + 1
        if not eof and used == 0 and chunk_len >= cap:
            return chunk_len, errs + 1
        return used, errs

    def _read_seg(self, name: str, limit: int, seen: set[str]) -> _SegOut:
        path = os.path.join(self._cfg.spool_dir, name)
        try:
            st = os.stat(path)
            ino, off = self._offsets.get(name, (st.st_ino, 0))
            off = 0 if ino != st.st_ino or st.st_size < off else off
            if off >= st.st_size:
                return [], [], 0, None
            cap = min(max(self._cfg.max_line_bytes * limit, 65536), 4 << 20)
            with open(path, "rb") as fh:
                fh.seek(off)
                chunk = fh.read(cap)
        except OSError:
            return [], [], 1, None
        ev, sids, errs, used = self._parse(chunk, limit, seen)
        if len(ev) < limit and used < len(chunk):
            used, errs = self._apply_tail_reap(
                path, name, st, (off, len(chunk), cap, used, errs)
            )
        return ev, sids, errs, ((st.st_ino, off + used) if used > 0 else None)

    def read_batch(self, max_events: int | None = None) -> _sc.SpoolBatch:
        if not self.is_enabled():
            return [], {}, 0, []
        lim = max(1, as_int(max_events, self._cfg.ingest_batch_size))
        with self._lock:
            self._load_ckpt()
            evs, sids, offs, errs, seen = [], [], {}, 0, set[str]()
            for name in _sc.list_segments(self._cfg.spool_dir):
                if len(evs) >= lim:
                    break
                ev, ids, err, new_off = self._read_seg(name, lim - len(evs), seen)
                evs, sids, errs = evs + ev, sids + ids, errs + err
                if new_off is not None:
                    offs[name] = new_off
            return evs, offs, errs, sids

    def _prune_old(self) -> int:
        return _sc.prune_ingested_segments(
            self._cfg.spool_dir, self._offsets, mutate_offsets=True
        )

    def _prune_idle(self) -> None:
        with self._lock:
            self._load_ckpt()
            if self._prune_old() > 0:
                self._save_ckpt()

    def commit_batch(self, batch: _sc.SpoolBatch, ingested: int) -> None:
        _, offs, errs, sids = batch
        with self._lock:
            self._offsets.update(offs)
            self._ingested += max(0, ingested)
            self._errors += max(0, errs)
            self._seen.update((s, None) for s in sids)
            while len(self._seen) > self._cfg.dedup_window:
                self._seen.popitem(last=False)
            pruned = self._prune_old()
            if offs or pruned > 0:
                self._save_ckpt()

    def _hol_key(self, offs: Mapping[str, _sc.SpoolOffset]) -> HolKey:
        name = min(offs, key=_sc.segment_sort_key)
        new_ino, new_off = offs[name]
        cur_ino, cur_off = self._offsets.get(name, (new_ino, 0))
        start_off = cur_off if cur_ino == new_ino and cur_off <= new_off else 0
        return (name, new_ino, start_off)

    def _invoke_write(self, fn: _sc.WriteFn, events: list[_sc.SpoolRow]) -> int | None:
        if not events:
            return 0
        try:
            res = fn(events)
        except Exception:  # noqa: BLE001 - явный сбой БД должен ретраиться ограниченно
            return None
        return None if res is None else max(0, int(res))

    def _handle_write_failure(
        self,
        batch: _sc.SpoolBatch,
        fn: _sc.WriteFn,
        on_drop: _sc.DropFn | None,
        is_db_healthy: HealthFn | None = None,
    ) -> tuple[bool, int]:
        now = float(self._clock())
        with self._lock:
            self._db_failures += 1
            key = self._hol_key(batch[1]) if batch[1] else ("", 0, 0)
            triggered = self._poison_gate.record_failure(
                key, now, self._cfg.poison_max_retries, self._cfg.poison_min_age_s
            )
        if not triggered:
            return False, 0
        res = isolate_poison_batch(
            batch[0],
            lambda rows: self._invoke_write(fn, rows),
            self._cfg.spool_dir,
            self._cfg.quarantine_max_bytes,
            is_db_healthy=is_db_healthy,
        )
        if res.systemic_outage:
            return False, 0
        if res.poison > 0 and res.quarantined < res.poison:
            with self._lock:
                self._quarantine_errors += 1
            return False, 0
        with self._lock:
            self._poison_gate.clear()
            if res.poison > 0:
                self._poison_skipped += 1
                self._poison_dropped_rows += res.poison
        self.commit_batch(batch, res.saved)
        if res.poison > 0 and on_drop is not None:
            on_drop(res.poison)
        return True, res.saved

    def ingest_batches(
        self,
        fn: _sc.WriteFn,
        bs: int,
        max_b: int | None = None,
        *,
        on_drop: _sc.DropFn | None = None,
        is_db_healthy: HealthFn | None = None,
    ) -> int:
        if not self.is_enabled():
            return 0
        total, done = 0, 0
        with self._ingest_lock:
            while max_b is None or done < max_b:
                b = self.read_batch(bs)
                if not b[0] and not b[1]:
                    self._prune_idle()
                    break
                w = self._invoke_write(fn, b[0])
                if w is None:
                    resolved, saved = self._handle_write_failure(
                        b, fn, on_drop, is_db_healthy
                    )
                    if not resolved:
                        break
                    total, done = total + saved, done + 1
                    continue
                with self._lock:
                    self._poison_gate.clear()
                self.commit_batch(b, w)
                total, done = total + w, done + 1
        return total

    def _inspect_dir(self) -> tuple[int, int, bool]:
        total = 0
        by_src: dict[str, int] = {}
        with self._lock:
            self._load_ckpt()
            names = _sc.list_segments(self._cfg.spool_dir)
            for name in names:
                if (meta := _sc.parse_segment_meta(name)) is not None:
                    by_src[meta[0]] = by_src.get(meta[0], 0) + 1
                try:
                    st = os.stat(os.path.join(self._cfg.spool_dir, name))
                    ino, off = self._offsets.get(name, (st.st_ino, 0))
                    used = off if ino == st.st_ino and st.st_size >= off else 0
                    total += max(0, st.st_size - used)
                except OSError:
                    pass
        src_cap = self._cfg.effective_source_cap()
        overflow = len(names) >= self._cfg.max_files or any(
            c >= src_cap for c in by_src.values()
        )
        return total, len(names), overflow

    def lag_bytes(self) -> int:
        return self._inspect_dir()[0]

    def status_snapshot(self) -> dict[str, Any]:
        en = self.is_enabled()
        lag, segs, overflow = self._inspect_dir() if en else (0, 0, False)
        with self._lock:
            return {
                "enabled": en,
                "spool_ingested": self._ingested,
                "spool_errors": self._errors,
                "spool_lag_bytes": lag,
                "spool_segments": segs,
                "spool_overflow": overflow,
                "spool_db_failures": self._db_failures,
                "spool_poison_skipped": self._poison_skipped,
                "spool_poison_dropped_rows": self._poison_dropped_rows,
                "spool_quarantine_errors": self._quarantine_errors,
            }
