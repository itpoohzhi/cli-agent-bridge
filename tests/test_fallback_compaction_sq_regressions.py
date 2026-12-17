"""Регрессии compaction-fallback с Sliding Quarantine и мульти-маршрутными моделями."""

from __future__ import annotations

import functools
import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import core.fallback_http_hook as hook  # noqa: E402
from core.fallback_route_select import accepts_transport, select_fallback_route  # noqa: E402
from core.model_penalty import ModelPenaltyTracker  # noqa: E402
from core.passthrough_autonomy import resolve_target_model  # noqa: E402
from core.quarantine_v2_adapter import QuarantineV2Tracker  # noqa: E402
from core.quarantine_v2_format import wire_bridge_tracker  # noqa: E402
from core.sq_composition import SlidingQuarantineRuntime, reset_runtime_for_tests  # noqa: E402
from core.sq_config_adapter import SlidingQuarantineConfigAdapter  # noqa: E402
from core.sq_types import ConfigSnapshot, HealthState, Outcome, PairKey  # noqa: E402

SECRET = "sq-fallback-secret-must-not-leak"


@dataclass
class _Clock:
    now_s: float = 1_750_000_000.0

    def __call__(self) -> float:
        return self.now_s


class _FakeQuotaCache:
    def __init__(self) -> None:
        self.blocked: set[str] = set()

    def is_blocked(self, model_id: str) -> bool:
        return model_id in self.blocked

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None:
        del ttl_s, reason
        self.blocked.add(model_id)


@dataclass
class _CaptureSink:
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    chunks: list[bytes] = field(default_factory=list)

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status = status
        self.headers = {k.lower(): v for k, v in headers}

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    @property
    def body(self) -> bytes:
        return b"".join(self.chunks)

    def json(self) -> dict[str, Any]:
        return json.loads(self.body.decode("utf-8"))


def _make_adapter(backend_id: str, owned_by: str = "bridge") -> Any:
    limits = SimpleNamespace(read_queue_max_entries=16, poll_interval_s=0.01, max_body_bytes=131072)
    return SimpleNamespace(
        id=backend_id,
        owned_by=owned_by,
        config={"enabled": True},
        limits=limits,
        handle=lambda **kw: None,
    )


class _FakeBackends:
    def __init__(self, primary_map: dict[str, str], all_ids: tuple[str, ...]) -> None:
        self._primary_map = primary_map
        self._adapters = {bid: _make_adapter(bid) for bid in all_ids}

    def adapter_for_model(self, model_id: str) -> Any:
        bid = self._primary_map.get(model_id)
        return self._adapters.get(bid) if bid is not None else None

    def get(self, backend_id: str) -> Any:
        return self._adapters.get(backend_id)


def _fleet_models() -> dict[str, dict[str, Any]]:
    return {
        "claude-haiku-5-5": {
            "id": "claude-haiku-5-5", "backend": "claude-p", "max_tokens": 128000,
            "routing": {"routes": [
                {"route_id": "claude-p", "backend": "claude-p", "weight": 100, "priority": 10, "max_tokens": 128000},
                {"route_id": "opencode-go-claude", "backend": "opencode-go-claude", "weight": 0, "priority": 15, "max_tokens": 128000},
            ]},
        },
        "step-5": {
            "id": "step-5", "backend": "stepfun-plan", "max_tokens": 128000,
            "routing": {"routes": [
                {"route_id": "opencode-go-step", "backend": "opencode-go-step", "weight": 0, "priority": 25, "max_tokens": 65536, "params": {"temperature": 0.2}},
                {"route_id": "stepfun-plan", "backend": "stepfun-plan", "weight": 100, "priority": 10, "max_tokens": 128000},
            ]},
        },
        "deepseek-v4.1-flash": {
            "id": "deepseek-v4.1-flash", "backend": "neuralwatt", "max_tokens": 393216,
            "routing": {"routes": [
                {"route_id": "neuralwatt", "backend": "neuralwatt", "weight": 100, "priority": 5, "max_tokens": 393216},
                {"route_id": "opencode-go", "backend": "opencode-go", "weight": 0, "priority": 10, "max_tokens": 384000, "upstream_model": "deepseek-v4.1-flash-og"},
            ]},
        },
    }


@dataclass
class _Env:
    runtime: SlidingQuarantineRuntime
    tracker: ModelPenaltyTracker
    clock: _Clock
    host: Any
    sink: _CaptureSink
    failure_calls: list[tuple[tuple[Any, ...], dict[str, Any]]]
    success_calls: list[tuple[tuple[Any, ...], dict[str, Any]]]
    blocked_notes: set[str]
    upstream_calls: list[tuple[str, dict[str, Any]]]


@pytest.fixture
def sq_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Env]:
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_ROUTING_WEIGHTS_ENABLED", "false")
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_ENABLED", "false")
    monkeypatch.setenv("BRIDGE_SLIDING_QUARANTINE_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("BRIDGE_SQ_CHECKPOINT_PATH", str(tmp_path / "checkpoint.json"))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic.json"))
    monkeypatch.setenv("BRIDGE_FALLBACK_CHAINS_PATH", str(ROOT / "fallback_chains.d"))
    hook._CACHE.clear()

    clock = _Clock()
    monkeypatch.setattr("core.sq_composition.time.time", clock)
    monkeypatch.setattr("core.model_penalty_sq.time.time", clock)
    config = ConfigSnapshot(enabled=True, failure_threshold=1, quarantine_ttl_s=120.0)
    cfg_adapter = SlidingQuarantineConfigAdapter()
    monkeypatch.setattr(cfg_adapter, "current", lambda now_s=None: config)
    runtime = SlidingQuarantineRuntime(config_adapter=cfg_adapter)
    reset_runtime_for_tests(runtime)

    backends = _FakeBackends(
        primary_map={
            "claude-haiku-5-5": "claude-p",
            "step-5": "stepfun-plan",
            "deepseek-v4.1-flash": "neuralwatt",
        },
        all_ids=(
            "claude-p", "opencode-go-claude", "stepfun-plan",
            "opencode-go-step", "neuralwatt", "opencode-go",
        ),
    )
    tracker = ModelPenaltyTracker(tmp_path / "penalties.json", max_start_fails=1, cooldown_seconds=120.0)
    wire_bridge_tracker(tracker, lambda: backends)

    failure_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    orig_fail = tracker.record_start_failure

    @functools.wraps(orig_fail)
    def _spy_fail(*a: Any, **k: Any) -> Any:
        failure_calls.append((a, k))
        return orig_fail(*a, **k)

    monkeypatch.setattr(tracker, "record_start_failure", _spy_fail)
    success_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    orig_succ = tracker.record_start_success

    @functools.wraps(orig_succ)
    def _spy_succ(*a: Any, **k: Any) -> Any:
        success_calls.append((a, k))
        return orig_succ(*a, **k)

    monkeypatch.setattr(tracker, "record_start_success", _spy_succ)

    sink = _CaptureSink()
    blocked_notes: set[str] = set()
    host = SimpleNamespace(
        BACKENDS=backends, FLEET={"models": _fleet_models()}, PROVIDER_SCOPES={}, INTERNAL_MODEL_IDS=set(),
        _PENALTY_TRACKER=tracker, _QUOTA_CB_CACHE=_FakeQuotaCache(),
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda m: m in blocked_notes),
        _quarantine_denial=lambda m, s: None, _auth_ok=lambda h: True, _trace_headers=lambda t: [],
        _HandlerSink=lambda h, extra_headers=None: sink,
        _strip_passthrough_env=lambda raw, req: (raw, req), resolve_target_model=resolve_target_model,
    )
    env = _Env(runtime, tracker, clock, host, sink, failure_calls, success_calls, blocked_notes, [])
    try:
        yield env
    finally:
        hook._CACHE.clear()
        reset_runtime_for_tests(None)
        runtime.stop()


def _ok_upstream(
    env: _Env, responder: Callable[[Any, dict[str, Any], Any], None] | None = None
) -> Callable[..., None]:
    def upstream(adapter: Any, request: dict[str, Any], pipe: Any) -> None:
        env.upstream_calls.append((adapter.id, dict(request)))
        if responder is not None:
            responder(adapter, request, pipe)
            return
        body = json.dumps({
            "id": "cmpl-1", "object": "chat.completion", "created": 1,
            "model": request["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        }).encode("utf-8")
        pipe.start(200, [("Content-Type", "application/json")])
        pipe.write(body)

    return upstream


def _handler(headers: dict[str, str] | None = None) -> Any:
    return SimpleNamespace(headers=headers or {}, _trace=None, _reply_error=lambda *a, **k: None)


def _quarantine_pair(env: _Env, model: str, transport: str) -> None:
    env.runtime.record_outcome(PairKey(model, transport), Outcome.FAIL_OTHER, env.clock.now_s)
    snap = env.runtime.owner.snapshot(PairKey(model, transport))
    assert snap is not None and snap.state is HealthState.QUARANTINED


def test_quarantined_candidate_skipped_without_sliding_sq_or_recording_failure(sq_env: _Env) -> None:
    _quarantine_pair(sq_env, "claude-haiku-5-5", "claude-p")
    _quarantine_pair(sq_env, "claude-haiku-5-5", "opencode-go-claude")
    before = sq_env.runtime.owner.snapshot(PairKey("claude-haiku-5-5", "claude-p"))
    assert before is not None

    req = {"model": "compaction-resilient", "messages": [{"role": "user", "content": "hi"}]}
    for _ in range(3):
        sq_env.clock.now_s += 5.0
        assert hook.dispatch(_handler(), req, sq_env.host, _ok_upstream(sq_env)) is True
        assert sq_env.sink.status == 200

    after = sq_env.runtime.owner.snapshot(PairKey("claude-haiku-5-5", "claude-p"))
    assert after is not None
    assert after.consecutive_failures == before.consecutive_failures == 1
    assert after.quarantine_until_s == before.quarantine_until_s
    assert sq_env.failure_calls == []
    assert [bid for bid, _ in sq_env.upstream_calls] == ["stepfun-plan", "stepfun-plan", "stepfun-plan"]


def test_multiroute_deepseek_uses_live_opencode_go_when_neuralwatt_quarantined(sq_env: _Env) -> None:
    for model, transport in (
        ("claude-haiku-5-5", "claude-p"), ("claude-haiku-5-5", "opencode-go-claude"),
        ("step-5", "stepfun-plan"), ("step-5", "opencode-go-step"),
        ("deepseek-v4.1-flash", "neuralwatt"),
    ):
        _quarantine_pair(sq_env, model, transport)
    nw_before = sq_env.runtime.owner.snapshot(PairKey("deepseek-v4.1-flash", "neuralwatt"))
    assert nw_before is not None

    req = {"model": "compaction-resilient", "messages": [{"role": "user", "content": "compact"}]}
    assert hook.dispatch(_handler(), req, sq_env.host, _ok_upstream(sq_env)) is True
    assert sq_env.sink.status == 200
    assert sq_env.sink.headers["x-bridge-fallback-model"] == "deepseek-v4.1-flash"
    assert sq_env.sink.headers["x-bridge-fallback-attempts"] == "1"
    assert sq_env.upstream_calls == [("opencode-go", {
        "model": "deepseek-v4.1-flash-og",
        "messages": [{"role": "user", "content": "compact"}],
        "reasoning_effort": "low",
    })]
    assert sq_env.failure_calls == []
    assert sq_env.success_calls == [(("deepseek-v4.1-flash",), {"transport": "opencode-go"})]
    nw_after = sq_env.runtime.owner.snapshot(PairKey("deepseek-v4.1-flash", "neuralwatt"))
    assert nw_after is not None
    assert nw_after.consecutive_failures == nw_before.consecutive_failures == 1
    assert nw_after.quarantine_until_s == nw_before.quarantine_until_s


def test_multiroute_step5_uses_live_opencode_go_step_with_route_params_and_cap(sq_env: _Env) -> None:
    for model, transport in (
        ("claude-haiku-5-5", "claude-p"), ("claude-haiku-5-5", "opencode-go-claude"),
        ("step-5", "stepfun-plan"),
    ):
        _quarantine_pair(sq_env, model, transport)

    req = {
        "model": "compaction-resilient",
        "messages": [{"role": "user", "content": "compact"}],
        "max_tokens": 100000,
    }
    assert hook.dispatch(_handler(), req, sq_env.host, _ok_upstream(sq_env)) is True
    assert sq_env.sink.status == 200
    assert len(sq_env.upstream_calls) == 1
    bid, sent = sq_env.upstream_calls[0]
    assert bid == "opencode-go-step"
    assert sent["max_tokens"] == 65536
    assert sent["temperature"] == 0.2
    assert sq_env.success_calls == [(("step-5",), {"transport": "opencode-go-step"})]
    assert sq_env.failure_calls == []


def test_all_candidates_and_routes_quarantined_returns_503_without_sliding_sq(sq_env: _Env) -> None:
    all_pairs = (
        ("claude-haiku-5-5", "claude-p"), ("claude-haiku-5-5", "opencode-go-claude"),
        ("step-5", "stepfun-plan"), ("step-5", "opencode-go-step"),
        ("deepseek-v4.1-flash", "neuralwatt"), ("deepseek-v4.1-flash", "opencode-go"),
    )
    for model, transport in all_pairs:
        _quarantine_pair(sq_env, model, transport)
    snapshots_before = {
        pair: sq_env.runtime.owner.snapshot(PairKey(*pair)) for pair in all_pairs
    }

    req = {"model": "compaction-resilient", "messages": [{"role": "user", "content": SECRET}]}
    assert hook.dispatch(_handler(), req, sq_env.host, _ok_upstream(sq_env)) is True
    assert sq_env.sink.status == 503
    assert sq_env.sink.headers["x-bridge-fallback-attempts"] == "0"
    assert 1 <= int(sq_env.sink.headers["retry-after"]) <= 120
    error = sq_env.sink.json()["error"]
    assert error["type"] == "service_unavailable_error"
    assert error["code"] == "fallback_chain_exhausted"
    assert error["attempts"] == [
        {"model": "claude-haiku-5-5", "class": "penalized"},
        {"model": "step-5", "class": "penalized"},
        {"model": "deepseek-v4.1-flash", "class": "penalized"},
    ]
    assert SECRET not in sq_env.sink.body.decode("utf-8")
    assert sq_env.failure_calls == []
    assert sq_env.upstream_calls == []
    for pair, before in snapshots_before.items():
        after = sq_env.runtime.owner.snapshot(PairKey(*pair))
        assert before is not None and after is not None
        assert after.consecutive_failures == before.consecutive_failures == 1
        assert after.quarantine_until_s == before.quarantine_until_s


def test_real_429_quota_exhaustion_preserves_429_rate_limit_error(sq_env: _Env) -> None:
    def quota_429(adapter: Any, request: dict[str, Any], pipe: Any) -> None:
        del adapter, request
        body = json.dumps({
            "error": {"code": "GoUsageLimitError", "message": f"resets in 2h {SECRET}"}
        }).encode("utf-8")
        pipe.start(429, [("Content-Type", "application/json")])
        pipe.write(body)

    req = {"model": "compaction-resilient", "messages": [{"role": "user", "content": "hi"}]}
    assert hook.dispatch(_handler(), req, sq_env.host, _ok_upstream(sq_env, quota_429)) is True
    assert sq_env.sink.status == 429
    error = sq_env.sink.json()["error"]
    assert error["type"] == "rate_limit_error"
    assert error["code"] == "fallback_chain_exhausted"
    assert all(a["class"] == "429_quota" for a in error["attempts"])
    assert SECRET not in sq_env.sink.body.decode("utf-8")
    assert sq_env.failure_calls == []


def test_notes_blocked_skips_without_penalty_and_honours_bypass_header(sq_env: _Env) -> None:
    sq_env.blocked_notes.update({"claude-haiku-5-5", "step-5", "deepseek-v4.1-flash"})
    req = {"model": "compaction-resilient", "messages": [{"role": "user", "content": "hi"}]}
    assert hook.dispatch(_handler(), req, sq_env.host, _ok_upstream(sq_env)) is True
    assert sq_env.sink.status == 503
    assert sq_env.sink.headers["x-bridge-fallback-attempts"] == "0"
    error = sq_env.sink.json()["error"]
    assert error["type"] == "service_unavailable_error"
    assert [a["class"] for a in error["attempts"]] == ["notes_blocked", "notes_blocked", "notes_blocked"]
    assert sq_env.failure_calls == []

    assert hook.dispatch(
        _handler({"X-Bypass-Model-Filter": "1"}), req, sq_env.host, _ok_upstream(sq_env)
    ) is True
    assert sq_env.sink.status == 200
    assert sq_env.upstream_calls == [("claude-p", {
        "model": "claude-haiku-5-5",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "low",
    })]


def test_reserve_route_failure_records_failure_on_reserve_transport_only(sq_env: _Env) -> None:
    for model, transport in (
        ("claude-haiku-5-5", "claude-p"), ("claude-haiku-5-5", "opencode-go-claude"),
        ("step-5", "stepfun-plan"), ("step-5", "opencode-go-step"),
        ("deepseek-v4.1-flash", "neuralwatt"),
    ):
        _quarantine_pair(sq_env, model, transport)
    nw_before = sq_env.runtime.owner.snapshot(PairKey("deepseek-v4.1-flash", "neuralwatt"))
    assert nw_before is not None

    def upstream_503(adapter: Any, request: dict[str, Any], pipe: Any) -> None:
        del adapter, request
        pipe.start(503, [("Content-Type", "application/json")])
        pipe.write(b'{"error":{"message":"upstream down"}}')

    req = {"model": "compaction-resilient", "messages": [{"role": "user", "content": "hi"}]}
    assert hook.dispatch(_handler(), req, sq_env.host, _ok_upstream(sq_env, upstream_503)) is True
    assert sq_env.sink.status == 503
    assert sq_env.sink.headers["x-bridge-fallback-attempts"] == "1"
    assert sq_env.failure_calls == [
        (("deepseek-v4.1-flash", "http_503"), {"transport": "opencode-go"})
    ]
    nw_after = sq_env.runtime.owner.snapshot(PairKey("deepseek-v4.1-flash", "neuralwatt"))
    og_after = sq_env.runtime.owner.snapshot(PairKey("deepseek-v4.1-flash", "opencode-go"))
    assert nw_after is not None and og_after is not None
    assert nw_after.consecutive_failures == nw_before.consecutive_failures == 1
    assert og_after.state is HealthState.QUARANTINED


class _PairKeyedTracker:
    """Трекер с явным параметром transport, где default-транспорт != primary.id."""

    def __init__(self, default_transport: str = "unmatched-default") -> None:
        self._default_transport = default_transport
        self.penalized: set[tuple[str, str]] = set()
        self.fail_counts: dict[tuple[str, str], int] = {}
        self.failure_calls: list[tuple[str, str, str | None]] = []
        self.success_calls: list[tuple[str, str | None]] = []

    def _key(self, model_id: str, transport: str | None) -> tuple[str, str]:
        return (model_id, transport if transport is not None else self._default_transport)

    def get_model_status(self, model_id: str, transport: str | None = None) -> dict[str, Any]:
        key = self._key(model_id, transport)
        penalized = key in self.penalized
        return {
            "is_penalized": penalized,
            "fails": self.fail_counts.get(key, 0),
            "remaining_cooldown": 60.0 if penalized else 0.0,
        }

    def record_start_failure(
        self, model_id: str, error_reason: str = "", *, transport: str | None = None
    ) -> tuple[bool, int, float]:
        self.failure_calls.append((model_id, error_reason, transport))
        key = self._key(model_id, transport)
        self.fail_counts[key] = self.fail_counts.get(key, 0) + 1
        self.penalized.add(key)
        return True, self.fail_counts[key], 60.0

    def record_start_success(self, model_id: str, transport: str | None = None) -> None:
        self.success_calls.append((model_id, transport))
        key = self._key(model_id, transport)
        self.penalized.discard(key)
        self.fail_counts.pop(key, None)


def _make_host_with_tracker(tracker: Any) -> tuple[Any, _CaptureSink]:
    backends = _FakeBackends(
        primary_map={
            "claude-haiku-5-5": "claude-p",
            "step-5": "stepfun-plan",
            "deepseek-v4.1-flash": "neuralwatt",
        },
        all_ids=(
            "claude-p", "opencode-go-claude", "stepfun-plan",
            "opencode-go-step", "neuralwatt", "opencode-go",
        ),
    )
    sink = _CaptureSink()
    host = SimpleNamespace(
        BACKENDS=backends, FLEET={"models": _fleet_models()}, PROVIDER_SCOPES={}, INTERNAL_MODEL_IDS=set(),
        _PENALTY_TRACKER=tracker, _QUOTA_CB_CACHE=_FakeQuotaCache(),
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda m: False),
        _quarantine_denial=lambda m, s: None, _auth_ok=lambda h: True, _trace_headers=lambda t: [],
        _HandlerSink=lambda h, extra_headers=None: sink,
        _strip_passthrough_env=lambda raw, req: (raw, req), resolve_target_model=resolve_target_model,
    )
    return host, sink


def test_primary_route_failure_and_success_use_explicit_primary_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-012: primary lookup и запись failure/success используют единый ключ (model, primary.id)."""
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_ROUTING_WEIGHTS_ENABLED", "false")
    monkeypatch.setenv("BRIDGE_FALLBACK_CHAINS_PATH", str(ROOT / "fallback_chains.d"))
    hook._CACHE.clear()
    tracker = _PairKeyedTracker(default_transport="unmatched-default")
    host, sink = _make_host_with_tracker(tracker)
    req = {"model": "compaction-resilient", "messages": [{"role": "user", "content": "hi"}]}

    def fail_primary_claude(adapter: Any, request: dict[str, Any], pipe: Any) -> None:
        if adapter.id == "claude-p":
            pipe.start(503, [("Content-Type", "application/json")])
            pipe.write(b'{"error":{"message":"primary down"}}')
            return
        body = json.dumps({
            "id": "cmpl-1", "object": "chat.completion", "created": 1, "model": request["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        }).encode("utf-8")
        pipe.start(200, [("Content-Type", "application/json")])
        pipe.write(body)

    try:
        assert hook.dispatch(_handler(), req, host, fail_primary_claude) is True
        assert sink.status == 200
        assert tracker.failure_calls == [("claude-haiku-5-5", "http_503", "claude-p")]
        assert ("claude-haiku-5-5", "claude-p") in tracker.penalized
        assert ("claude-haiku-5-5", "unmatched-default") not in tracker.penalized
        assert tracker.success_calls == [("step-5", "stepfun-plan")]

        selected = select_fallback_route(host, _handler(), {"model": "claude-haiku-5-5"}, None)
        assert selected.adapter.id == "opencode-go-claude"
        assert selected.is_primary is False

        # После истечения cooldown (is_penalized=False, но fails=1 сохраняется) успех на primary
        # обязан вызвать record_start_success(..., transport=primary.id) и снять статус именно (model, primary.id).
        tracker.penalized.discard(("claude-haiku-5-5", "claude-p"))
        tracker.penalized.add(("claude-haiku-5-5", "unmatched-default"))
        tracker.fail_counts[("claude-haiku-5-5", "unmatched-default")] = 2

        def ok_upstream(adapter: Any, request: dict[str, Any], pipe: Any) -> None:
            del adapter
            body = json.dumps({
                "id": "cmpl-2", "object": "chat.completion", "created": 1, "model": request["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            }).encode("utf-8")
            pipe.start(200, [("Content-Type", "application/json")])
            pipe.write(body)

        assert hook.dispatch(_handler(), req, host, ok_upstream) is True
        assert sink.status == 200
        assert tracker.success_calls[-1] == ("claude-haiku-5-5", "claude-p")
        assert tracker.get_model_status("claude-haiku-5-5", transport="claude-p") == {
            "is_penalized": False,
            "fails": 0,
            "remaining_cooldown": 0.0,
        }
        assert ("claude-haiku-5-5", "unmatched-default") in tracker.penalized
        assert tracker.fail_counts[("claude-haiku-5-5", "unmatched-default")] == 2
    finally:
        hook._CACHE.clear()


def test_accepts_transport_requires_explicit_parameter_not_var_keyword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-012: accepts_transport различает явный transport и голый Mock(*args, **kwargs)."""
    assert accepts_transport(ModelPenaltyTracker.get_model_status) is True
    assert accepts_transport(ModelPenaltyTracker.record_start_failure) is True
    assert accepts_transport(ModelPenaltyTracker.record_start_success) is True
    assert accepts_transport(QuarantineV2Tracker.get_model_status) is True
    assert accepts_transport(QuarantineV2Tracker.record_start_failure) is True
    assert accepts_transport(QuarantineV2Tracker.record_start_success) is True
    assert accepts_transport(Mock()) is False
    assert accepts_transport(lambda model, **kwargs: None) is False
    assert accepts_transport(lambda model, transport=None: None) is True

    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_ROUTING_WEIGHTS_ENABLED", "false")
    monkeypatch.setenv("BRIDGE_FALLBACK_CHAINS_PATH", str(ROOT / "fallback_chains.d"))
    hook._CACHE.clear()
    mock_success = Mock()
    tracker = SimpleNamespace(
        get_model_status=lambda model, transport=None: {"is_penalized": False},
        record_start_failure=lambda model, reason, transport=None: (False, 0, 0.0),
        record_start_success=mock_success,
    )
    host, sink = _make_host_with_tracker(tracker)
    req = {"model": "compaction-resilient", "messages": [{"role": "user", "content": "hi"}]}

    def ok_upstream(adapter: Any, request: dict[str, Any], pipe: Any) -> None:
        del adapter
        body = json.dumps({
            "id": "cmpl-3", "object": "chat.completion", "created": 1, "model": request["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        }).encode("utf-8")
        pipe.start(200, [("Content-Type", "application/json")])
        pipe.write(body)

    try:
        assert hook.dispatch(_handler(), req, host, ok_upstream) is True
        assert sink.status == 200
        mock_success.assert_called_once_with("claude-haiku-5-5")
    finally:
        hook._CACHE.clear()
