"""Request-owned semantic latch, shared by HTTP and resident transports."""
from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import dataclass, fields
from collections.abc import Mapping
from core.passthrough_sliding_window import SlidingDeadline

from core.content_delivery_tracker import ContentDeliveryTracker
from core.runtime_env import flag_enabled
from core.v2_attempt import BridgeResult, classify_turn_result


@dataclass(frozen=True)
class RequestRetryFlags:
    request_retry_orchestrator_enabled: bool = False
    request_retry_same_route_enabled: bool = False
    request_retry_failover_enabled: bool = False
    retry_after_keepalive_headers_enabled: bool = False
    retry_replay_gate_fix_enabled: bool = False
    retry_bucket_cold_start_fix_enabled: bool = False
    empty_result_detection_enabled: bool = False
    maybe_sent_retry_enabled: bool = False

    @classmethod
    def read(cls) -> RequestRetryFlags:
        return cls(**{f.name: flag_enabled(f.name) for f in fields(cls)})


def _semantic_payload(payload: object) -> bool:
    if not isinstance(payload, dict) or set(payload) - {"id", "object", "created", "model", "choices", "usage", "system_fingerprint", "service_tier"}:
        return True
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return True
    for choice in choices:
        if not isinstance(choice, dict) or set(choice) - {"index", "delta", "message", "finish_reason", "logprobs"}:
            return True
        if choice.get("logprobs") or choice.get("finish_reason") not in (None, "stop", "length", "tool_calls", "function_call", "content_filter"):
            return True
        delta = choice.get("delta", choice.get("message", {}))
        if not isinstance(delta, dict) or set(delta) - {"role", "content", "reasoning_content", "reasoning", "tool_calls", "function_call", "refusal"}:
            return True
        if delta.get("role") not in (None, "assistant"):
            return True
        if any(delta.get(key) for key in ("content", "reasoning_content", "reasoning", "tool_calls", "function_call", "refusal")):
            return True
    return False


def semantic_frame(data: bytes) -> bool:
    """Only explicit OpenAI controls and keepalive comments are replay safe.

    Incomplete or unknown frames commit conservatively; no unbounded parser buffer.
    """
    if not data:
        return False
    for frame in data.replace(b"\r\n", b"\n").split(b"\n\n"):
        if not frame:
            continue
        if frame.strip() in (b": keepalive", b": ping", b"data: [DONE]"):
            continue
        if not frame.startswith(b"data: "):
            return True
        try:
            if _semantic_payload(json.loads(frame[6:])):
                return True
        except (ValueError, UnicodeError):
            return True
    return False


class RequestRetryScope:
    """One irreversible semantic latch per original request, set before writing."""

    def __init__(self, flags: RequestRetryFlags, endpoint: str, model: str, effort: str) -> None:
        self.flags, self.endpoint, self.model, self.effort = flags, endpoint.split("?", 1)[0], model, effort
        self.headers_committed = self.content_committed = False
        self.possible_effect_reached = False
        self.execution_mode = "unknown"
        self.tracker = ContentDeliveryTracker()
        self.activity_window: SlidingDeadline | None = None

    def retry_deadline(self, budget_deadline: float) -> float:
        return min(budget_deadline, self.activity_window.deadline_s) if self.activity_window is not None else budget_deadline

    def observe(self, data: bytes) -> None:
        if semantic_frame(data):
            self.commit()
        else:
            self.tracker.mark_keepalive()

    def commit(self) -> None:
        self.content_committed = True
        self.tracker.mark_content("semantic")

    def result(self) -> BridgeResult:
        facts = self.tracker.snapshot()
        return classify_turn_result(has_text=bool(facts.content_bytes), has_reasoning=bool(facts.reasoning_bytes), has_tool_calls=bool(facts.tool_calls), has_error=False)

    def tools_safe(self, request: Mapping[str, object]) -> bool:
        """Missing execution facts never authorize an ambiguous POST replay."""
        mode = request.get("execution_mode", "client")
        plan = request.get("exec_plan")
        if plan is not None:
            mode = getattr(plan, "execution_mode", "unknown")
        self.execution_mode = str(mode)
        self.possible_effect_reached |= bool(request.get("possible_effect_reached"))
        return mode in ("client", "none", "disabled") and not self.possible_effect_reached


_CURRENT: ContextVar[RequestRetryScope | None] = ContextVar("request_retry_scope", default=None)


def current_scope() -> RequestRetryScope | None:
    return _CURRENT.get()
