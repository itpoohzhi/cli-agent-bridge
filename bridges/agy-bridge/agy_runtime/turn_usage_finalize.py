"""Финализация usage и bounded terminal_drain до usage_snapshot в agy-bridge (D4, W3)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from types import MappingProxyType
from typing import cast

from core.telemetry_bridge_emit import BridgeTelemetryEmitter
from core.telemetry_spool import bridge_telemetry_enabled, resolve_spool_config
from core.turn_usage_fsm import StepUsageSnapshot, resolve_turn_usage, should_emit_wire_usage
from core.usage_wire import CACHE_READ_KEYS, build_wire_usage_idempotent, extract_cache_read_tokens, positive_wire_usage

from .auth_generation import note_turn_outcome
from .cap_usage_recovery import RecoveredUsageSnapshot, recover_step_usage_snapshot

_AGY_STATE_STATUS: Mapping[str, int] = MappingProxyType(
    {"timeout": 504, "idle_timeout": 504, "capacity_exhausted": 429, "client_gone": 499, "launcher_unavailable": 503}
)
_USAGE_KEYS: tuple[str, ...] = (
    "prompt_tokens", "input_tokens", "completion_tokens", "output_tokens", "total_tokens",
    "prompt_tokens_details", "input_tokens_details", *CACHE_READ_KEYS,
)
_emitter_lock, _emitter_dir = threading.Lock(), ""
_emitter: BridgeTelemetryEmitter | None = None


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
            drained = drain_fn(max(0.0, deadline - clock()))
            if isinstance(drained, (list, tuple)) and drained:
                existing = out.get("retained_events")
                buf = list(cast("list[object]", existing)) if isinstance(existing, list) else []
                buf.extend(cast("list[object] | tuple[object, ...]", drained))
                out["retained_events"] = buf
        tail = getattr(run, "_tail", None)
        if isinstance(tail, type(None)):
            tail = getattr(run, "tail", None)
        thread = getattr(tail, "thread", None)
        join_fn = getattr(thread, "join", None)
        rem_join = max(0.0, deadline - clock())
        not_unstarted = not (isinstance(thread, threading.Thread) and thread.ident is None)
        if callable(join_fn) and rem_join > 0.0 and thread is not threading.current_thread() and not_unstarted:
            _ = join_fn(timeout=rem_join)
        did_drain = True
    _ = note_turn_outcome(out, home=str(getattr(run, "clean_home", "") or ""))
    _ = emit_agy_turn_telemetry(run, out)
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
    wire_map = cast("tuple[Mapping[str, object], bool]", build_wire_usage_idempotent(raw_map, input_includes_cache=False))[0]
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
        "subagent_id": getattr(run, "subagent_id", None) or None,
        "subagent_role": getattr(run, "subagent_role", None) or None,
        "user_agent": getattr(run, "user_agent", None) or None,
        "client_ip": getattr(run, "client_ip", None) or None,
        "status_code": status, "error_type": error_type, "total_ms": total_ms,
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


_Step = tuple[int, int, int | None, int]
_pos = cast("Callable[[object], dict[str, object] | None]", positive_wire_usage)


def _snap_wires(snap: object, min_idx: int) -> list[Mapping[str, object]]:
    """Wire шагов снимка (steps + last_step_usage) с step_index >= min_idx, новейший первым."""
    extra = getattr(snap, "steps", None)
    items = [*(cast("Sequence[object]", extra) if isinstance(extra, (list, tuple)) else ()), getattr(snap, "last_step_usage", None)]
    steps = (cast("_Step", s) for s in items if isinstance(s, tuple) and len(cast("tuple[object, ...]", s)) == 4)
    raws = ({"input_tokens": s[1], "output_tokens": s[3], "cache_read_input_tokens": s[2]} for s in sorted((t for t in steps if type(t[0]) is int and t[0] >= min_idx), key=lambda t: t[0], reverse=True))
    return [cast("Mapping[str, object]", build_wire_usage_idempotent(r, input_includes_cache=False)[0]) for r in raws]


def _snapshot_wire(snap: object, base_idx: int) -> dict[str, object] | None:
    return next(filter(None, map(_pos, _snap_wires(snap, base_idx))), None)


def _wire_resolved_usage(handler: object, out_map: Mapping[str, object]) -> dict[str, object] | None:
    wire, pay_fn = _pos(_resolved_wire(out_map)), getattr(handler, "_usage_payload", None)
    if wire is not None or not callable(pay_fn):
        return wire
    return _pos(pay_fn(out_map.get("usage") or {}, out_map.get("usage_resolved")))


def _transcript_wire(tail: object, snap: object, cid: str, base_idx: int) -> dict[str, object] | None:
    tx_file = getattr(tail, "_transcript_file", None)
    if not cid or not callable(tx_file):
        return None
    rec = recover_step_usage_snapshot(cid, cast("RecoveredUsageSnapshot", snap), select_transcript_fn=lambda _c: tx_file(), min_step_index=base_idx)
    return _snapshot_wire(rec, base_idx)


def _carry_forward(snap: object, out_map: Mapping[str, object]) -> dict[str, object] | None:
    """Нижняя оценка: последний положительный prompt (шаг снимка без base_idx либо out.usage)."""
    usage, wires = out_map.get("usage"), _snap_wires(snap, 0)
    wires += [cast("Mapping[str, object]", build_wire_usage_idempotent(cast("Mapping[str, object]", usage), input_includes_cache=False)[0])] if isinstance(usage, Mapping) else []
    prompt = next((int(p) for w in wires if isinstance(p := w.get("prompt_tokens"), int) and not isinstance(p, bool) and p > 0), 0)
    return {"prompt_tokens": prompt, "completion_tokens": 0, "total_tokens": prompt} if prompt else None


def _safe_tier[T](fn: Callable[[], T]) -> T | None:
    try:
        return fn()
    except Exception:  # noqa: BLE001 - необязательное восстановление usage не должно срывать graceful-финализацию SSE
        return None


def _fallback_usage(run: object, out_map: Mapping[str, object], cid: str) -> tuple[dict[str, object] | None, str]:
    getter, tail = getattr(run, "usage_snapshot", None), getattr(run, "_tail", None)
    snap = _safe_tier(getter) if callable(getter) else None
    snap = snap if hasattr(snap, "last_step_usage") else RecoveredUsageSnapshot()
    base = getattr(tail, "base_idx", 0) if type(getattr(tail, "base_idx", 0)) is int else 0
    tiers = (("snapshot", lambda: _snapshot_wire(snap, base)), ("transcript", lambda: _transcript_wire(tail, snap, cid, base)), ("carry_forward", lambda: _carry_forward(snap, out_map)))
    return next(((u, n) for n, pick in tiers if (u := _safe_tier(pick)) is not None), (None, "omitted"))


def _select_terminal_usage(handler: object, out_map: Mapping[str, object], run: object, cid: str) -> tuple[dict[str, object] | None, str]:
    """Тиры wire_resolved -> snapshot -> transcript -> carry_forward -> omitted; любой сбой доступа к run -> omitted."""
    if (wire := _safe_tier(lambda: _wire_resolved_usage(handler, out_map))) is not None:
        return wire, "wire_resolved"
    return _safe_tier(lambda: _fallback_usage(run or getattr(handler, "_metric_run", None), out_map, cid)) or (None, "omitted")


def emit_terminal_chunk(stream: object, finish_reason: str, cid: str, out: Mapping[str, object] | None = None, run: object = None) -> bool:
    """Финальный finish-чанк graceful-закрытия с tiered-восстановлением положительного usage (F-020)."""
    handler, hooks = getattr(stream, "handler", None), cast("Sequence[object]", getattr(stream, "hooks", None) or ())
    out_map: Mapping[str, object] = out if out is not None else (getattr(stream, "ctx", None) or {})
    usage, tier = _select_terminal_usage(handler, out_map, run, cid)
    log_fn = hooks[1] if len(hooks) > 1 else None
    _ = _safe_tier(lambda: (log_fn if callable(log_fn) else logging.getLogger(__name__).info)(f"terminal_usage_source={tier}"))
    chunk, emit, flush = (cast("Callable[..., object]", getattr(stream, n)) for n in ("chunk", "emit", "flush_compaction_guard"))
    extras = {**({"conversation_id": cid} if cid else {}), **({"usage": usage} if usage is not None else {})}
    return bool(flush() and emit(chunk({}, finish_reason, **extras)))
