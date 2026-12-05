"""Неблокирующая отправка NDJSON-телеметрии ходов claude-p-bridge в спул хаба (Wave 1)."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from core.telemetry_bridge_emit import BridgeTelemetryEmitter
from core.telemetry_spool import bridge_telemetry_enabled, resolve_spool_config
from core.telemetry_util import as_int

_STATUS = MappingProxyType(
    dict(timeout=504, bad_model=400, bad_image=400, queue_timeout=503, client_gone=499)
)
_UKEYS = ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens")
_lock, _emitter_dir = threading.Lock(), ""
_emitter: BridgeTelemetryEmitter | None = None


def _get_emitter() -> BridgeTelemetryEmitter:
    global _emitter, _emitter_dir
    sdir = resolve_spool_config().spool_dir
    with _lock:
        if _emitter is None or _emitter_dir != sdir:
            _emitter, _emitter_dir = BridgeTelemetryEmitter("claude-p-bridge"), sdir
        return _emitter


def _status_and_error(out: Mapping[str, Any]) -> tuple[int, str | None]:
    st = str(out.get("state") or "")
    res = out.get("result")
    rmap: Mapping[str, Any] = res if isinstance(res, Mapping) else {}
    if st == "done" and out.get("rc") == 0 and not rmap.get("is_error"):
        return 200, None
    err = str(out.get("err") or rmap.get("result") or "")
    msg = ":".join(filter(None, (st, err))) or "claude_error"
    return _STATUS.get(st, 502), msg[:120]


def _build_event(turn: Any, out: Mapping[str, Any], dt: float) -> dict[str, Any]:
    status, error_type = _status_and_error(out)
    u: Mapping[str, Any] = out["usage"] if isinstance(out.get("usage"), Mapping) else {}
    p = as_int(u.get("input_tokens") or u.get("prompt_tokens"), 0)
    c = as_int(u.get("output_tokens") or u.get("completion_tokens"), 0)
    rd = as_int(u.get("cache_read_input_tokens") or u.get("cached_tokens"), 0)
    cr = as_int(u.get("cache_creation_input_tokens"), 0)
    # Anthropic `input_tokens` — только uncached-хвост: приводим к OpenAI-семантике
    # (кэш входит в prompt_tokens). Уже нормализованный `prompt_tokens` не трогаем.
    if "input_tokens" in u:
        p = p + rd + cr
    dig = getattr(turn, "chat_digest", None)
    return {
        "model": str(getattr(turn, "model", "") or ""),
        "backend_id": "claude-p",
        "route_mode": "cli",
        "bridge_source": "claude-p-bridge",
        "status_code": status,
        "error_type": error_type,
        "total_ms": max(0.0, float(dt) * 1000.0),
        "response_bytes": len(str(out.get("text") or "").encode("utf-8")),
        "history_digest_prefix": str(dig)[:16] if dig else None,
        "prompt_tokens": p,
        "completion_tokens": c,
        "cached_tokens": rd,
        "cache_creation_tokens": cr,
        "total_tokens": as_int(u.get("total_tokens"), 0) or (p + c),
        "usage_present": any(k in u for k in _UKEYS),
    }


def emit_claude_p_turn(turn: Any, out: Mapping[str, Any], duration_s: float) -> bool:
    """Сбросить итог хода claude-p-bridge в NDJSON-спул (O(1) no-op при OFF)."""
    # Хаб-проксированный ход уже учтён на :9882 — дубль в спул не пишем.
    if getattr(turn, "hub_proxied", False) or getattr(turn, "skip_spool_emit", False):
        return False
    try:
        if not bridge_telemetry_enabled():
            return False
        return _get_emitter().emit(_build_event(turn, out, duration_s))
    except Exception:  # noqa: BLE001
        return False
