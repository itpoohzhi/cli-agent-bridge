from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from core.backend_adapter import ToolCall, ToolFunction, TurnResult, Usage
from core.telemetry_bridge_emit import BridgeTelemetryEmitter, bridge_telemetry_enabled
from core.telemetry_spool import resolve_spool_config
from core.telemetry_util import as_int


class _BridgeEmitterCache:
    """Thread-safe cache of bridge telemetry emitters keyed by bridge source."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[str, BridgeTelemetryEmitter]] = {}

    def get(self, bridge_source: str) -> BridgeTelemetryEmitter:
        cfg = resolve_spool_config()
        spool_key = str(cfg.spool_dir)
        with self._lock:
            cached = self._cache.get(bridge_source)
            if cached is not None and cached[0] == spool_key:
                return cached[1]
            emitter = BridgeTelemetryEmitter(bridge_source, spool_config=cfg)
            self._cache[bridge_source] = (spool_key, emitter)
            return emitter


_EMITTERS = _BridgeEmitterCache()


def _safe_int(val: Any) -> int | None:
    return None if val is None else as_int(val)


def _emit_event(bridge_source: str, event: dict[str, Any]) -> bool:
    res = _EMITTERS.get(bridge_source).emit(event)
    return True if res is None else bool(res)


def _build_turn_result(out: Mapping[str, Any], meta: Mapping[str, Any]) -> TurnResult:
    p_tok = as_int(meta.get("p_tok")) or 0
    c_tok = as_int(meta.get("c_tok")) or 0
    raw_calls = meta.get("tool_calls") or ()
    is_ok = out.get("state") == "ok" and out.get("rc") == 0
    return TurnResult(
        state="done" if is_ok else str(out.get("state") or "backend_error"),
        rc=as_int(out.get("rc")) or 0,
        text=str(meta.get("text") or ""),
        err=str(out.get("err") or ""),
        usage=Usage(input_tokens=p_tok, output_tokens=c_tok),
        tool_calls=tuple(
            ToolCall(
                index=as_int(tc.get("index") if tc.get("index") is not None else idx) or 0,
                id=str(tc.get("id", f"call_{idx}")),
                type="function",
                function=ToolFunction(**tc["function"]),
            )
            for idx, tc in enumerate(raw_calls)
        ),
    )


def _resolve_duration_ms(out: Mapping[str, Any], meta: Mapping[str, Any]) -> int | None:
    dur_s = meta.get("duration_s") if meta.get("duration_s") is not None else out.get("duration_s")
    if dur_s is not None:
        try:
            return as_int(round(max(0.0, float(dur_s)) * 1000))
        except (TypeError, ValueError):
            return None
    raw_ms = meta.get("total_ms") if meta.get("total_ms") is not None else out.get("total_ms")
    return _safe_int(raw_ms)


def _build_muse_event(
    managed_turn: Any, out: Mapping[str, Any], meta: Mapping[str, Any]
) -> dict[str, Any]:
    is_ok = out.get("state") == "ok" and out.get("rc") == 0
    p_tok = as_int(meta.get("p_tok")) or 0
    c_tok = as_int(meta.get("c_tok")) or 0
    text = str(meta.get("text") or "")
    digest = meta.get("chat_digest") or getattr(managed_turn, "chat_key", None)
    raw_bytes = meta.get("response_bytes")
    resp_bytes = _safe_int(raw_bytes) if raw_bytes is not None else len(text.encode("utf-8"))
    model = meta.get("model") or out.get("model") or getattr(managed_turn, "model", None) or "muse"
    return {
        "bridge_source": "muse-bridge",
        "backend_id": "muse",
        "route_mode": "cli",
        "model": str(model),
        "status_code": 200 if is_ok else 502,
        "error_type": None if is_ok else str(out.get("state") or "backend_error"),
        "total_ms": _resolve_duration_ms(out, meta),
        "response_bytes": resp_bytes,
        "prompt_tokens": p_tok,
        "completion_tokens": c_tok,
        "total_tokens": p_tok + c_tok,
        "usage_present": bool(meta["usage_present"]) if "usage_present" in meta else (p_tok > 0 or c_tok > 0),
        "turn_id": meta.get("turn_id") or getattr(managed_turn, "turn_id", None),
        "history_digest_prefix": str(digest)[:16] if digest else None,
    }


def finalize_muse_turn(
    turn_manager: Any,
    managed_turn: Any,
    out: Mapping[str, Any],
    meta: Mapping[str, Any],
) -> bool:
    """Finalize managed muse turn and emit bridge telemetry when enabled."""
    meta_map = meta or {}
    if managed_turn is not None and turn_manager is not None:
        t_res = _build_turn_result(out, meta_map)
        turn_manager.complete_turn_from_result(managed_turn, t_res, backend_kind="muse")
    try:
        if not bridge_telemetry_enabled():
            return False
        return _emit_event("muse-bridge", _build_muse_event(managed_turn, out, meta_map))
    except Exception:
        return False


def _resolve_attempts(xs: Mapping[str, Any], attempts_cls: type[Any] | None) -> Any:
    attempts_obj = xs.get("attempts")
    if attempts_cls is not None:
        return attempts_obj if isinstance(attempts_obj, attempts_cls) else None
    return attempts_obj if hasattr(attempts_obj, "total_spawns") else None


def _format_zen_exit_line(
    xs: Mapping[str, Any], attempts_t: Any, elapsed_s: float
) -> tuple[str, int, str]:
    status_obj = xs.get("status")
    status = status_obj if isinstance(status_obj, int) else 0
    reason_obj = xs.get("exit_reason")
    reason = (reason_obj if isinstance(reason_obj, str) and reason_obj else "") or (
        "ok" if status == 200 else (f"http_{status}" if status else "client_gone")
    )
    spawn_reasons = json.dumps(attempts_t.spawn_reasons if attempts_t else [], separators=(",", ":"))
    line = (
        f"O-EXIT/v1 mode={xs.get('mode') or '-'} model={xs.get('model') or '-'} status={status} "
        f"exit_reason={reason} rc={xs.get('rc')} total_spawns={attempts_t.total_spawns if attempts_t else 0} "
        f"retries={attempts_t.retries if attempts_t else 0} signal={attempts_t.signal if attempts_t else 0} "
        f"tools={xs.get('tools') or 0} out_chars={xs.get('out_chars') or 0} "
        f"tool_chars={xs.get('tool_chars') or 0} reason_chars={xs.get('reason_chars') or 0} "
        f"spawn_reasons={spawn_reasons} "
        f"transport={xs.get('transport') or 'none'} first_event_ms={xs.get('first_event_ms')} "
        f"ttft_ms={xs.get('ttft_ms')} transport_history={xs.get('transport_history') or []} "
        f"duration_s={elapsed_s:.2f}"
    )
    return line, status, reason


def emit_zen_exit_and_log(
    xs: Mapping[str, Any],
    log_fn: Callable[[str], None],
    attempts_cls: type[Any] | None = None,
) -> bool:
    """Log O-EXIT/v1 summary line and emit opencode-zen telemetry when enabled."""
    attempts_t = _resolve_attempts(xs, attempts_cls)
    t0_obj = xs.get("t0")
    t0 = t0_obj if isinstance(t0_obj, float) else time.monotonic()
    elapsed_s = time.monotonic() - t0
    line, status, reason = _format_zen_exit_line(xs, attempts_t, elapsed_s)
    log_fn(line)
    try:
        if not bridge_telemetry_enabled():
            return False
        model = str(xs.get("model") or "").strip()
        if not model:
            return False
        raw_bytes = xs.get("response_bytes") if xs.get("response_bytes") is not None else xs.get("out_chars")
        event = {
            "bridge_source": "opencode-zen-bridge",
            "backend_id": "opencode-zen",
            "route_mode": "cli",
            "model": model,
            "status_code": status,
            "error_type": None if status == 200 else reason,
            "total_ms": as_int(round(max(0.0, elapsed_s) * 1000)) if isinstance(t0_obj, float) else _safe_int(xs.get("total_ms")),
            "ttfb_ms": _safe_int(xs.get("ttft_ms")),
            "response_bytes": (_safe_int(raw_bytes) or 0) if raw_bytes is not None else 0,
            "retry_count": (as_int(attempts_t.retries) or 0) if attempts_t else 0,
        }
        return _emit_event("opencode-zen-bridge", event)
    except Exception:
        return False
