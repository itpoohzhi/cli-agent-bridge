"""Request-owned delivery latches and bounded terminal facts, without reasoning text."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from typing import cast, final

from core.content_delivery_tracker import ContentDeliveryTracker
from core.passthrough_sliding_window import SlidingDeadline
from core.runtime_env import flag_enabled
from core.turn_session_manager import MAX_TURN_TEXT_BYTES
from core.turn_terminal_facts import TurnTerminalFacts, classify_turn_terminal_outcome
from core.v2_attempt import BridgeResult, classify_turn_terminal_result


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


def _map(value: object) -> Mapping[str, object] | None:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else None


def _semantic_choice(choice: object) -> bool:
    choice = _map(choice)
    if choice is None:
        return True
    if set(choice) - {"index", "delta", "message", "finish_reason", "logprobs"}:
        return True
    delta = _map(choice.get("delta", choice.get("message", {})))
    if delta is None or delta.get("role") not in (None, "assistant"):
        return True
    keys = "content reasoning_content reasoning tool_calls function_call refusal"
    if set(delta) - {"role", *keys.split()} or any(delta.get(k) for k in keys.split()):
        return True
    reasons = (None, "stop", "length", "tool_calls", "function_call", "content_filter")
    return bool(choice.get("logprobs")) or choice.get("finish_reason") not in reasons


def _semantic_payload(payload: object) -> bool:
    payload = _map(payload)
    if payload is None:
        return True
    allowed = "id object created model choices usage system_fingerprint service_tier"
    if set(payload) - set(allowed.split()) or not isinstance(
        payload.get("choices"), list
    ):
        return True
    return any(
        _semantic_choice(choice) for choice in cast(list[object], payload["choices"])
    )


def semantic_frame(data: bytes) -> bool:
    """Keep the conservative legacy probe; observations use parsed terminal facts."""
    for frame in data.replace(b"\r\n", b"\n").split(b"\n\n"):
        if not frame or frame.strip() in (b": keepalive", b": ping", b"data: [DONE]"):
            continue
        if not frame.startswith(b"data: "):
            return True
        try:
            if _semantic_payload(cast(object, json.loads(frame[6:]))):
                return True
        except (ValueError, UnicodeError):
            return True
    return False


def _token(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


@final
class RequestRetryScope:
    """Headers, exposure, replay safety and terminal classification are independent."""

    def __init__(
        self, flags: RequestRetryFlags, endpoint: str, model: str, effort: str
    ) -> None:
        self.flags, self.endpoint = flags, endpoint.split("?", 1)[0]
        self.model, self.effort = model, effort
        self.headers_committed = self.content_committed = False
        self.useful_output_seen = self.possible_effect_reached = False
        self.replay_safe = True
        self.execution_mode = "unknown"
        self.tracker = ContentDeliveryTracker()
        self.activity_window: SlidingDeadline | None = None
        self.last_upstream_progress: float | None = None
        self.begin_attempt()

    def begin_attempt(self) -> None:
        """Reset only attempt-local facts; downstream delivery latches never reset."""
        self.finish_reason: str | None = None
        self.reasoning_tokens: int | None = None
        self.completion_tokens: int | None = None
        self.reasoning_seen = self.tool_fragment_open = self._tools_invalid = False
        self._text_seen = False
        self._tools: dict[int, dict[str, list[str]]] = {}
        self._tool_bytes = 0

    def retry_deadline(self, budget_deadline: float) -> float:
        if self.activity_window is None:
            return budget_deadline
        return min(budget_deadline, self.activity_window.deadline_s)

    def observe(self, data: bytes, *, delivered: bool = True) -> None:
        """Observe complete SSE frames; callers own incremental transport framing."""
        for frame in data.replace(b"\r\n", b"\n").split(b"\n\n"):
            if not frame:
                continue
            if frame.strip() in (b": keepalive", b": ping"):
                self.tracker.mark_keepalive()
                continue
            raw = b"\n".join(
                line[5:].lstrip(b" ")
                for line in frame.splitlines()
                if line.startswith(b"data:")
            )
            if raw == b"[DONE]":
                continue
            try:
                payload = cast(object, json.loads(raw))
            except (ValueError, UnicodeError):
                self.commit()
                continue
            self._observe_payload(payload, delivered)

    def _observe_payload(self, payload: object, delivered: bool) -> None:
        payload = _map(payload)
        if payload is None or not ({"choices", "usage"} & payload.keys()):
            self.commit()
            return
        self.last_upstream_progress = time.monotonic()
        self._usage(payload.get("usage"))
        choices = payload.get("choices", [])
        if not isinstance(choices, list):
            self.commit()
            return
        for raw in cast(list[object], choices):
            choice = _map(raw)
            if choice is None:
                self.commit()
                continue
            self._choice(choice, delivered)

    def _usage(self, usage: object) -> None:
        usage = _map(usage)
        if usage is None:
            return
        if "completion_tokens" in usage:
            self.completion_tokens = _token(usage["completion_tokens"])
        details = _map(usage.get("completion_tokens_details"))
        if details is not None and "reasoning_tokens" in details:
            self.reasoning_tokens = _token(details["reasoning_tokens"])
        elif "reasoning_tokens" in usage:
            self.reasoning_tokens = _token(usage["reasoning_tokens"])

    def _choice(self, choice: Mapping[str, object], delivered: bool) -> None:
        control = {k: v for k, v in choice.items() if k not in ("delta", "message")}
        if _semantic_choice(control):
            self.commit()
        reason = choice.get("finish_reason")
        if isinstance(reason, str):
            self.finish_reason = reason
        delta = _map(choice.get("delta", choice.get("message", {})))
        if delta is None:
            self.commit()
            return
        if delta.get("content") or delta.get("refusal"):
            self._text_seen = self.useful_output_seen = True
            self.commit()
        self._reasoning(delta, delivered)
        calls = delta.get("tool_calls")
        if calls not in (None, []):
            self._observe_tools(calls)
        if delta.get("function_call"):
            self._observe_tools([dict(function=delta["function_call"])])
        self._choice_control(delta)

    def _choice_control(self, delta: Mapping[str, object]) -> None:
        if self.finish_reason in ("content_filter", "response_filter"):
            self.commit()
        known = (
            "role content refusal reasoning_content reasoning tool_calls function_call"
        )
        if set(delta) - set(known.split()) or delta.get("role") not in (
            None,
            "assistant",
        ):
            self.commit()

    def _reasoning(self, delta: Mapping[str, object], delivered: bool) -> None:
        if delta.get("reasoning_content") or delta.get("reasoning"):
            self.reasoning_seen = True
            self.commit()
            if delivered:
                self.tracker.mark_reasoning("observed")

    def _observe_tools(self, calls: object) -> None:
        self.commit()
        if not isinstance(calls, list):
            self._tools_invalid = True
        else:
            for call in cast(list[object], calls):
                self._tools_invalid |= not self._merge_tool(call)
        self.tool_fragment_open = True

    def _merge_tool(self, call: object) -> bool:
        call = _map(call)
        if call is None:
            return False
        idx, fn = call.get("index", 0), _map(call.get("function"))
        if type(idx) is not int or fn is None:
            return False
        extra = {k: v for k, v in fn.items() if k in ("name", "arguments") and v is not None}
        if any(not isinstance(v, str) for v in extra.values()):
            return False
        self._tool_bytes += len(json.dumps(extra).encode())
        if self._tool_bytes > MAX_TURN_TEXT_BYTES:
            return False
        prev = self._tools.setdefault(idx, {"name": [], "arguments": []})
        for key, value in cast(dict[str, str], extra).items():
            prev[key].append(value)
        return True

    def _valid_tools(self) -> bool:
        return bool(self._tools) and not self._tools_invalid and (
            self.terminal_facts().outcome == "success_tool_only"
        )

    def terminal_facts(self) -> TurnTerminalFacts:
        """Classify a constant-size reasoning marker and bounded tool-call state."""
        delta: Mapping[str, object] = {
            "content": "seen" if self._text_seen else "",
            "reasoning_content": "seen" if self.reasoning_seen else "",
            "tool_calls": [
                dict(index=i, function={k: "".join(v) for k, v in fn.items()})
                for i, fn in self._tools.items()
            ] + ([dict(index=max(self._tools, default=-1) + 1, function={})] if self._tools_invalid else []),
        }
        chunk = {
            "choices": [{"delta": delta, "finish_reason": self.finish_reason}],
            "usage": {
                "completion_tokens": self.completion_tokens,
                "completion_tokens_details": {
                    "reasoning_tokens": self.reasoning_tokens
                },
            },
        }
        facts = classify_turn_terminal_outcome([chunk])
        self.tool_fragment_open = self._tools_invalid or (
            bool(self._tools) and facts.outcome != "success_tool_only"
        )
        self.useful_output_seen |= facts.useful_output_seen
        return replace(facts, replay_safe=facts.replay_safe and self.replay_safe)

    def commit(self) -> None:
        """Latch before downstream exposure, including opaque/partial tool frames."""
        self.content_committed, self.replay_safe = True, False
        self.last_upstream_progress = time.monotonic()
        self.tracker.mark_content("semantic")

    def result(self) -> BridgeResult:
        return classify_turn_terminal_result(self.terminal_facts())

    def tools_safe(self, request: Mapping[str, object]) -> bool:
        mode = request.get("execution_mode", "client")
        plan = request.get("exec_plan")
        if plan is not None:
            mode = getattr(plan, "execution_mode", "unknown")
        self.execution_mode = str(mode)
        self.possible_effect_reached |= bool(request.get("possible_effect_reached"))
        return (
            mode in ("client", "none", "disabled") and not self.possible_effect_reached
        )


_CURRENT: ContextVar[RequestRetryScope | None] = ContextVar(
    "request_retry_scope", default=None
)


def current_scope() -> RequestRetryScope | None:
    return _CURRENT.get()
