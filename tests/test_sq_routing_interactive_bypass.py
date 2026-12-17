"""Interactive-bypass SQ на post-selection gate `selected_route_allowed`."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from contextvars import copy_context
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core import sq_interactive_policy as policy
from core.http_post_access import _penalty_allowed
from core.http_post_routing import PostRoute, selected_route_allowed
from core.request_id import current_request_id
from core.sq_interactive_policy import try_allow_interactive
from core.sq_types import Outcome, PairKey
from tests.sq_test_support import FakeClock as MonotonicClock, SqPaths
from tests.sq_test_support import sq_isolation as sq_isolation
from tests.sq_test_support import sq_publish_config as sq_publish_config
from tests.sq_test_support import sq_runtimes as sq_runtimes
from tests.test_sq_routing import MODEL, Handler, SqEnv, resolved, sq_env as sq_env

FLAG = "BRIDGE_SLIDING_QUARANTINE_INTERACTIVE_BYPASS_ENABLED"
MAX_REQUESTS = "BRIDGE_SQ_INTERACTIVE_BYPASS_MAX_REQUESTS"
WINDOW_S = "BRIDGE_SQ_INTERACTIVE_BYPASS_WINDOW_S"


@pytest.fixture(autouse=True)
def bypass_env(
    monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths
) -> Iterator[None]:
    """Изолирует флаг, лимиты и singleton политики от рабочего стенда."""
    del sq_isolation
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


class _Req:
    """Слабо-ссылаемый заменитель HTTP-запроса (object() не поддерживает weakref)."""


def _handler(route: PostRoute) -> Handler:
    return cast(Handler, route.handler)


def _arm(route: PostRoute, *, subagent: str | None = None) -> PostRoute:
    """Вешает quarantine-denial и заголовки клиента на уже разрешённый маршрут."""
    host = cast(Any, route.host)
    host._PENALTY_TRACKER = None
    host._quarantine_denial = lambda *_a: SimpleNamespace(
        reason="model_penalized", http=503, body=lambda: b"{}"
    )
    handler = cast(Any, route.handler)
    handler._log_reject = lambda *_a: None
    handler._send = lambda *_a: None
    handler.headers = {} if subagent is None else {"X-Subagent-Id": subagent}
    return route


def _quarantined_route(sq_env: SqEnv, *, subagent: str | None = None) -> PostRoute:
    """Маршрут, разрешённый до карантина пары, затем помещённый в карантин."""
    route = resolved()
    sq_env.runtime.record_outcome(
        PairKey(MODEL, "bridge"), Outcome.FAIL_503, now_s=sq_env.clock()
    )
    return _arm(route, subagent=subagent)


def _call(fn: Any, route: PostRoute, req_id: str, *args: object) -> bool:
    token = current_request_id.set(req_id)
    try:
        return bool(fn(route, *args))
    finally:
        current_request_id.reset(token)


def test_interactive_bypasses_quarantine_automated_is_refused(sq_env: SqEnv) -> None:
    interactive = _quarantined_route(sq_env)
    assert _call(selected_route_allowed, interactive, "req-i-1") is True
    assert _handler(interactive).terminals == []
    automated = _quarantined_route(sq_env, subagent="sa-1")
    assert _call(selected_route_allowed, automated, "req-a-1") is False


def test_interactive_bypass_disabled_keeps_refusal(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FLAG, "0")
    route = _quarantined_route(sq_env)
    assert _call(selected_route_allowed, route, "req-off-1") is False


def test_droid_forbidden_role_still_403_with_bypass(sq_env: SqEnv) -> None:
    route = _quarantined_route(sq_env)
    route.model["backend"] = "droid"
    host = cast(Any, route.host)
    host.denied_subagent = lambda *_a: True
    host._resolve_trace = lambda *_a: SimpleNamespace(subagent_id=None)
    assert _call(selected_route_allowed, route, "req-droid-1") is False
    assert _handler(route).terminals[-1][:2] == (403, "droid_forbidden_for_role")


def test_deferred_auth_still_401_when_sq_bypassed(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = _quarantined_route(sq_env)

    class Passthrough:
        id = "agy"
        owned_by = "provider-owner"

        def validate_client_token(self, _token: object) -> bool:
            return False

    cast(Any, route.host).BACKENDS.items["catalog-a"] = Passthrough()
    cast(Any, route.host).PassthroughAdapter = Passthrough
    cast(Any, route.host)._extract_auth_token = lambda _h: "bad-token"
    errors: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        type(route.ingress),
        "send_error",
        lambda _self, *args, **_kw: errors.append(args),
        raising=False,
    )
    route.ingress.deferred_passthrough_auth = True
    assert _call(selected_route_allowed, route, "req-auth-1") is False
    assert errors == [(401, "auth_error", "unauthorized")]
    assert _handler(route).terminals == []


def test_penalty_then_selected_consume_single_budget_unit(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_REQUESTS, "1")
    other = resolved()
    route = _quarantined_route(sq_env)
    assert _call(_penalty_allowed, route, "req-one", MODEL) is True
    assert _call(selected_route_allowed, route, "req-one") is True
    assert _handler(route).terminals == []
    assert _call(selected_route_allowed, _arm(other), "req-two") is False


def test_sliding_window_prevents_boundary_burst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """True sliding window: an edge-adjacent grant must not double the cap."""
    monkeypatch.setenv(MAX_REQUESTS, "2")
    monkeypatch.setenv(WINDOW_S, "60")
    clock = MonotonicClock(0.0)
    monkeypatch.setattr(policy.time, "monotonic", clock)
    model = "sliding-window-model"
    assert policy._LIMITER.allow(model, _Req()) is True  # t=0
    clock.advance(50.0)
    assert policy._LIMITER.allow(model, _Req()) is True  # t=50
    clock.advance(11.0)  # t=61: t=0 expired, t=50 still active (61-50=11<60)
    assert policy._LIMITER.allow(model, _Req()) is True
    clock.advance(1.0)  # t=62: both grants (50, 61) still within 60s
    assert policy._LIMITER.allow(model, _Req()) is False
    clock.advance(48.0)  # t=110: t=50 now expired (110-50=60)
    assert policy._LIMITER.allow(model, _Req()) is True


def test_spoofed_request_id_across_distinct_ingress_charges_twice(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical spoofed X-Request-Id across two real requests must not dedupe."""
    monkeypatch.setenv(MAX_REQUESTS, "1")
    pending_b = resolved()  # резолв до карантина: resolve-gate не тратит токен
    route_a = _quarantined_route(sq_env)
    route_b = _arm(pending_b)
    for route in (route_a, route_b):
        _handler(route).headers["X-Request-Id"] = "spoofed-1"
    assert try_allow_interactive(route_a, "selected", transport_id="bridge") is True
    assert try_allow_interactive(route_b, "selected", transport_id="bridge") is False


def test_capacity_full_fails_closed_without_evicting_active_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At 256 active models, a 257th is refused and none of the 256 are evicted."""
    monkeypatch.setenv(MAX_REQUESTS, "1")
    monkeypatch.setenv(WINDOW_S, "60")
    for i in range(256):
        assert policy._LIMITER.allow(f"model-{i}", _Req()) is True
    assert policy._LIMITER.allow("model-256", _Req()) is False
    assert policy._LIMITER.allow("model-0", _Req()) is False


def test_record_outcome_success_resets_interactive_bypass_budget(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TRAFFIC_SUCCESS must clear the bypass budget even while still denied."""
    monkeypatch.setenv(MAX_REQUESTS, "1")
    pending_exhausted, pending_fresh = resolved(), resolved()
    route = _quarantined_route(sq_env)
    assert try_allow_interactive(route, "selected", transport_id="bridge") is True
    exhausted = _arm(pending_exhausted)
    # Отдельный HTTP-запрос = отдельный ContextVar-контекст (без req_id).
    assert copy_context().run(try_allow_interactive, exhausted, "selected", transport_id="bridge") is False
    sq_env.runtime.record_outcome(PairKey(MODEL, "bridge"), Outcome.SUCCESS, now_s=sq_env.clock())
    # `_arm` держит статичный denial: is_penalized_route() остаётся True, грант объясняет только reset.
    fresh = _arm(pending_fresh)
    assert try_allow_interactive(fresh, "selected", transport_id="bridge") is True


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> MonotonicClock:
    """Подменяет только monotonic политики; wall-time остаётся реальным."""
    fake = MonotonicClock(now_s=1_000.0)
    monkeypatch.setattr(policy, "time", SimpleNamespace(monotonic=fake, time=time.time))
    return fake


def test_true_sliding_window_has_no_boundary_burst(
    sq_env: SqEnv, clock: MonotonicClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_REQUESTS, "2")
    route = _quarantined_route(sq_env)
    steps = [(0, True), (50, True), (61, True), (62, False), (110, True)]
    start = clock()
    for index, (at, expected) in enumerate(steps):
        clock.now_s = start + at
        assert _call(selected_route_allowed, route, f"req-win-{index}") is expected, at


@pytest.mark.parametrize("source", ["header", "context"])
def test_spoofed_request_id_across_distinct_requests_is_charged_twice(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setenv(MAX_REQUESTS, "1")
    pending = resolved()
    first = _quarantined_route(sq_env)
    second = _arm(pending)
    for route in (first, second):
        _handler(route).headers["X-Request-Id"] = "spoofed-1"
    if source == "header":
        assert selected_route_allowed(first) is True
        assert selected_route_allowed(second) is False
    else:
        assert _call(selected_route_allowed, first, "spoofed-1") is True
        assert _call(selected_route_allowed, second, "spoofed-1") is False


def test_more_than_256_active_models_fail_closed_without_eviction(
    sq_env: SqEnv, clock: MonotonicClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_REQUESTS, "1")
    base = _quarantined_route(sq_env)

    def grant(index: int, tag: str) -> bool:
        route = replace(base, model_id=f"m{index}")
        return _call(policy.try_allow_interactive, route, f"{tag}-{index}", "selected")

    assert all(grant(i, "fill") for i in range(256))
    assert grant(256, "over") is False
    assert grant(0, "again") is False
    clock.advance(61.0)
    assert grant(256, "late") is True


def test_selected_transport_only_quarantine_keeps_budget(
    sq_env: SqEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Карантин только выбранного транспорта не сбрасывает бюджет на penalty-gate."""
    monkeypatch.setenv(MAX_REQUESTS, "1")
    sq_env.runtime.record_outcome(PairKey(MODEL, "agy"), Outcome.FAIL_503)
    for req_id, expected in (("r-1", True), ("r-2", False)):
        route = resolved()
        cast(Any, route.host).BACKENDS.items["agy"] = SimpleNamespace(id="agy")
        route.model["backend"] = "agy"
        assert _call(_penalty_allowed, route, req_id, MODEL) is True
        assert _call(selected_route_allowed, route, req_id) is expected


def test_limiter_reads_monotonic_inside_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Метка времени берётся под `_lock`: deque остаётся монотонным."""
    owned: list[bool] = []
    lock = cast(Any, policy._LIMITER._lock)

    def fake_monotonic() -> float:
        owned.append(bool(lock._is_owned()))
        return 0.0

    stub = SimpleNamespace(monotonic=fake_monotonic, time=time.time)
    monkeypatch.setattr(policy, "time", stub)
    assert policy._LIMITER.allow("lock-model", _Req()) is True
    assert owned and all(owned)
