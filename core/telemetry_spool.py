"""Неблокирующий NDJSON-спул для единого DuckDB-писателя телеметрии (хаб :9882)."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Mapping
from typing import Any

from core.telemetry_spool_common import (
    SEG_PREFIX,
    SEG_SUFFIX,
    WRITER_KEYS,
    SpoolConfig,
    bridge_telemetry_enabled,
    count_source_segments,
    is_pid_alive,
    list_segments,
    parse_segment_meta,
    prune_ingested_segments,
    read_ckpt_offsets,
    resolve_spool_config,
    sanitize_source,
    write_600,
)
from core.telemetry_spool_ingest import SpoolIngester

_write_600 = write_600
_segments = list_segments


class SpoolWriter:
    """Писатель NDJSON-сегментов суб-моста с fair-квотой и dead-PID чисткой до overflow."""

    def __init__(self, bridge_source: str, config: SpoolConfig) -> None:
        self._src, self._cfg = sanitize_source(bridge_source), config
        self._lock, self._pid = threading.Lock(), os.getpid()
        self._gen = self._seq = 0
        self._counters: dict[str, int] = dict.fromkeys(WRITER_KEYS, 0)

    def _at_cap(self, segs: list[str]) -> bool:
        if len(segs) >= self._cfg.max_files:
            return True
        return (
            count_source_segments(segs, self._src) >= self._cfg.effective_source_cap()
        )

    def _select_target(self, line_len: int) -> str | None:
        sdir = self._cfg.spool_dir
        created = not os.path.isdir(sdir)
        os.makedirs(sdir, mode=0o700, exist_ok=True)
        if created:
            os.chmod(sdir, 0o700)
        pref = os.path.join(sdir, f"{SEG_PREFIX}{self._src}-{self._pid}-")
        path = f"{pref}{self._gen:06d}{SEG_SUFFIX}"
        size = os.stat(path).st_size if os.path.exists(path) else -1
        if size > 0 and size + line_len > self._cfg.max_file_bytes:
            self._gen += 1
            path, size = f"{pref}{self._gen:06d}{SEG_SUFFIX}", -1
        if size >= 0:
            return path
        segs = list_segments(sdir)
        if self._at_cap(segs):
            prune_ingested_segments(sdir, read_ckpt_offsets(sdir), mutate_offsets=False)
            segs = list_segments(sdir)
        return None if self._at_cap(segs) else path

    def write_event(self, payload: Mapping[str, Any]) -> bool:
        try:
            with self._lock:
                self._seq += 1
                sid = f"{self._pid}-{self._seq}-{time.time_ns()}"
                rec = {"_spool_id": sid, **payload}
                raw = (
                    json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode()
                    + b"\n"
                )
                if len(raw) > self._cfg.max_line_bytes:
                    self._counters["dropped_oversize"] += 1
                    return False
                if (path := self._select_target(len(raw))) is None:
                    self._counters["dropped_overflow"] += 1
                    return False
                write_600(path, raw, append=True)
                self._counters["written"] += 1
                return True
        except (OSError, TypeError, ValueError):
            with self._lock:
                self._counters["io_errors"] += 1
            return False

    def counters(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counters)


__all__ = [
    "SpoolConfig",
    "SpoolIngester",
    "SpoolWriter",
    "bridge_telemetry_enabled",
    "is_pid_alive",
    "parse_segment_meta",
    "resolve_spool_config",
]
