"""Чтение телеметрии: SQL-агрегаты и lock-free O(1) срез наблюдаемости из MetricsSnapshot."""

from __future__ import annotations

import math
import queue
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

from core.telemetry_contracts import MetricsSnapshot, SnapshotProvider
from core.telemetry_flow import build_architecture_flow
from core.telemetry_sql import (
    BACKEND_COLS,
    CLIENT_COLS,
    DAY_COLS,
    HOUR_COLS,
    MODEL_COLS,
    NAMES,
    ROLE_COLS,
    SUMMARY_COLS,
    add_aliases,
    clean_row,
    opt,
    select_aggregates,
)
from core.telemetry_util import as_float, as_int, first_truthy
from core.usage_analytics import (
    AnomalyThresholds,
    compute_cache_hit_pct,
    detect_prompt_anomalies,
    enrich_with_cache_hit,
)


CONFIG_KEYS = ("queue_maxsize", "flush_interval_ms", "batch_size", "retention_days", "max_rows", "recent_limit",
               "prune_interval_s", "window_min_h", "window_max_h", "limit_max", "flush_max_batches", "prune_retry_s",
               "max_field_len", "redact_scan_factor", "redact_scan_min", "anomaly_max_candidates",
               "prompt_spike_ratio", "prompt_spike_min_turn", "prompt_spike_min_day")

RECENT_NAMES = ", ".join(name for name in NAMES if name not in ("client_port", "auth_mode"))
ANOMALY_CANDIDATES_SQL = (
    "SELECT request_id, model, backend_id, subagent_role, subagent_id, prompt_tokens, cached_tokens, "
    "ts_epoch, ts_iso FROM bridge_requests WHERE ts_epoch >= ? AND COALESCE(prompt_tokens, 0) >= ? "
    "ORDER BY prompt_tokens DESC, ts_epoch ASC LIMIT ?")


class TelemetryReader:
    """Состояние стора, SQL-агрегаты и неизменяемый снимок runtime-метрик без I/O на HTTP-потоке."""

    def __init__(self, db_path: str | None, cfg: Mapping[str, Any]) -> None:
        self._c: dict[str, Any] = {key: opt(key, cfg) for key in CONFIG_KEYS}
        self._queue: queue.Queue[Mapping[str, Any]] = queue.Queue(maxsize=max(1, as_int(self._c["queue_maxsize"])))
        self._db_lock, self._stat_lock = threading.RLock(), threading.Lock()
        self._stats = {"dropped_events": 0, "prune_errors": 0, "rollback_errors": 0, "usage_log_errors": 0}
        self._con: Any = None
        self._ready = False
        self._split_store = False
        self.recent_limit = as_int(self._c["recent_limit"])
        self.engine, self.db_path = "disabled", str(first_truthy(db_path, opt("db_path", cfg)))
        self._snapshot_provider: SnapshotProvider | None = None
        self._runtime_metrics = MetricsSnapshot()

    def ensure_open(self) -> bool:
        raise NotImplementedError

    def set_snapshot_provider(self, provider: SnapshotProvider) -> None:
        """Подключить внешний поставщик неизменяемых runtime-метрик."""
        self._snapshot_provider = provider

    def runtime_snapshot(self) -> MetricsSnapshot:
        """O(1)-снимок без обращения к SQLite/спулу; провайдер обязан только читать память."""
        if self._snapshot_provider is not None:
            return self._snapshot_provider.get_snapshot()
        return self._runtime_metrics

    def usage_log_status(self) -> dict[str, Any]:
        """Снимок состояния ротационного usage-лога (в базовом reader отключён)."""
        return {"enabled": False}

    def spool_status(self) -> dict[str, Any]:
        """Снимок состояния NDJSON-спула суб-мостов (в базовом reader отключён)."""
        return {
            "enabled": False, "spool_ingested": 0, "spool_errors": 0, "spool_lag_bytes": 0,
            "spool_segments": 0, "spool_overflow": False, "spool_db_failures": 0,
            "spool_poison_skipped": 0, "spool_poison_dropped_rows": 0, "spool_quarantine_errors": 0,
        }

    def is_db_healthy(self) -> bool:
        """Лёгкая проба соединения БД (SELECT 1 под db_lock) для отличия outage от poison-строки."""
        with self._db_lock:
            if not self._ready or self._con is None:
                return False
            try:
                self._con.execute("SELECT 1").fetchone()
            except Exception:  # noqa: BLE001 - любой сбой пробы означает недоступность БД
                return False
            return True

    def _thresholds(self) -> AnomalyThresholds:
        """Пороги детектора всплесков prompt_tokens из конфигурации стора."""
        return AnomalyThresholds(
            ratio_threshold=as_float(self._c["prompt_spike_ratio"]),
            min_turn_prompt_tokens=as_int(self._c["prompt_spike_min_turn"]),
            min_day_prompt_tokens=as_int(self._c["prompt_spike_min_day"]),
        )

    def _anomaly_cap(self) -> int:
        """Верхняя граница полнооконных кандидатов аномалий (anomaly_max_candidates)."""
        return max(1, as_int(self._c["anomaly_max_candidates"]))

    def _query(self, sql: str, params: Sequence[Any] = (), rate: bool = False) -> list[dict[str, Any]]:
        """SELECT под замком: строки приводятся к скалярам, агрегаты получают ok_rate_pct."""
        with self._db_lock:
            cur = self._con.execute(sql, list(params))
            cols = [d[0] for d in cur.description]
            return [clean_row(dict(zip(cols, row)), rate) for row in cur.fetchall()]

    def _group(self, keys: str, names: Sequence[str], bounds: tuple[float, int], rate: bool = True) -> list[dict[str, Any]]:
        """GROUP BY-разрез за окно: сортировка по числу запросов, затем по ключу."""
        return self._query(
            f"SELECT {keys}, {select_aggregates(names)} FROM bridge_requests WHERE ts_epoch >= ? "
            f"GROUP BY {keys} ORDER BY requests DESC, {keys} LIMIT ?", list(bounds), rate)

    def get_telemetry_payload(self, window_hours: float = 24.0, limit: int = 100) -> dict[str, Any]:
        """SQL-агрегаты плюс полный совместимый lock-free срез runtime из MetricsSnapshot."""
        live = self.ensure_open()
        with self._stat_lock:
            stats = dict(self._stats)
        snapshot = self.runtime_snapshot()
        usage_log = self.usage_log_status()
        payload: dict[str, Any] = {
            "enabled": live, "disabled": not live or self.engine == "disabled",
            "engine": self.engine, "split_store": bool(self._split_store), "db_path": self.db_path,
            "window_hours": self._window(window_hours), "generated_at": time.time(),
            "dropped_events": stats["dropped_events"], "prune_errors": stats["prune_errors"],
            "usage_log_errors": stats["usage_log_errors"] + as_int(usage_log.get("usage_log_errors")),
            "queue_size": self._queue.qsize(), "spool_status": _spool_payload(self.spool_status(), snapshot),
            "summary": {**add_aliases(dict.fromkeys([*SUMMARY_COLS, "ok_rate_pct"], 0)), "cache_hit_pct": 0.0},
            "by_model": [], "by_backend": [], "by_client": [], "by_hour": [],
            "by_day": [], "by_role": [], "recent_requests": [],
            "prompt_anomalies": [], "anomalies_candidates_truncated": False, "usage_log": usage_log,
            **_runtime_payload(snapshot),
        }
        since = payload["generated_at"] - payload["window_hours"] * 3600.0
        raw = None
        if all((live, self._ready)):
            with self._db_lock:  # F-006/F-021: один атомарный снимок — весь SQL в одном захвате db_lock
                raw = self._fill(since, self._limit(limit)) if all((live, self._ready)) else None
        if raw is not None:  # Python-обработка (enrich/аномалии/flow) строго снаружи db_lock
            self._postprocess(payload, raw)
        payload["summary"]["dropped_events"] = stats["dropped_events"]  # KPI «движок БД» в UI читает summary
        payload["architecture_flow"] = build_architecture_flow(
            payload["by_backend"], [] if raw is None else raw["callers"], payload["summary"])
        return payload

    def _fill(self, since: float, limit: int) -> dict[str, Any]:
        """Собрать сырые SQL-разрезы и полнооконных кандидатов аномалий (замок держит вызывающий)."""
        return {
            "summary": self._query(
                f"SELECT {select_aggregates(SUMMARY_COLS)} FROM bridge_requests WHERE ts_epoch >= ?",
                [since], True)[0],
            "by_model": self._group("model, backend_id", MODEL_COLS, (since, limit)),
            "by_backend": self._group("backend_id, route_mode, outbound_target, egress_proxy", BACKEND_COLS, (since, limit)),
            "by_client": self._group(
                "client_kind, subagent_role, subagent_id, user_agent, client_ip", CLIENT_COLS, (since, limit), False),
            "by_hour": self._query(
                f"SELECT substr(ts_iso, 1, 13) AS hour_bucket, {select_aggregates(HOUR_COLS)} FROM bridge_requests "
                "WHERE ts_epoch >= ? GROUP BY substr(ts_iso, 1, 13) ORDER BY hour_bucket", [since]),
            "by_day": self._query(
                f"SELECT substr(ts_iso, 1, 10) AS day, {select_aggregates(DAY_COLS)} FROM bridge_requests "
                "WHERE ts_epoch >= ? GROUP BY substr(ts_iso, 1, 10) ORDER BY day", [since], True),
            "by_role": self._query(
                f"SELECT subagent_role, subagent_id, {select_aggregates(ROLE_COLS)} FROM bridge_requests "
                "WHERE ts_epoch >= ? GROUP BY subagent_role, subagent_id "
                "ORDER BY prompt_tokens DESC, requests DESC LIMIT ?", [since, limit], True),
            "recent": self._query(
                f"SELECT {RECENT_NAMES} FROM bridge_requests WHERE ts_epoch >= ? ORDER BY ts_epoch DESC LIMIT ?",
                [since, limit]),
            "candidates": self._query(
                ANOMALY_CANDIDATES_SQL,
                [since, self._thresholds().min_turn_prompt_tokens, self._anomaly_cap() + 1]),
            "callers": self._query(
                "SELECT client_kind, subagent_role, user_agent, COUNT(*) AS requests FROM bridge_requests "
                "WHERE ts_epoch >= ? GROUP BY client_kind, subagent_role, user_agent", [since]),
        }

    def _postprocess(self, payload: dict[str, Any], raw: Mapping[str, Any]) -> None:
        """Чистая Python-обработка снимка вне db_lock: кэш-хиты, аномалии, дедуп turn-кандидатов."""
        summary = raw["summary"]
        summary["cache_hit_pct"] = compute_cache_hit_pct(summary.get("cached_tokens"), summary.get("prompt_tokens"))
        payload["summary"] = summary
        payload["by_model"] = enrich_with_cache_hit(raw["by_model"])
        payload["by_backend"] = raw["by_backend"]
        payload["by_client"] = raw["by_client"]
        payload["by_hour"] = [{**row, "hour_bucket": f"{row['hour_bucket']}:00:00Z"} for row in raw["by_hour"]]
        payload["by_day"] = enrich_with_cache_hit(raw["by_day"])
        payload["by_role"] = enrich_with_cache_hit(raw["by_role"])
        recent = [{**row, "stream": bool(row["stream"]),
                   "usage_present": None if row.get("usage_present") is None else bool(row["usage_present"])}
                  for row in raw["recent"]]
        payload["recent_requests"] = recent
        candidates = raw["candidates"]
        payload["anomalies_candidates_truncated"] = len(candidates) > self._anomaly_cap()
        turns: dict[str, Mapping[str, Any]] = {str(row.get("request_id")): row for row in candidates}
        turns.update({str(row.get("request_id")): row for row in recent})
        payload["prompt_anomalies"] = detect_prompt_anomalies(
            payload["by_day"], list(turns.values()), self._thresholds())

    def _window(self, window_hours: float) -> float:
        """Окно в часах, зажатое в [window_min_h, window_max_h]; NaN и мусор -> 24 часа."""
        lo, hi = as_float(self._c["window_min_h"]), as_float(self._c["window_max_h"])
        value = as_float(window_hours, 24.0)
        return max(lo, min(hi, (value, 24.0)[math.isnan(value)]))

    def _limit(self, limit: int) -> int:
        """Лимит строк recent, зажатый в [1, limit_max]; мусор -> recent_limit."""
        return max(1, min(as_int(self._c["limit_max"]), as_int(limit, self.recent_limit)))


def _runtime_payload(snapshot: MetricsSnapshot) -> dict[str, Any]:
    """Оперативные поля плоским срезом; только память, без файлов/BD/блокировок."""
    return {
        "spool_lag_bytes": snapshot.spool_lag_bytes,
        "rows_per_flush": snapshot.rows_per_flush,
        "db_backend_configured": snapshot.db_backend_configured,
        "db_backend_effective": snapshot.db_backend_effective,
        "db_fallback_used": snapshot.db_fallback_used,
        "db_fallback_reason": snapshot.db_fallback_reason,
        "sink_states": dict(snapshot.sink_states),
        "sink_overflow_counts": dict(snapshot.sink_overflow_counts),
        "quality_audit": asdict(snapshot.quality),
        "session_index": asdict(snapshot.session_index),
    }


def _spool_payload(self_spool: Mapping[str, Any], snapshot: MetricsSnapshot) -> dict[str, Any]:
    """Обратная совместимость spool_status: live-счетчики плюс lag из runtime snapshot."""
    spool = dict(self_spool)
    lag = snapshot.spool_lag_bytes
    if lag > as_int(spool.get("spool_lag_bytes")):
        spool["spool_lag_bytes"] = lag
        spool["enabled"] = bool(spool.get("enabled") or lag > 0)
    return spool
