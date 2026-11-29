"""Финализация usage и bounded terminal_drain до usage_snapshot в agy-bridge (D4, W3)."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Mapping, MutableMapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from core.turn_usage_fsm import StepUsageSnapshot, resolve_turn_usage

_AGY_STATE_STATUS: Mapping[str, int] = MappingProxyType(
    {"timeout": 504, "idle_timeout": 504, "capacity_exhausted": 429, "client_gone": 499, "launcher_unavailable": 503}
)
_emitter_lock, _emitter_dir = threading.Lock(), ""
_emitter: Any = None


def _remaining(deadline: float, clock: Callable[[], float]) -> float:
    return max(0.0, deadline - clock())


def ensure_drained_before_usage(
    run: object,
    out: MutableMapping[str, object],
    *,
    drain_max_s: float,
    enabled: bool = True,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Short-circuit (0 мс) на штатном _finish_done; иначе bounded terminal_drain + retained_events + join."""
    early = any((bool(out.get("tool_turn_stop")), bool(out.get("tool_turn_clean_eof"))))
    did_drain = False
    if all((enabled, early)):
        deadline = clock() + max(0.0, float(drain_max_s))
        drain_fn = getattr(run, "terminal_drain", None)
        if callable(drain_fn):
            rem = _remaining(deadline, clock)
            drained = drain_fn(rem)
            if isinstance(drained, (list, tuple)):
                if drained:
                    existing = out.get("retained_events")
                    buf = list(cast("list[object]", existing)) if isinstance(existing, list) else []
                    buf.extend(cast("list[object] | tuple[object, ...]", drained))
                    out["retained_events"] = buf
        tail = getattr(run, "_tail", None)
        if isinstance(tail, type(None)):
            tail = getattr(run, "tail", None)
        thread = getattr(tail, "thread", None)
        join_fn = getattr(thread, "join", None)
        rem_join = _remaining(deadline, clock)
        if all((callable(join_fn), rem_join > 0.0)):
            if callable(join_fn):
                _ = join_fn(timeout=rem_join)
        did_drain = True
    emit_agy_turn_telemetry(run, out)
    return did_drain


def resolve_and_log_step_usage(
    out: MutableMapping[str, object],
    snap: StepUsageSnapshot | None,
    window: int | None,
    resume: bool,
    log_fn: Callable[[str], None],
) -> dict[str, object]:
    """Вычисляет usage через core.turn_usage_fsm, логирует диагностику и возвращает resolved."""
    res = resolve_turn_usage(out, snap, window, resume)
    for msg in res.log_messages:
        log_fn(msg)
    return res.resolved


def format_usage_log_fields(
    resolved: object,
    safe_val: Callable[[str], str],
    num_text: Callable[[object], str],
) -> str:
    """Форматирует числовую диагностику usage для строки done."""
    out = ""
    if isinstance(resolved, dict):
        info = cast("dict[str, object]", resolved)
        raw_wire = info.get("wire")
        wire = cast("dict[str, object]", raw_wire) if isinstance(raw_wire, dict) else {}
        raw_src = info.get("source")
        src = safe_val(raw_src) if isinstance(raw_src, str) else ""
        raw_reason = info.get("reason")
        reason = safe_val(raw_reason) if isinstance(raw_reason, str) else ""
        out = (
            " usage_source=%s reason=%s step_idx=%s prompt=%s cached=%s completion=%s "
            "total=%s completeness=%d inconsistent=%d raw_in=%s raw_out=%s "
            "raw_thinking=%s raw_total=%s raw_cache=%s"
            % (
                src,
                reason if reason else "-",
                num_text(info.get("step_idx")),
                num_text(wire.get("prompt_tokens")),
                num_text(info.get("cached")),
                num_text(wire.get("completion_tokens")),
                num_text(wire.get("total_tokens")),
                int(bool(info.get("completeness"))),
                int(bool(info.get("inconsistent"))),
                num_text(info.get("raw_in")),
                num_text(info.get("raw_out")),
                num_text(info.get("raw_thinking")),
                num_text(info.get("raw_total")),
                num_text(info.get("raw_cache")),
            )
        )
    return out


def _agy_emitter() -> Any:
    global _emitter, _emitter_dir
    root = str(Path(__file__).resolve().parents[3])
    if root not in sys.path:
        sys.path.insert(0, root)
    from core.telemetry_bridge_emit import BridgeTelemetryEmitter
    from core.telemetry_spool import bridge_telemetry_enabled, resolve_spool_config

    if not bridge_telemetry_enabled():
        return None
    spool_dir = resolve_spool_config().spool_dir
    with _emitter_lock:
        if _emitter is None or _emitter_dir != spool_dir:
            _emitter, _emitter_dir = BridgeTelemetryEmitter("agy-bridge"), spool_dir
        return _emitter


def _int_or_zero(value: object) -> int:
    try:
        return int(value) if isinstance(value, (int, float, str)) and not isinstance(value, bool) else 0
    except ValueError:
        return 0


def _agy_usage(out: Mapping[str, object]) -> dict[str, object]:
    raw = out.get("usage")
    if not isinstance(raw, Mapping):
        return {"usage_present": False}
    prompt = _int_or_zero(raw.get("prompt_tokens") or raw.get("input_tokens"))
    comp = _int_or_zero(raw.get("completion_tokens") or raw.get("output_tokens"))
    cached = _int_or_zero(raw.get("cached_tokens") or raw.get("cache_read_input_tokens"))
    total = _int_or_zero(raw.get("total_tokens")) or (prompt + comp)
    present = any(k in raw for k in ("prompt_tokens", "input_tokens", "completion_tokens", "output_tokens", "total_tokens"))
    return {"prompt_tokens": prompt, "completion_tokens": comp, "cached_tokens": cached, "total_tokens": total, "usage_present": present}


def _agy_status_error(out: Mapping[str, object]) -> tuple[int, str | None]:
    state = str(out.get("state") or "")
    if state == "done" and out.get("rc") in (None, 0):
        return 200, None
    up = out.get("upstream_status_code")
    status = up if isinstance(up, int) and 100 <= up <= 599 else _AGY_STATE_STATUS.get(state, 502)
    err = str(out.get("err") or out.get("error") or "")
    return status, ":".join(filter(None, (state, err))) or "agy_error"


def _build_agy_event(run: object, out: Mapping[str, object]) -> dict[str, object]:
    res = out.get("result")
    model = getattr(run, "model", None) or (res.get("model") if isinstance(res, Mapping) else None) or out.get("model") or ""
    dur_s, started = out.get("duration_s"), getattr(run, "started", None)
    if isinstance(dur_s, (int, float)):
        total_ms = max(0.0, float(dur_s) * 1000.0)
    elif isinstance(started, (int, float)):
        total_ms = max(0.0, (time.monotonic() - float(started)) * 1000.0)
    else:
        total_ms = 0.0
    status, error_type = _agy_status_error(out)
    chunks = getattr(run, "stream_chunks", 0)
    return {
        "request_id": getattr(run, "req_id", None), "turn_id": getattr(run, "turn_id", None),
        "model": str(model), "backend_id": "agy", "route_mode": "cli", "bridge_source": "agy-bridge",
        "status_code": status, "error_type": error_type, "total_ms": total_ms,
        "stream_chunks": chunks if isinstance(chunks, int) else 0,
        "response_bytes": len(str(out.get("text") or "").encode("utf-8")), **_agy_usage(out),
    }


def emit_agy_turn_telemetry(run: object, out: Mapping[str, object]) -> bool:
    """Неблокирующе пишет итог хода agy-bridge в NDJSON-спул (gate BRIDGE_TELEMETRY_BRIDGES)."""
    try:
        emitter = _agy_emitter()
        return bool(emitter.emit(_build_agy_event(run, out))) if emitter is not None else False
    except Exception:  # noqa: BLE001 - телеметрия никогда не ломает финализацию хода
        return False
