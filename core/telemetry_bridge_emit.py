"""Тонкий MRO-независимый эмиттер телеметрии для суб-мостов (`bridges/*`).

Гейтируется DynamicFlagSource("BRIDGE_TELEMETRY_BRIDGES", default=False). Не блокирует
горячий путь: редактирует скаляры через core.telemetry_sql.sanitize_scalar и сбрасывает
NDJSON-события в спул единого DuckDB-писателя хаба (:9882); при переполнении/ошибке I/O
отбрасывает событие и инкрементирует счётчик.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Mapping
from typing import Any

from core.hash_dual_run import apply_hash_telemetry_defaults
from core.telemetry_spool import (
    SpoolConfig,
    SpoolWriter,
    bridge_telemetry_enabled,
    resolve_spool_config,
)
from core.telemetry_sql import NAMES, opt, sanitize_scalar, scan_bound
from core.telemetry_util import as_float, as_int, first_truthy

_ALLOWED_FIELDS = frozenset(NAMES)
_CROSS_BRIDGE_FIELDS: tuple[str, ...] = (
    "turn_id",
    "canon_version",
    "history_digest_prefix",
    "fallback_count",
    "retry_count",
    "hash_mismatch_count",
    "bridge_source",
)


def _enrich_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """Обогатить копию события полями dual-run без затирания явных значений."""
    enriched = dict(event)
    applied = apply_hash_telemetry_defaults(enriched)
    if isinstance(applied, Mapping):
        enriched = dict(applied)
    for key in ("canon_version", "hash_mismatch_count"):
        if key in event and event[key] is not None:
            enriched[key] = event[key]
    return enriched


def _sanitize_event(
    event: Mapping[str, Any], bridge_source: str, max_len: int, scan_len: int
) -> dict[str, Any]:
    """Собрать allowlist-словарь скаляров с редакцией секретов и кросс-мостовыми полями."""
    limit = max(0, max_len)
    eff_scan = max(scan_len, limit)
    enriched = _enrich_event(event)
    clean: dict[str, Any] = {}
    for key in _ALLOWED_FIELDS:
        if key in enriched:
            clean[key] = sanitize_scalar(enriched[key], limit, eff_scan)
    source = first_truthy(
        clean.get("bridge_source"), sanitize_scalar(bridge_source, limit, eff_scan)
    )
    clean["bridge_source"] = source
    for key in _CROSS_BRIDGE_FIELDS:
        clean.setdefault(key, None)
    stamp = as_float(clean.get("ts_epoch"), math.nan)
    clean["ts_epoch"] = stamp if math.isfinite(stamp) else time.time()
    return clean


class BridgeTelemetryEmitter:
    """MRO-free неблокирующий эмиттер событий суб-моста в NDJSON-спул."""

    def __init__(
        self,
        bridge_source: str,
        *,
        cfg: Mapping[str, Any] | None = None,
        enabled: bool | None = None,
        spool_config: SpoolConfig | None = None,
    ) -> None:
        opts = cfg or {}
        self._bridge_source = bridge_source
        self._enabled = enabled
        self._cfg = spool_config or resolve_spool_config(opts)
        self._writer = SpoolWriter(bridge_source, self._cfg)
        limit = max(0, as_int(opt("max_field_len", opts)))
        self._max_len = limit
        self._scan_len = max(
            limit,
            scan_bound(
                limit,
                as_int(opt("redact_scan_factor", opts)),
                as_int(opt("redact_scan_min", opts)),
            ),
        )
        self._lock = threading.Lock()
        self._counters = {"emitted": 0, "dropped_disabled": 0, "dropped_error": 0}

    def is_enabled(self) -> bool:
        """Включена ли отправка событий суб-моста прямо сейчас."""
        return (
            bridge_telemetry_enabled() if self._enabled is None else bool(self._enabled)
        )

    def _bump(self, name: str) -> None:
        with self._lock:
            self._counters[name] += 1

    def emit(self, event: Mapping[str, Any]) -> bool:
        """Неблокирующе отредактировать и сбросить событие в спул; никогда не бросает."""
        if not self.is_enabled():
            self._bump("dropped_disabled")
            return False
        if not isinstance(event, Mapping):
            self._bump("dropped_error")
            return False
        try:
            payload = _sanitize_event(
                event, self._bridge_source, self._max_len, self._scan_len
            )
            ok = self._writer.write_event(payload)
        except Exception:  # noqa: BLE001 - телеметрия суб-моста никогда не ломает запрос
            self._bump("dropped_error")
            return False
        self._bump("emitted" if ok else "dropped_error")
        return ok

    record_request = emit

    def status_snapshot(self) -> dict[str, Any]:
        """Снимок счётчиков эмиттера и нижележащего NDJSON-писателя."""
        with self._lock:
            own = dict(self._counters)
        return {
            "enabled": self.is_enabled(),
            "bridge_source": self._bridge_source,
            **own,
            **self._writer.counters(),
        }


def create_bridge_emitter(
    bridge_source: str,
    cfg: Mapping[str, Any] | None = None,
    *,
    enabled: bool | None = None,
) -> BridgeTelemetryEmitter:
    """Фабрика BridgeTelemetryEmitter с конфигом из env/cfg."""
    return BridgeTelemetryEmitter(bridge_source, cfg=cfg, enabled=enabled)


def emit_bridge_event(
    bridge_source: str, event: Mapping[str, Any], cfg: Mapping[str, Any] | None = None
) -> bool:
    """Разовая неблокирующая отправка события суб-моста (gate BRIDGE_TELEMETRY_BRIDGES)."""
    return BridgeTelemetryEmitter(bridge_source, cfg=cfg).emit(event)


__all__ = [
    "BridgeTelemetryEmitter",
    "bridge_telemetry_enabled",
    "create_bridge_emitter",
    "emit_bridge_event",
]
