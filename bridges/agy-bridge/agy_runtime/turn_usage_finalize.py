"""Финализация usage и bounded terminal_drain до usage_snapshot в agy-bridge (D4, W3)."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping, MutableMapping
from types import MappingProxyType
from typing import Any, cast

from core.telemetry_bridge_emit import BridgeTelemetryEmitter
from core.telemetry_spool import bridge_telemetry_enabled, resolve_spool_config
from core.turn_usage_fsm import StepUsageSnapshot, resolve_turn_usage, should_emit_wire_usage
from core.usage_wire import CACHE_READ_KEYS, build_wire_usage_idempotent, extract_cache_read_tokens, positive_wire_usage

_AGY_STATE_STATUS: Mapping[str, int] = MappingProxyType(
    {"timeout": 504, "idle_timeout": 504, "capacity_exhausted": 429, "client_gone": 499, "launcher_unavailable": 503}
)
_USAGE_KEYS: tuple[str, ...] = (
    "prompt_tokens", "input_tokens", "completion_tokens", "output_tokens", "total_tokens",
    "prompt_tokens_details", "input_tokens_details", *CACHE_READ_KEYS,
)
_emitter_lock, _emitter_dir = threading.Lock(), ""
_emitter: BridgeTelemetryEmitter | None = None


def _finite_number(value: object) -> float | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value)
    except (OverflowError, ValueError):
        return None
    return None


def compute_turn_timing(
    run: object, out: Mapping[str, object], *, clock: Callable[[], float] = time.monotonic,
) -> tuple[int, float | None]:
    """Возвращает независимые wall-clock текущего хода и CLI cumulative."""
    started, now = _finite_number(getattr(run, "started", None)), _finite_number(clock())
    elapsed_ms = _finite_number((now - started) * 1000.0) if started is not None and now is not None else None
    wall_ms = max(0, round(elapsed_ms)) if elapsed_ms is not None else 0
    cumulative = _finite_number(out.get("duration_s"))
    return wall_ms, cumulative if cumulative is not None and cumulative >= 0.0 else None


def format_turn_timing_fields(out: Mapping[str, Any] | None) -> str:
    """Форматирует безопасный timing-хвост строки done."""
    fields = out if out is not None else {}
    wall = fields.get("turn_wall_ms")
    wall_ms = wall if isinstance(wall, int) and not isinstance(wall, bool) and wall >= 0 else 0
    cumulative = _finite_number(fields.get("cli_cumulative_s"))
    cumulative_text = f"{cumulative:.3f}" if cumulative is not None and cumulative >= 0.0 else "none"
    return f"turn_wall_ms={wall_ms} cli_cumulative_s={cumulative_text}"


def _remaining(deadline: float, clock: Callable[[], float]) -> float:
    return max(0.0, deadline - clock())


def ensure_drained_before_usage(
    run: object,
    out: MutableMapping[str, object],
    *,
    drain_max_s: float,
    enabled: bool = True,
    before_emit: Callable[[], None] | None = None,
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
    if isinstance(out, dict):
        turn_wall_ms, cli_cumulative_s = compute_turn_timing(run, out, clock=clock)
        out["turn_wall_ms"] = turn_wall_ms
        out["cli_cumulative_s"] = cli_cumulative_s
    if callable(before_emit):
        before_emit()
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


def _agy_emitter() -> BridgeTelemetryEmitter:
    global _emitter, _emitter_dir
    spool_dir = resolve_spool_config().spool_dir
    with _emitter_lock:
        if _emitter is None or _emitter_dir != spool_dir:
            _emitter, _emitter_dir = BridgeTelemetryEmitter("agy-bridge"), spool_dir
        return _emitter


def _int_or_zero(value: object) -> int:
    try:
        return int(value) if isinstance(value, (int, float, str)) and not isinstance(value, bool) else 0
    except (ValueError, OverflowError, TypeError):
        return 0


def _valid_http_status(value: object, fallback: int) -> int:
    return value if type(value) is int and 100 <= value <= 599 else fallback


def _first_text(values: tuple[object, ...]) -> str:
    return next((str(v) for v in values if v), "")


def _wire_to_agy_usage(wire: Mapping[str, object], *, present: bool) -> dict[str, object]:
    """Извлекает int-поля счётчиков из канонического wire-словаря."""
    prompt, comp = _int_or_zero(wire.get("prompt_tokens")), _int_or_zero(wire.get("completion_tokens"))
    cached = int(extract_cache_read_tokens(wire) or 0)
    total = _int_or_zero(wire.get("total_tokens")) or (prompt + comp)
    return {
        "prompt_tokens": prompt, "completion_tokens": comp,
        "cached_tokens": cached, "total_tokens": total, "usage_present": present,
    }


def _resolved_wire(out: Mapping[str, object]) -> Mapping[str, object] | None:
    """Возвращает канонический wire из usage_resolved, если его нужно эмитить."""
    res = out.get("usage_resolved")
    if not isinstance(res, Mapping):
        return None
    rmap = cast("Mapping[str, object]", res)
    wire = rmap.get("wire")
    if not isinstance(wire, Mapping):
        return None
    wmap = cast("Mapping[str, object]", wire)
    return wmap if (should_emit_wire_usage(rmap) or positive_wire_usage(wmap) is not None) else None


def _agy_usage(out: Mapping[str, object]) -> dict[str, object]:
    resolved_wire = _resolved_wire(out)
    if resolved_wire is not None:
        return _wire_to_agy_usage(resolved_wire, present=True)
    raw = out.get("usage")
    if not isinstance(raw, Mapping):
        return {"usage_present": False}
    raw_map = cast("Mapping[str, object]", raw)
    wire_map = cast(
        "tuple[Mapping[str, object], bool]",
        build_wire_usage_idempotent(raw_map, input_includes_cache=False),
    )[0]
    return _wire_to_agy_usage(wire_map, present=any(k in raw_map for k in _USAGE_KEYS))


def _agy_status_error(out: Mapping[str, object]) -> tuple[int, str | None]:
    state = str(out.get("state") or "")
    res = out.get("result")
    rmap: Mapping[str, object] = res if isinstance(res, Mapping) else {}
    if state == "done" and out.get("rc") in (None, 0) and not rmap.get("is_error"):
        return 200, None
    status = _valid_http_status(out.get("upstream_status_code"), _AGY_STATE_STATUS.get(state, 502))
    err = _first_text((out.get("err"), out.get("error"), rmap.get("result")))
    msg = ":".join(filter(None, (state, err))) or "agy_error"
    return status, msg[:120]


def _build_agy_event(
    run: object, out: Mapping[str, object], *, clock: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    res = out.get("result")
    model = getattr(run, "model", None) or (res.get("model") if isinstance(res, Mapping) else None) or out.get("model") or ""
    turn_wall_ms = out.get("turn_wall_ms")
    if not isinstance(turn_wall_ms, int) or isinstance(turn_wall_ms, bool) or turn_wall_ms < 0:
        turn_wall_ms, _ = compute_turn_timing(run, out, clock=clock)
    status, error_type = _agy_status_error(out)
    chunks = getattr(run, "stream_chunks", 0)
    return {
        "request_id": getattr(run, "req_id", None), "turn_id": getattr(run, "turn_id", None),
        "model": str(model), "backend_id": "agy", "route_mode": "cli", "bridge_source": "agy-bridge",
        "status_code": status, "error_type": error_type, "total_ms": float(turn_wall_ms),
        "stream_chunks": chunks if isinstance(chunks, int) else 0,
        "response_bytes": len(str(out.get("text") or "").encode("utf-8")), **_agy_usage(out),
    }


def emit_agy_turn_telemetry(run: object, out: Mapping[str, object]) -> bool:
    """Неблокирующе пишет итог хода agy-bridge в NDJSON-спул (gate BRIDGE_TELEMETRY_BRIDGES)."""
    try:
        if not bridge_telemetry_enabled():
            return False
        return bool(_agy_emitter().emit(_build_agy_event(run, out)))
    except Exception:  # noqa: BLE001 - телеметрия никогда не ломает финализацию хода
        return False
