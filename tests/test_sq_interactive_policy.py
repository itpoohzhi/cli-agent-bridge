"""Контракты ограниченного interactive-bypass SQ и его access-gate."""

from __future__ import annotations

import importlib
import json
import logging
import sys
from collections.abc import Iterator
from dataclasses import replace
from http.client import HTTPMessage
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core import runtime_env
from core.http_post_access import _penalty_allowed
from core.request_id import current_request_id
from core.sq_types import Outcome, PairKey
from tests.sq_test_support import FakeClock, SqPaths
from tests.sq_test_support import sq_isolation as sq_isolation
from tests.sq_test_support import sq_publish_config as sq_publish_config
from tests.sq_test_support import sq_runtimes as sq_runtimes
from tests.test_sq_routing import MODEL, SqEnv, resolved, sq_env as sq_env

FLAG = "BRIDGE_SLIDING_QUARANTINE_INTERACTIVE_BYPASS_ENABLED"
MAX_REQUESTS = "BRIDGE_SQ_INTERACTIVE_BYPASS_MAX_REQUESTS"
WINDOW_S = "BRIDGE_SQ_INTERACTIVE_BYPASS_WINDOW_S"


@pytest.fixture(autouse=True)
def bypass_env(
    monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths
) -> Iterator[None]:
    """Изолирует флаг, лимиты и singleton политики от рабочего стенда."""
    del sq_isolation
    for name in (FLAG, MAX_REQUESTS, WINDOW_S):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(MAX_REQUESTS, "3")
    monkeypatch.setenv(WINDOW_S, "60")
    module = sys.modules.get("core.sq_interactive_policy")
    if module is not None:
        module.reset_interactive_bypass_state()
    yield
    module = sys.modules.get("core.sq_interactive_policy")
    if module is not None:
        module.reset_interactive_bypass_state()


@pytest.fixture
def policy() -> Any:
    """Загружает модуль только в тесте, сохраняя поведенческий Red."""
    return importlib.import_module("core.sq_interactive_policy")


def _tracker(penalized: bool) -> SimpleNamespace:
    return SimpleNamespace(
        get_model_status=lambda _model: {
            "is_penalized": penalized,
            "remaining_cooldown": 30.0,
            "penalized_until": 2_000_000_030.0,
            "retry_after_s": 30,
        }
    )


def _wire_host(
    route: Any,
    runtime: Any = None,
    *,
    penalized: bool = False,
    denial: object | None = None,
) -> None:
    route.host._SQ_RUNTIME = runtime
    route.host._PENALTY_TRACKER = _tracker(penalized)
    route.host._quarantine_denial = lambda *_args: denial


def _quarantine(sq_env: SqEnv, model: str = MODEL) -> None:
    sq_env.runtime.record_outcome(
        PairKey(model, "bridge"), Outcome.FAIL_503, now_s=sq_env.clock()
    )


def _allow(route: Any, req_id: str | None) -> bool:
    token = current_request_id.set(req_id)
    try:
        return _penalty_allowed(route, route.model_id)
    finally:
        current_request_id.reset(token)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, "interactive"),
        ({"X-Subagent-Id": "   "}, "interactive"),
        ({"x-subagent-id": "sa-1"}, "automated"),
        ({"X-SUBAGENT-ID": "sa-1"}, "automated"),
        (None, "unknown"),
        (object(), "unknown"),
        (SimpleNamespace(get=lambda *_a: "sa-1"), "unknown"),
    ],
)
def test_client_kind(policy: Any, headers: object, expected: str) -> None:
    assert policy.client_kind(headers) == expected


def test_client_kind_supports_http_message(policy: Any) -> None:
    headers = HTTPMessage()
    headers["x-subagent-id"] = "sa-1"
    assert policy.client_kind(headers) == "automated"


def test_bypass_flag_precedence_and_hot_reload(
    policy: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    path = tmp_path / "dynamic.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    path.write_text(json.dumps({FLAG: True}), encoding="utf-8")
    assert policy.interactive_bypass_enabled({}) is True
    assert policy.interactive_bypass_enabled({FLAG: "0"}) is False
    path.write_text(json.dumps({FLAG: False}), encoding="utf-8")
    assert policy.interactive_bypass_enabled({}) is False
    assert policy.interactive_bypass_enabled({FLAG: "1"}) is True


@pytest.mark.parametrize("body", ["{broken", json.dumps({FLAG: "true"})])
def test_broken_or_non_bool_config_fails_closed(
    policy: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, body: str
) -> None:
    path = tmp_path / "dynamic.json"
    path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    assert policy.interactive_bypass_enabled({}) is False


def test_numeric_readers_clamp_and_reject_non_finite(
    policy: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    path = tmp_path / "dynamic.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    path.write_text(json.dumps({MAX_REQUESTS: 4, WINDOW_S: 2.5}), encoding="utf-8")
    assert policy.interactive_bypass_max_requests({}) == 4
    assert policy.interactive_bypass_window_s({}) == 2.5
    assert policy.interactive_bypass_max_requests({MAX_REQUESTS: "0"}) == 1
    assert policy.interactive_bypass_max_requests({MAX_REQUESTS: "1001"}) == 1000
    assert policy.interactive_bypass_max_requests({MAX_REQUESTS: "bad"}) == 8
    assert policy.interactive_bypass_window_s({WINDOW_S: "0"}) == 1.0
    assert policy.interactive_bypass_window_s({WINDOW_S: "3601"}) == 3600.0
    assert policy.interactive_bypass_window_s({WINDOW_S: "nan"}) == 60.0
    assert policy.interactive_bypass_window_s({WINDOW_S: "inf"}) == 60.0


def test_sq_and_penalty_bypass_does_not_consume_probe_token(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    sq_env.publish(
        {
            "sliding_quarantine": {
                "enabled": True,
                "failure_threshold": 1,
                "probe_interval_s": 5.0,
                "single_route_protection_enabled": True,
            }
        }
    )
    route = resolved()
    _wire_host(route, sq_env.runtime, penalized=True)
    _quarantine(sq_env)
    sq_env.clock.advance(6.0)
    gate = sq_env.runtime.single_route_gate
    pair = PairKey(MODEL, "bridge")
    record = sq_env.runtime.owner.snapshot(pair)
    assert record is not None
    config = sq_env.runtime.config_adapter.current()
    before = gate.can_evaluate(record, pair, sq_env.clock(), config, route.ingress)
    snapshots = sq_env.runtime.owner.snapshots()
    assert _allow(route, "req-bypass-1") is True
    assert (
        gate.can_evaluate(record, pair, sq_env.clock(), config, route.ingress) == before
    )
    assert gate.last_probe_at(pair) == 0.0
    assert sq_env.runtime.owner.snapshots() == snapshots
    assert cast(Any, route.handler).terminals == []


@pytest.mark.parametrize("headers", [{"X-Subagent-Id": "sa-1"}, None])
def test_automated_or_unknown_client_is_refused_without_spending_budget(
    sq_env: SqEnv, headers: dict[str, str] | None
) -> None:
    route = resolved()
    _wire_host(route, sq_env.runtime, penalized=True)
    _quarantine(sq_env)
    route.handler.headers = headers
    assert _allow(route, "req-refused-1") is False
    assert cast(Any, route.handler).terminals[-1][:2] == (503, "model_penalized")
    route.handler.headers = {}
    assert _allow(route, "req-refused-1") is True
    assert len(cast(Any, route.handler).terminals) == 1


@pytest.mark.parametrize("reset_kind", ["success", "healthy", "window"])
def test_cap_and_clean_budget_reset(
    sq_env: SqEnv, policy: Any, monkeypatch: pytest.MonkeyPatch, reset_kind: str
) -> None:
    monkeypatch.setenv(MAX_REQUESTS, "2")
    clock = FakeClock()
    monkeypatch.setattr(policy.time, "monotonic", clock)
    route = resolved()
    _wire_host(route, sq_env.runtime, penalized=True)
    _quarantine(sq_env)
    assert _allow(route, "req-cap-1") is True
    assert _allow(route, "req-cap-2") is True
    assert _allow(route, "req-cap-3") is False
    assert cast(Any, route.handler).terminals[-1][:2] == (503, "model_penalized")
    if reset_kind == "success":
        policy.record_interactive_success(MODEL)
    elif reset_kind == "healthy":
        sq_env.runtime.unban(PairKey(MODEL, "bridge"))
        route.host._PENALTY_TRACKER = _tracker(False)
        assert _allow(route, "req-normal") is True
        _quarantine(sq_env)
        route.host._PENALTY_TRACKER = _tracker(True)
    else:
        clock.advance(60.0)
    assert _allow(route, "req-after-reset") is True


@pytest.mark.parametrize("source", ["context", "header"])
def test_same_request_id_is_charged_once_across_gates(
    sq_env: SqEnv, policy: Any, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setenv(MAX_REQUESTS, "1")
    route = resolved()
    _wire_host(route, sq_env.runtime, penalized=True)
    _quarantine(sq_env)
    req_id = "req-same-request"
    if source == "header":
        route.handler.headers["X-Request-Id"] = req_id
    assert _allow(route, req_id if source == "context" else None) is True
    assert (
        policy.try_allow_interactive(route, "selected", transport_id="bridge") is True
    )
    assert _allow(route, "req-other-request") is False
    assert cast(Any, route.handler).terminals[-1][:2] == (503, "model_penalized")


def test_penalty_only_and_selected_quarantine_denial_are_bypassed(
    sq_env: SqEnv, policy: Any
) -> None:
    route = resolved()
    _wire_host(route, sq_env.runtime, penalized=True)
    assert policy.try_allow_interactive(route, "penalty") is True
    route.host._PENALTY_TRACKER = _tracker(False)
    _wire_host(route, sq_env.runtime, penalized=False, denial=object())
    assert policy.try_allow_interactive(route, "selected") is True
    assert policy.is_penalized_route(route) is True


def test_budget_is_per_model_and_normal_route_spends_nothing(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_REQUESTS, "1")
    route = resolved()
    other = replace(route, model_id="other-model")
    _wire_host(route, sq_env.runtime, penalized=False)
    _wire_host(other, sq_env.runtime, penalized=False)
    assert _allow(route, "req-normal") is True
    _quarantine(sq_env)
    _quarantine(sq_env, "other-model")
    _wire_host(route, sq_env.runtime, penalized=True)
    assert _allow(route, "req-model-a") is True
    assert _allow(other, "req-model-b") is True
    assert _allow(route, "req-model-c") is False


def test_disabled_bypass_keeps_sq_503(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(FLAG, "0")
    route = resolved()
    _wire_host(route, sq_env.runtime, penalized=True)
    _quarantine(sq_env)
    with caplog.at_level(logging.INFO):
        assert _allow(route, "req-disabled") is False
    assert cast(Any, route.handler).terminals[-1][:2] == (503, "model_penalized")
    assert "sq_interactive_bypass" not in caplog.text


def test_config_snapshot_error_is_caught(
    policy: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_path: str) -> None:
        raise runtime_env.ConfigSnapshotError("broken")

    monkeypatch.setattr(policy, "read_config_snapshot", broken)
    assert policy.interactive_bypass_enabled({}) is False
