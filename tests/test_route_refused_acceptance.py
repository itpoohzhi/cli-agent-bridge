from __future__ import annotations

import ast
import graphlib
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import core.request_retry_dispatch as dispatch
from core.http_post_routing import PostRequestContext, PostRoute
from core.passthrough_adapter_runtime import PassthroughRouteRefusal
from core.refusal_policy import SQGateRefusal, UpstreamStreamRefusal
from core.request_retry_orchestrator import failure_kind
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.request_retry_sink import RequestAttemptSink
from core.route_attempts import AttemptPhase, AttemptState, _record_sq_outcome
from core.routing_contract import PreSendTransientError
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_outcome_classify import classify_sq_outcome
from core.sq_policy import DEFAULT_PROBE_DEADLINE_S, validate_policy_config
from core.sq_route_gate import aggregate_route_allowed, selected_pair_allowed
from core.sq_types import Outcome, PairKey
from tests.sq_test_support import (
    FakeClock,
    SqPaths,
    Stoppable,
    sq_clock as sq_clock,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
    sq_runtimes as sq_runtimes,
)

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "core"


class _SinkInner:
    accepts_presend_errors = False

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        pass

    def write(self, data: bytes) -> None:
        pass


class _EmitHandler:
    def __init__(self) -> None:
        self.connection = object()
        self.emitted: list[str] = []

    def _emit(self, chunk: str) -> None:
        self.emitted.append(chunk)


class _RecordingRuntime:
    def __init__(self) -> None:
        self.calls: list[tuple[PairKey, Outcome, int | float | None]] = []

    def is_enabled(self) -> bool:
        return True

    def record_outcome(
        self, pair: PairKey, outcome: Outcome, *, retry_after_s: int | float | None = None
    ) -> None:
        self.calls.append((pair, outcome, retry_after_s))


class _RejectHandler:
    def __init__(self) -> None:
        self.path = "/v1/chat/completions"
        self.calls: list[tuple[int, str, dict[str, str] | None]] = []

    def _reject(
        self, status: int, kind: str, message: str, model: object, size: int, extra_headers: dict[str, str] | None = None
    ) -> bool:
        self.calls.append((status, kind, extra_headers))
        return False


def test_ac01_d1_stream_refusal() -> None:
    flags = RequestRetryFlags(
        request_retry_orchestrator_enabled=True,
        request_retry_same_route_enabled=True,
        request_retry_failover_enabled=True,
        retry_after_keepalive_headers_enabled=True,
    )
    scope = RequestRetryScope(flags, "/v1/chat/completions", "test-model", "high")
    sink = RequestAttemptSink(_SinkInner(), scope)
    sink.start(200, [("Content-Type", "text/event-stream")])
    sink.write(b": keepalive\n\n")
    body_obj = {"error": {
        "message": "upstream Bearer canary_secret_tok sk-1234567890abcdef123456",
        "type": "upstream_api_error",
        "code": "upstream_turn_failed",
    }}
    raw = ("event: error\r\ndata: " + json.dumps(body_obj) + "\r\n\r\n").encode("utf-8")
    with pytest.raises(UpstreamStreamRefusal) as exc_info:
        sink.write(raw)
    err = exc_info.value
    assert failure_kind(err) == "transport"
    err_inv = UpstreamStreamRefusal(
        502,
        (),
        json.dumps({"error": {"code": "invalid_request_error", "type": "invalid_request_error", "message": "bad"}}),
        error_code="invalid_request_error",
        error_type="invalid_request_error",
    )
    assert failure_kind(err_inv) == "forbidden"
    err_ctx = UpstreamStreamRefusal(
        502, (), b"", error_code="context_length_exceeded", error_type="context_length_exceeded"
    )
    assert failure_kind(err_ctx) == "forbidden"
    handler = _EmitHandler()
    route = SimpleNamespace(model_id="test-model", handler=handler)
    dispatch._emit_committed_stream_error(route, err)
    last = handler.emitted[-1]
    assert last.startswith("data: ")
    first_frame = last.split("\n\n", 1)[0]
    payload = json.loads(first_frame[len("data: ") :])["error"]
    assert payload["type"] == "upstream_api_error"
    assert payload["code"] == "upstream_turn_failed"
    serialized = json.dumps(payload)
    assert "canary_secret_tok" not in serialized
    assert "sk-123456" not in serialized
    assert "route_refused" not in serialized
    assert len(json.dumps({"error": payload}).encode("utf-8")) <= 4096


def test_ac02_d2_probe_deadline() -> None:
    assert DEFAULT_PROBE_DEADLINE_S == 45.0
    assert validate_policy_config().probe_deadline_s == 45.0
    cfg = json.loads((ROOT / "deploy" / "sq-probe-budget.dynamic_config.json").read_text(encoding="utf-8"))
    assert cfg["BRIDGE_SQ_PROBE_DEADLINE_S"] == 45.0
    assert cfg["rollback_value"] == 5.0
    assert ":9882" in cfg["rollback_target"]


def test_ac03_d3_sq_outcome_classify(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _RecordingRuntime()
    monkeypatch.setattr("core.route_attempts.get_runtime", lambda: runtime)
    state = AttemptState(phase=AttemptPhase.SENDING)
    r1 = PassthroughRouteRefusal(503, (), b"")
    assert classify_sq_outcome(r1, state_status_code=503, is_route_refusal=True) is Outcome.FAIL_503
    _record_sq_outcome("m1", "t1", state, r1)
    assert runtime.calls[-1] == (PairKey("m1", "t1"), Outcome.FAIL_503, None)
    r2 = PassthroughRouteRefusal(429, (("Retry-After", "12"),), b"")
    assert classify_sq_outcome(r2, state_status_code=429, is_route_refusal=True) is Outcome.FAIL_429
    _record_sq_outcome("m1", "t1", state, r2)
    assert runtime.calls[-1] == (PairKey("m1", "t1"), Outcome.FAIL_429, 12.0)
    assert classify_sq_outcome(OSError("conn"), is_route_refusal=False) is Outcome.FAIL_TRANSPORT
    assert classify_sq_outcome(PreSendTransientError("reset"), is_route_refusal=False) is Outcome.FAIL_TRANSPORT
    gate_err = SQGateRefusal(503, {"Retry-After": "9"}, b"quarantined", error_code="model_penalized")
    assert classify_sq_outcome(gate_err, state_status_code=503, is_route_refusal=True) is None
    before = len(runtime.calls)
    _record_sq_outcome("m1", "t1", state, gate_err)
    assert len(runtime.calls) == before


def test_ac04_d4_route_gate(
    sq_isolation: SqPaths,
    sq_runtimes: list[Stoppable],
    sq_publish_config: Callable[[object], Path],
    sq_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sq_publish_config(
        {"sliding_quarantine": {
            "enabled": True, "failure_threshold": 1, "min_samples": 1,
            "quarantine_ttl_s": 120.0, "probe_interval_s": 300.0,
        }}
    )
    runtime = SlidingQuarantineRuntime(
        SlidingQuarantineConfigAdapter(stat_ttl_s=0), sq_isolation.quota_cache, sq_isolation.checkpoint
    )
    sq_runtimes.append(runtime)
    monkeypatch.setattr("core.sq_composition.get_runtime", lambda: runtime)
    pair_t1 = PairKey("m1", "t1")
    pair_bridge = PairKey("m1", "bridge")
    now_s = time.time()
    runtime.record_outcome(pair_t1, Outcome.FAIL_429, now_s)
    runtime.record_outcome(pair_bridge, Outcome.FAIL_429, now_s)
    handler = _RejectHandler()
    host = SimpleNamespace(BACKENDS={"b1": SimpleNamespace(id="t1")})
    ctx = PostRequestContext(handler=cast(Any, handler), host=cast(Any, host))
    route = PostRoute(
        ingress=ctx, request={}, model_id="m1", raw_model="m1", model_len=2, model={"backend": "b1"}
    )
    rec_t1 = runtime.owner.snapshot(pair_t1)
    rec_br = runtime.owner.snapshot(pair_bridge)
    assert rec_t1 is not None and rec_br is not None
    n_t1 = len(rec_t1.samples)
    n_br = len(rec_br.samples)
    assert aggregate_route_allowed(route, "m1") is False
    assert selected_pair_allowed(route) is False
    assert len(handler.calls) == 2
    for status, kind, extra_headers in handler.calls:
        assert status == 503
        assert kind == "model_penalized"
        assert extra_headers is not None
        assert 1 <= int(extra_headers["Retry-After"]) <= 300
    rec_t1_after = runtime.owner.snapshot(pair_t1)
    rec_br_after = runtime.owner.snapshot(pair_bridge)
    assert rec_t1_after is not None and rec_br_after is not None
    assert len(rec_t1_after.samples) == n_t1
    assert len(rec_br_after.samples) == n_br
    _ = sq_clock()


def test_ac05_invariants() -> None:
    targets = [
        "refusal_error_view.py", "refusal_policy.py", "request_retry_sink.py",
        "request_retry_orchestrator.py", "request_retry_dispatch.py", "sq_outcome_classify.py",
        "sq_policy.py", "sq_health_owner.py", "http_post_routing.py", "sq_route_gate.py", "route_attempts.py",
    ]
    names = [*targets, "sq_transition.py"]
    sources = {name: (CORE / name).read_text(encoding="utf-8") for name in names}
    limits = {"sq_outcome_classify.py": 60, "route_attempts.py": 586, "sq_transition.py": 294, "request_retry_dispatch.py": 305}
    forbidden = {f"core.{name}" for name in ("dispatch", "post_route", "sq_owner", "sq_gate")}
    deps = {name: set() for name in targets}
    for name, src in sources.items():
        assert len(src.splitlines()) <= limits.get(name, 300), name
        assert not re.search(r"gemini-4-neon|\bagy\b", src), name
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported = [node.module or ""] + [
                    f"{node.module}.{alias.name}" if node.module else alias.name for alias in node.names
                ]
            else:
                continue
            for module in imported:
                assert module not in forbidden and f"core.{module}" not in forbidden, (name, module)
                dep = module.rsplit(".", 1)[-1]
                if name in deps and dep in deps:
                    deps[name].add(dep)
    graphlib.TopologicalSorter({k: sorted(v & deps.keys()) for k, v in deps.items()}).prepare()
