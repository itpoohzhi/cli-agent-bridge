"""Контракт nullable finish_reason в телеметрии и отсутствие инъекции max_tokens при compaction."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import final

import pytest

from adapters.passthrough_adapter import PassthroughLimits, _SseRelay
from adapters.passthrough_terminal_policy import TerminalCapture, observe_stream
from core.fallback_admission import (
    build_fallback_admission_report,
    evaluate_route_budget_and_modality,
)
from core.fallback_chain_overrides import collect_local_rejections, prepare_alias_request
from core.fallback_http_hook import dispatch
from core.model_fallback_chain import FallbackCandidate, FallbackChain
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.telemetry_hooks import TelemetryHooksMixin
from core.telemetry_sql import NAMES, make_row


@final
class _CaptureSink:
    def __init__(self) -> None:
        self.captured: list[dict[str, object]] = []

    def is_enabled(self) -> bool:
        return True

    def record_request(self, event: dict[str, object]) -> bool:
        self.captured.append(event)
        return True


@final
class _TailHandler(TelemetryHooksMixin):
    headers: dict[str, str] = {"User-Agent": "ua/1"}
    command: str = "POST"
    path: str = "/v1/chat/completions"
    client_address: tuple[str, int] = ("127.0.0.1", 9887)

    def run_tail(self, tail: bytes) -> None:
        self._telemetry_begin()
        self._telemetry_tail(tail)
        self._telemetry_passthrough_done(200)


def test_hooks_passthrough_done_extracts_nullable_finish_reason() -> None:
    sink = _CaptureSink()
    samples = (
        (b'data: {"choices":[{"finish_reason":null}]}\ndata: {"choices":[{"finish_reason":"length"}]}\n', "length"),
        (b'data: {"choices":[{"delta":{"content":"\\"finish_reason\\": \\"fake\\""},"finish_reason":null}]}\n', None),
        (b'data: {"choices":[{"delta":{"content":"hi"}}]}\n', None),
    )
    for tail, expected in samples:
        handler = _TailHandler()
        handler.set_telemetry_sink(sink)
        handler.run_tail(tail)
        ev = sink.captured[-1]
        assert ev.get("finish_reason") == expected
        assert dict(zip(NAMES, make_row(ev), strict=True))["finish_reason"] == expected


def test_compaction_route_budget_omitted_max_tokens_does_not_inject_cap() -> None:
    base: dict[str, object] = {
        "model": "compaction-resilient",
        "messages": [{"role": "user", "content": "compact"}],
    }
    routes: tuple[tuple[str, dict[str, object]], ...] = (
        ("claude-haiku-5-5", {"context_window": 200_000, "max_tokens": 65_536}),
        (
            "deepseek-v4.1-flash-og",
            {"context_window": 1_000_000, "max_tokens": 65_536, "upstream_model": "deepseek-v4.1-flash"},
        ),
    )
    for model_id, model_cfg in routes:
        out, err_code, err_msg = evaluate_route_budget_and_modality(
            base, model_cfg, alias="compaction-resilient", is_compaction=True, model_id=model_id
        )
        assert (err_code, err_msg) == (None, None)
        assert "max_tokens" not in out and "max_completion_tokens" not in out

    explicit, err_code, err_msg = evaluate_route_budget_and_modality(
        {**base, "max_tokens": 100_000}, {"context_window": 200_000, "max_tokens": 65_536},
        alias="compaction-resilient", is_compaction=True, model_id="step-5",
    )
    assert (err_code, err_msg) == (None, None) and explicit["max_tokens"] == 65_536


def test_admission_provenance_and_budget_target_branches() -> None:
    bad = build_fallback_admission_report("alias-a", (), 0, estimate_provenance="not-valid")
    ok = build_fallback_admission_report("alias-a", (), 0, estimate_provenance="structural")
    assert bad.estimate_provenance == "unknown" and ok.estimate_provenance == "structural"

    out_flag, err1, _ = evaluate_route_budget_and_modality(
        {"model": "custom-m", "messages": [{"role": "user", "content": "hi"}]},
        {"context_window": 100_000, "max_tokens": 4096, "output_budget_injection": True},
        model_id="custom-m",
    )
    assert err1 is None and out_flag["max_tokens"] == 4096

    out_ds, err2, _ = evaluate_route_budget_and_modality(
        {"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hi"}]},
        {"context_window": 100_000, "max_tokens": 4096},
    )
    assert err2 is None and out_ds["max_tokens"] == 4096

    _, err_overflow, _ = evaluate_route_budget_and_modality(
        {"model": "a", "messages": [{"role": "user", "content": "a" * 1000}]},
        {"context_window": 10, "max_tokens": 5},
        enforce_headroom=False,
        is_compaction=True,
    )
    assert err_overflow is not None


@final
@dataclass
class _StreamOut:
    finish_reason: str | None = None
    terminal_outcome: str | None = None
    useful_output_seen: bool = False
    last_usage: dict[str, object] | None = None
    last_chunk: dict[str, object] | None = None
    terminal_capture: TerminalCapture = field(default_factory=TerminalCapture)
    tool_calls_published: int = 0


def test_local_rejections_paid_and_image_limits() -> None:
    candidates = (
        FallbackCandidate("c-paid", "paid", 100_000),
        FallbackCandidate("c-sub", "subscription", 100_000),
    )
    chain = FallbackChain(
        candidates=candidates, declared_context_window=100_000, disabled_target="c-paid",
        preserve_alias_in_response=True, exhausted_status_code=429,
        strip_images=False, max_images=1, default_output_tokens=1024,
    )
    imgs = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,BB=="}},
    ]
    req: dict[str, object] = {"model": "alias", "messages": [{"role": "user", "content": imgs}]}
    prep = prepare_alias_request(req, "alias", chain)
    reasons = {
        r["candidate"]: r["reason"]
        for r in collect_local_rejections(chain, prep, set(), set(), allow_paid=False)
    }
    assert reasons == {"c-paid": "cost_disallowed", "c-sub": "image_limit_exceeded"}

    chain_paid = replace(chain, max_images=None)
    assert collect_local_rejections(chain_paid, prep, {"c-sub"}, set(), allow_paid=True) == []


def test_observe_stream_null_finish_relay_and_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    out1 = _StreamOut()
    observe_stream(out1, {"choices": [{"delta": {"content": "hi"}}]})
    assert out1.finish_reason is None and "finish_reason" not in (out1.last_chunk or {})
    stop_chunk: dict[str, object] = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    observe_stream(out1, stop_chunk)
    assert (out1.last_chunk or {}).get("finish_reason") == "stop"

    limits = PassthroughLimits(
        read_queue_max_entries=8, poll_interval_s=0.01, max_body_bytes=65536, max_parallel_depth=8,
    )
    cases = (
        ({"sanitize": True, "trusted_tools": False}, False),
        ({"sanitize": True, "trusted_tools": True}, True),
        ({"sanitize": False, "trusted_tools": False}, True),
    )
    for opts, expected in cases:
        assert _SseRelay(lambda _b: None, {}, limits, opts).native_tools is expected

    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "deepseek-v4.1-flash", "high")
    assert scope._valid_tools() is False

    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    handler = SimpleNamespace(headers={}, client_address=("127.0.0.1", 1))
    def _auth_ok(_h: object) -> bool:
        return True
    def _noop(*_args: object) -> None:
        return None
    assert dispatch(handler, {"model": "unknown-alias"}, SimpleNamespace(_auth_ok=_auth_ok), _noop) is False
