"""SQ probe identity and pre-dispatch quarantine failover regressions."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.stdio_drivers.muse_driver import MuseMspDriver
from adapters.stdio_drivers.muse_session_lifecycle import MuseRetainingDriver
from core import passthrough_facade as facade, sq_route_gate
from core.http_post_routing import PostRoute
from core.request_retry_scope import RequestRetryFlags
from core.retry_control import RouteCandidate
from core.routing_contract import ROUTING_ALGORITHM, RouteSpec
from core.stdio_resident.probe_isolation_policy import wrap_for_isolated_probe
from core.stdio_resident.zero_canon_router import ZeroCanonIsolation
from core.zc_static_cwd_and_source import is_muse_driver


@pytest.mark.parametrize("driver_type", [MuseMspDriver, MuseRetainingDriver])
def test_wrapped_muse_probe_keeps_protocol_identity(driver_type: type[MuseMspDriver]) -> None:
    assert is_muse_driver(wrap_for_isolated_probe(driver_type()))


@pytest.mark.parametrize("driver_type", [MuseMspDriver, MuseRetainingDriver])
def test_wrapped_muse_probe_env_is_isolated(
    driver_type: type[MuseMspDriver], tmp_path: Path,
) -> None:
    driver = wrap_for_isolated_probe(driver_type())
    isolation = ZeroCanonIsolation(driver, str(tmp_path), cwd=str(tmp_path))
    env = isolation.env(dict(os.environ))
    assert env is not None
    assert env["HOME"] == os.environ["HOME"]
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR"):
        assert Path(env[key]).resolve().is_relative_to(tmp_path.resolve())


@dataclass
class FakeHandler:
    _trace: object | None = None
    connection: object | None = None
    headers: dict[str, str] = field(default_factory=dict)
    _transport_attempt: object | None = None
    _terminal_pending: object | None = None
    _response_status: int = 0
    responses: list[tuple[int, object]] = field(default_factory=list)
    rejections: list[tuple[int, str, tuple[object, ...], dict[str, str] | None]] = field(default_factory=list)

    def _reject(self, status: int, code: str, *rest: object, extra_headers: dict[str, str] | None = None) -> None:
        self._response_status = status
        self.rejections.append((status, code, rest, extra_headers))

    def _send(self, status: int, body: object) -> None:
        self._response_status = status
        self.responses.append((status, body))


@dataclass
class FakeGuard:
    blocked: bool = False
    successes: int = 0
    releases: int = 0
    errors: int = 0

    def succeed(self, _now: float) -> None:
        self.successes += 1

    def release(self) -> None:
        self.releases += 1

    def record_error(self, *_args: object) -> None:
        self.errors += 1


@dataclass
class FakeReservation:
    consumed: int = 0
    releases: int = 0

    def consume(self) -> bool:
        self.consumed += 1
        return True

    def release_unused(self) -> None:
        self.releases += 1


@dataclass
class RoutingCase:
    route: PostRoute
    specs: tuple[RouteSpec, ...]
    handler: FakeHandler
    guards: dict[str, FakeGuard]
    reservation: FakeReservation = field(default_factory=FakeReservation)
    dispatched: list[str] = field(default_factory=list)


def wire_attempt_ports(monkeypatch: pytest.MonkeyPatch, case: RoutingCase) -> None:
    def acquire(_breakers: object, candidate: RouteCandidate, *_rest: object) -> FakeGuard:
        return case.guards[candidate.route_id]

    def dispatch(selected: PostRoute, *_rest: object) -> None:
        assert case.handler.rejections == []
        case.dispatched.append(str(selected.model["backend"]))
        case.handler._send(200, {"content": "OK"})

    monkeypatch.setattr(facade, "acquire_cb_guard", acquire)
    monkeypatch.setattr(facade, "_dispatch_attempt", dispatch)
    monkeypatch.setattr(facade, "_begin_retry_request", lambda *_: case.reservation)
    monkeypatch.setattr(facade, "prepare_post_body", lambda _: None)
    monkeypatch.setattr(facade, "get_route_cb", lambda _: (None, None))
    monkeypatch.setattr(facade, "flush_terminal", lambda _: None)
    for name in ("_eligible", "_replay_gate"):
        monkeypatch.setattr(facade, name, lambda *_: True)


@pytest.fixture
def routing_case(monkeypatch: pytest.MonkeyPatch) -> RoutingCase:
    monkeypatch.setattr("core.request_retry_dispatch.RequestRetryFlags.read", lambda: RequestRetryFlags())
    monkeypatch.setenv("BRIDGE_DURABLE_RETRY_LEDGER", "0")
    specs = (RouteSpec("primary", "primary", 100, 0), RouteSpec("reserve", "reserve", 0, 0))
    handler = FakeHandler()
    host = SimpleNamespace(
        BACKENDS={spec.backend: SimpleNamespace(id=spec.backend) for spec in specs},
        _client_gone=lambda _: False, _quarantine_denial=lambda *_: None,
    )
    ingress = SimpleNamespace(host=host, handler=handler, provider_id=None, deferred_passthrough_auth=False)
    model = {"backend": "primary", "routing": {
        "algorithm": ROUTING_ALGORITHM, "catalog_hash": "test-catalog", "routes": [
            {"route_id": spec.route_id, "backend": spec.backend, "weight": spec.weight, "priority": spec.priority}
            for spec in specs
        ],
    }}
    route = PostRoute(cast(Any, ingress), {}, "model", "model", 5, model)
    case = RoutingCase(route, specs, handler, {spec.backend: FakeGuard() for spec in specs})
    wire_attempt_ports(monkeypatch, case)
    monkeypatch.setattr("core.sq_composition.get_runtime", lambda: SimpleNamespace(is_enabled=lambda: True))
    return case


def deny_routes(monkeypatch: pytest.MonkeyPatch, denied: set[str]) -> None:
    def evaluate(_rt: object, _model: str, tid: str | None, _route: PostRoute) -> tuple[bool, int | None]:
        return tid not in denied, 17 if tid in denied else None

    monkeypatch.setattr(sq_route_gate, "_call_evaluate_pairs", evaluate)


def test_quarantined_primary_uses_zero_weight_reserve(
    routing_case: RoutingCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    deny_routes(monkeypatch, {"primary"})
    facade._run_routes(routing_case.route, routing_case.specs, "seed", None)
    assert routing_case.handler.rejections == []
    assert routing_case.handler.responses == [(200, {"content": "OK"})]
    assert routing_case.dispatched == ["reserve"]
    assert routing_case.guards["primary"].successes == 0
    assert routing_case.guards["primary"].errors == 0
    assert routing_case.guards["reserve"].successes == 1
    assert [g.releases for g in routing_case.guards.values()] == [1, 1]
    assert routing_case.reservation.consumed == 0
    assert routing_case.reservation.releases == 1


@pytest.mark.parametrize("route_count", [1, 2])
def test_all_quarantined_returns_one_penalty_with_retry_after(
    routing_case: RoutingCase, monkeypatch: pytest.MonkeyPatch, route_count: int,
) -> None:
    deny_routes(monkeypatch, {"primary", "reserve"})
    facade._run_routes(routing_case.route, routing_case.specs[:route_count], "seed", None)
    assert routing_case.dispatched == []
    assert routing_case.handler.responses == []
    assert routing_case.handler.rejections == [(
        503, "model_penalized", ("Model 'model' is temporarily quarantined", "model", 5), {"Retry-After": "17"},
    )]
    assert [g.successes for g in routing_case.guards.values()] == [0, 0]
    assert routing_case.reservation.consumed == 0
    assert routing_case.reservation.releases == 1
