"""Ring eviction, subscriber cap, and OpenAI-parity replay SSE (B-04/B-05/B-06)."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from core.backend_adapter import Usage
from core.runtime_env import positive_int
from core.stream_framing import build_stream_error_chunk
from core.usage_wire import extract_cache_read_tokens, normalize_prompt_cache_details

SUBSCRIBER_QUEUE_MAX_ENV = "BRIDGE_TURN_SUBSCRIBER_QUEUE_MAX"
DEFAULT_SUBSCRIBER_QUEUE_MAX = 4096
_DEFAULT_CID = "chatcmpl-turn-replay"
_GAP_FIELDS = ("last_delivered_seq", "dropped_seq", "queue_maxsize")


def subscriber_queue_max(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    return positive_int(env, SUBSCRIBER_QUEUE_MAX_ENV, DEFAULT_SUBSCRIBER_QUEUE_MAX)


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def normalize_replay_usage(usage: Usage | Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize usage into OpenAI wire shape (no top-level cache_read_tokens)."""
    if isinstance(usage, Usage):
        in_tok = _opt_int(usage.input_tokens) or 0
        out_tok = _opt_int(usage.output_tokens) or 0
        cache_tok, reason_tok = _opt_int(usage.cache_read_tokens), None
    elif isinstance(usage, Mapping):
        in_tok = _opt_int(usage.get("prompt_tokens", usage.get("input_tokens"))) or 0
        out_tok = (
            _opt_int(usage.get("completion_tokens", usage.get("output_tokens"))) or 0
        )
        cache_tok = extract_cache_read_tokens(usage)
        nested = usage.get("completion_tokens_details")
        r_src = nested if isinstance(nested, Mapping) else usage
        reason_tok = _opt_int(r_src.get("reasoning_tokens"))
    else:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    wire: dict[str, Any] = {
        "prompt_tokens": in_tok,
        "completion_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
    }
    details, _ = normalize_prompt_cache_details(in_tok, cache_tok)
    if details is not None:
        wire["prompt_tokens_details"] = details
    if reason_tok is not None:
        wire["completion_tokens_details"] = {"reasoning_tokens": reason_tok}
    return wire


def _normalize_fn(raw_fn: Any) -> dict[str, Any]:
    if not isinstance(raw_fn, Mapping):
        return {"name": "unknown", "arguments": str(raw_fn or "")}
    out: dict[str, Any] = {}
    if raw_fn.get("name") is not None:
        out["name"] = str(raw_fn["name"])
    args = raw_fn.get("arguments", "")
    out["arguments"] = (
        args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    )
    return out


def normalize_replay_tool_call(
    payload: Any, *, fallback_seq: int = 0
) -> dict[str, Any]:
    """Ensure replay tool_call matches OpenAI delta.tool_calls contract."""
    if isinstance(payload, Mapping):
        raw = dict(payload)
    elif hasattr(payload, "__dataclass_fields__"):
        raw = asdict(payload)
    else:
        raw = {"function": {"name": "unknown", "arguments": str(payload)}}
    rid, rtype = raw.get("id"), raw.get("type")
    return {
        "index": _opt_int(raw.get("index")) or 0,
        "id": rid if isinstance(rid, str) and rid else f"call_turn_{fallback_seq}",
        "type": rtype if isinstance(rtype, str) and rtype else "function",
        "function": _normalize_fn(raw.get("function")),
    }


def _chunk_obj(
    cid: str, ts: int, model: str, delta: dict[str, Any], finish: str | None = None
) -> dict[str, Any]:
    choice = {"index": 0, "delta": delta, "finish_reason": finish}
    return {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": ts,
        "model": model,
        "choices": [choice],
    }


def _error_sse(ev: BufferedTurnEvent, cid: str, ts: int, model: str) -> str:
    p = ev.payload
    err = p if isinstance(p, Mapping) else {"message": str(p), "type": "stream_error"}
    code_raw = err.get("code")
    err_code = str(code_raw) if code_raw is not None else "stream_error"
    err_type = str(err.get("type") or "stream_error")
    chunk = build_stream_error_chunk(
        message=str(err.get("message") or p),
        model=model,
        code=err_code,
        error_type=err_type,
        completion_id=cid,
        created=ts,
    )
    for key in _GAP_FIELDS:
        if key in err:
            chunk["error"][key] = err[key]
    frame = f"id: {ev.seq}\ndata: {json.dumps(chunk, ensure_ascii=False)}\n\n"
    if "stream_gap_error" in (err_type, err_code):
        return frame
    return f"{frame}data: [DONE]\n\n"


def _done_sse(ev: BufferedTurnEvent, cid: str, ts: int, model: str) -> str:
    p = ev.payload if isinstance(ev.payload, Mapping) else {}
    chunk = _chunk_obj(cid, ts, model, {}, str(p.get("finish_reason") or "stop"))
    usage_raw = p.get("usage")
    if isinstance(usage_raw, (Mapping, Usage)):
        chunk["usage"] = normalize_replay_usage(usage_raw)
    body = json.dumps(chunk, ensure_ascii=False)
    return f"id: {ev.seq}\ndata: {body}\n\ndata: [DONE]\n\n"


def _other_sse(ev: BufferedTurnEvent) -> str:
    val = ev.payload
    ok = isinstance(val, (dict, list, str, int, float, bool)) or val is None
    raw = json.dumps(val if ok else str(val), ensure_ascii=False)
    return f"event: {ev.kind}\nid: {ev.seq}\ndata: {raw}\n\n"


def format_replay_sse_frame(
    ev: BufferedTurnEvent, *, completion_id: str = "", created: int = 0, model: str = ""
) -> str:
    """Format buffered event into OpenAI SSE frame (terminal error emits [DONE]; gap error omits [DONE])."""
    cid, ts, p = completion_id or _DEFAULT_CID, created or int(ev.ts), ev.payload
    if ev.kind in ("content", "reasoning"):
        key = "content" if ev.kind == "content" else "reasoning_content"
        txt = p if isinstance(p, str) else str(p or "")
        obj = _chunk_obj(cid, ts, model, {key: txt})
        return f"id: {ev.seq}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n"
    if ev.kind == "tool_call":
        tc = normalize_replay_tool_call(p, fallback_seq=ev.seq)
        obj = _chunk_obj(cid, ts, model, {"tool_calls": [tc]})
        return f"id: {ev.seq}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n"
    if ev.kind == "error":
        return _error_sse(ev, cid, ts, model)
    if ev.kind == "done":
        return _done_sse(ev, cid, ts, model)
    return _other_sse(ev)


@dataclass(frozen=True)
class BufferedTurnEvent:
    """Event stored in TurnBuffer ring with monotonic sequence number."""

    seq: int
    ts: float
    kind: str
    payload: Any
    byte_len: int

    def to_sse_frame(
        self, *, completion_id: str = "", created: int = 0, model: str = ""
    ) -> str:
        return format_replay_sse_frame(
            self, completion_id=completion_id, created=created, model=model
        )


def build_subscriber_gap_event(
    last_seq: int, dropped_seq: int, maxsize: int
) -> BufferedTurnEvent:
    msg = f"Subscriber queue overflowed (maxsize={maxsize})"
    payload = {
        "message": msg,
        "type": "stream_gap_error",
        "code": "stream_gap_error",
        "last_delivered_seq": last_seq,
        "dropped_seq": dropped_seq,
        "queue_maxsize": maxsize,
    }
    raw_len = max(1, len(json.dumps(payload, ensure_ascii=False).encode("utf-8")))
    return BufferedTurnEvent(dropped_seq, time.time(), "error", payload, raw_len)


class StreamSubscriber:
    """Non-blocking SSE subscriber with env cap and explicit overflow gap event."""

    def __init__(
        self, subscriber_id: str | None = None, maxsize: int | None = None
    ) -> None:
        self.subscriber_id = subscriber_id or uuid.uuid4().hex[:12]
        self.maxsize = (
            subscriber_queue_max() if maxsize is None else max(1, int(maxsize))
        )
        self.queue: queue.Queue[BufferedTurnEvent | None] = queue.Queue(
            maxsize=self.maxsize
        )
        self.closed = self.overflowed = False
        self.dropped_count = self.last_enqueued_seq = 0
        self._gap_event: BufferedTurnEvent | None = None
        self._lock = threading.Lock()

    def publish(self, event: BufferedTurnEvent | None) -> bool:
        with self._lock:
            if self.overflowed or self.closed:
                self.dropped_count += int(self.overflowed and event is not None)
                return False
            try:
                self.queue.put_nowait(event)
                if event is not None:
                    self.last_enqueued_seq = event.seq
                return True
            except queue.Full:
                self.overflowed = self.closed = True
                self.dropped_count += 1
                dropped = event.seq if event is not None else self.last_enqueued_seq + 1
                self._gap_event = build_subscriber_gap_event(
                    self.last_enqueued_seq, dropped, self.maxsize
                )
                return False

    def _pop_terminal_locked(self) -> tuple[bool, BufferedTurnEvent | None]:
        if self._gap_event is not None:
            gap, self._gap_event = self._gap_event, None
            return True, gap
        return (True, None) if self.closed else (False, None)

    def next_event(self, timeout_s: float) -> tuple[bool, BufferedTurnEvent | None]:
        try:
            return True, self.queue.get_nowait()
        except queue.Empty:
            pass
        with self._lock:
            ready, item = self._pop_terminal_locked()
            if ready:
                return True, item
        try:
            return True, self.queue.get(timeout=max(0.05, float(timeout_s)))
        except queue.Empty:
            with self._lock:
                return self._pop_terminal_locked()

    def close(self) -> None:
        with self._lock:
            self.closed = True
            if self.overflowed:
                return
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass


def evict_ring_events(
    events: deque[BufferedTurnEvent], total: int, max_bytes: int, last_seq: int
) -> tuple[int, int, int, int]:
    ev_bytes = ev_cnt = 0
    while total > max_bytes and events:
        ev = events.popleft()
        total = max(0, total - ev.byte_len)
        ev_bytes, ev_cnt = ev_bytes + ev.byte_len, ev_cnt + 1
    return total, ev_bytes, ev_cnt, events[0].seq if events else last_seq + 1


def clear_ring_events(
    events: deque[BufferedTurnEvent], total: int, last_seq: int
) -> tuple[int, int, int]:
    cnt = len(events)
    events.clear()
    return total, cnt, last_seq + 1
