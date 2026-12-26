"""Wire and attempt-lifecycle contracts for pre-send pool refusals."""

import json
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from itertools import product
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
import yaml

from core import passthrough_pool_lease as pool, pool_presend_refusal, subscription_pool_client
from core.bridge_revocation_cache import PoolResilienceRuntime
from core.failover_chain import (
    FailoverChainState,
    FailoverTierPolicy,
    strip_internal_pool_headers,
    tier_policy_for_purpose,
)
from core.failover_config import FailoverBudgets, FailoverFlags, load_failover_config
from core.pool_presend_refusal import (
    PoolCapacityRefusal,
    PoolSocketTransientError,
    build_pool_capacity_refusal,
)
from core.quota_classifier import QuotaRules
from core.retry_control import CircuitPolicy, RouteCandidate, RouteCircuitBreaker
from core.route_attempts import RouteFailover, RouteRefusal
from core.route_cb import RouteCB, RouteCBConfig
from core.route_cb_guard import acquire_cb_guard
from core.routing_contract import PreSendTransientError
from core.subscription_pool_client import PoolClientConfig, PoolLeaseUnavailableError, SubscriptionPoolClient

ROOT = Path(__file__).parents[1]
MODEL = "claude-haiku-5-5"
WAIT_S = 3.0
SECRET = "oc_sk_fake_pool_key"


@pytest.mark.parametrize(("sample", "retry_after"), [(0.0, "8"), (0.5, "10"), (1.0, "12")])
def test_capacity_refusal_public_contract(monkeypatch: pytest.MonkeyPatch, sample: float, retry_after: str) -> None:
    monkeypatch.setattr(pool_presend_refusal, "random", SimpleNamespace(random=lambda: sample))
    reason = f"queue_full slot=private-slot lease=private-lease key={SECRET}"
    refusal = build_pool_capacity_refusal(reason, 10.0, FailoverBudgets(5.25, 1.25, 0.20))
    assert isinstance(refusal, RouteRefusal)
    assert refusal.status_code == 503
    assert refusal.cb_counts is False and refusal.sq_outcome_eligible is False
    assert refusal.precommit_proven is True and refusal.local_trusted is True
    assert dict(refusal.response_headers) == {
        "Content-Type": "application/json",
        "Content-Length": str(len(refusal.response_body)),
        "Retry-After": retry_after,
    }
    code = "pool_capacity_unavailable"
    public = dict(type=code, code=code, message="Subscription pool capacity is temporarily unavailable.")
    assert json.loads(refusal.response_body) == {"error": public}


@pytest.mark.parametrize("legacy", [False, True], ids=["route-cb", "legacy-cb"])
@pytest.mark.parametrize("record_exception", [False, True], ids=["record_error", "record_exception"])
def test_capacity_refusal_releases_guard_without_penalizing_breaker(legacy: bool, record_exception: bool) -> None:
    route = RouteCandidate("backend", "provider", "node", "scope", "model")
    key = (route.origin, route.identity, route.route_id)
    modern = RouteCB(RouteCBConfig(failure_threshold=1), clock=lambda: 100.0)
    old = RouteCircuitBreaker(CircuitPolicy(failure_threshold=1))
    breakers = (None, old) if legacy else (modern, None)
    breaker = old if legacy else modern
    guard = acquire_cb_guard(breakers, route, key, now=100.0, route_count=2)
    assert not guard.blocked

    refusal, release_name = PoolCapacityRefusal(5), "release_probe" if legacy else "release_lease"
    with (
        patch.object(breaker, "record_failure") as failure,
        patch.object(breaker, release_name, wraps=getattr(breaker, release_name)) as release,
    ):
        if record_exception:
            guard.record_exception(refusal, now=100.0)
        else:
            rules = QuotaRules.from_config(env={})
            assert guard.record_error(refusal, object(), RouteFailover(), rules, now=100.0) is refusal
        failure.assert_not_called()
        release.assert_called_once_with(guard.probe if legacy else guard.lease)

    assert guard.done
    followup = acquire_cb_guard(breakers, route, key, now=100.0, route_count=2)
    assert not followup.blocked
    followup.release()


def test_failover_chain_rejects_repeated_provider_and_quota_pair() -> None:
    initial = FailoverChainState()
    first = initial.mark_visited("provider-1", "quota-1")
    assert initial.can_visit("provider-1", "quota-1")
    assert not first.can_visit("provider-1", "quota-1")
    assert first.can_visit("provider-1", "quota-2")
    assert first.can_visit("provider-2", "quota-1")
    chain = first.mark_visited("provider-2", "quota-1")
    assert not chain.can_visit("provider-2", "quota-1")
    assert not chain.can_visit("provider-1", "quota-1")
    assert chain.mark_visited("provider-1", "quota-1") == chain


def test_internal_pool_headers_are_stripped_from_mappings_and_pairs() -> None:
    public = [("Accept", "application/json"), ("Warning", "first"), ("Warning", "second")]
    internal = [
        ("X-Pool-Purpose", "USER"),
        ("x-pool-egress-profile", "egress"),
        (" X-POOL-SLOT-ID ", "slot"),
        ("X-Pool-Lease-Id", "lease"),
    ]
    headers = [public[0], *internal, *public[1:]]
    assert strip_internal_pool_headers(headers) == public
    assert strip_internal_pool_headers(dict(headers)) == dict(public)


@pytest.mark.parametrize("purpose", ["PROBE", "CANARY"])
def test_background_pool_purposes_never_enable_failover_tiers(purpose: str) -> None:
    assert tier_policy_for_purpose(purpose, flags=FailoverFlags(True, True, True, True, True)) == FailoverTierPolicy()


def test_user_pool_purpose_enables_exactly_the_configured_tiers() -> None:
    for queue, presend, break_glass in product((False, True), repeat=3):
        flags = FailoverFlags(
            m0_shadow_enabled=True,
            m1_presend_failover_enabled=presend,
            m2_queue_enabled=queue,
            m3_stale_grace_enabled=True,
            m4_break_glass_enabled=break_glass,
        )
        assert tier_policy_for_purpose("USER", flags=flags) == FailoverTierPolicy(queue, presend, break_glass)


@pytest.fixture
def resilience(monkeypatch: pytest.MonkeyPatch) -> PoolResilienceRuntime:
    monkeypatch.delenv("BRIDGE_POOL_FAILOVER_CONFIG", raising=False)
    config = load_failover_config()
    flags = replace(config.flags, m1_presend_failover_enabled=True, m2_queue_enabled=True)
    runtime = PoolResilienceRuntime.from_config(replace(config, flags=flags))
    monkeypatch.setattr(pool, "pool_lease_enabled", lambda: True)
    monkeypatch.setattr(pool, "pool_vendors", lambda: frozenset({"opencode-go"}))
    monkeypatch.setattr(pool, "pool_fallback_mode", lambda: "fail_closed")
    monkeypatch.setattr(pool, "failover_runtime_from_config", lambda: runtime)
    return runtime


@pytest.fixture
def lease_socket(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    config = PoolClientConfig(Path("/unused/lease.sock"), timeout_s=1.0)
    monkeypatch.setattr(PoolClientConfig, "from_env", lambda: config)
    stream = MagicMock()
    stream.__enter__.return_value = stream
    fake_socket = SimpleNamespace(AF_UNIX=1, SOCK_STREAM=1, socket=Mock(return_value=stream))
    monkeypatch.setattr(subscription_pool_client, "socket", fake_socket)
    return stream


def _run_pool(invoke: Callable[..., None] | None = None) -> None:
    adapter = SimpleNamespace(config={"id": "opencode-go-test"})
    sink = SimpleNamespace(client_gone=lambda: False, accepts_presend_errors=True)
    exchange = SimpleNamespace(request={"model": MODEL}, headers={"X-Pool-Purpose": "USER"}, sink=sink)
    unexpected = Mock(side_effect=AssertionError("unexpected upstream invocation or sink refusal"))
    pool.run_pool_attempt(adapter, exchange, invoke or unexpected, unexpected, unexpected)


def _mock_holder_and_shortages(stream: MagicMock) -> list[str]:
    lease = {
        "descriptor": {
            "lease_id": "lease",
            "slot_id": "slot",
            "vendor_id": "opencode-go",
            "model_id": MODEL,
            "session_id": "session",
            "revision": 1,
            "egress_profile_id": "direct",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        "credential": {"secret_value": SECRET},
    }
    shortage = {"error": {"message": f"no free slot, key={SECRET}"}}
    responses = iter(({"result": lease}, shortage, {"result": {"accepted": True}}, shortage))
    calls: list[str] = []

    def reply(_size: int) -> bytes:
        request = json.loads(stream.sendall.call_args.args[0])
        calls.append(request["method"])
        response = {"jsonrpc": "2.0", "id": request["id"], **next(responses)}
        return json.dumps(response).encode() + b"\n"

    stream.recv.side_effect = reply
    return calls


@pytest.mark.parametrize("fallback_mode", ["fail_closed", "static_fallback"])
def test_pool_release_wakes_waiter_for_one_retry_then_presend_refusal(
    resilience: PoolResilienceRuntime,
    lease_socket: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    fallback_mode: str,
) -> None:
    monkeypatch.setattr(pool, "pool_fallback_mode", lambda: fallback_mode)
    calls = _mock_holder_and_shortages(lease_socket)
    parked = Event()
    wait = resilience.queue._changed.wait

    def observe_wait(timeout: float | None = None) -> bool:
        parked.set()
        return wait(timeout)

    pending: list[Future[None]] = []
    with ThreadPoolExecutor(max_workers=1) as threads:

        def hold_lease(_leased_adapter: object, _runtime_factory: object) -> None:
            pending.append(threads.submit(_run_pool))
            assert parked.wait(WAIT_S)
            assert resilience.queue.depth("A") == 1
            assert calls == ["acquire_lease", "acquire_lease"]

        with patch.object(resilience.queue._changed, "wait", side_effect=observe_wait):
            _run_pool(hold_lease)
            with pytest.raises(PoolCapacityRefusal) as raised:
                pending[0].result(timeout=WAIT_S)

    assert (raised.value.status_code, raised.value.error_code) == (503, "route_unavailable")
    assert SECRET.encode() not in raised.value.response_body
    assert calls == ["acquire_lease", "acquire_lease", "report_outcome", "acquire_lease"]
    assert resilience.queue.depth("A") == 0


def test_socket_refusal_is_presend_transient(resilience: PoolResilienceRuntime, lease_socket: MagicMock) -> None:
    lease_socket.connect.side_effect = ConnectionRefusedError(SECRET)
    with patch.object(resilience.queue._changed, "wait", side_effect=AssertionError("unexpected wait")):
        with pytest.raises(PoolSocketTransientError) as raised:
            _run_pool()

    assert isinstance(raised.value, PreSendTransientError)
    assert raised.value.status_code is None and SECRET not in str(raised.value)
    lease_socket.connect.assert_called_once_with("/unused/lease.sock")
    lease_socket.sendall.assert_not_called()


@pytest.fixture(params=["fleet", "manifest"])
def breakglass(request: pytest.FixtureRequest) -> Iterator[dict[str, object]]:
    """Боевая запись break-glass: по суффиксу (fleet.json) и по явному opt-out (манифест)."""
    if request.param == "fleet":
        fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
        yield fleet["backends"]["opencode-go-breakglass"]
    else:
        yield yaml.safe_load((ROOT / "providers.d/opencode-go-breakglass.yaml").read_text(encoding="utf-8"))


def test_breakglass_never_leases_from_vendor_pool(
    breakglass: dict[str, object], lease_socket: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "1")
    monkeypatch.setattr(pool, "pool_vendors", lambda: frozenset({"opencode-go"}))
    assert pool.pool_lease_enabled() and pool.resolve_pool_vendor({"id": "opencode-go-test"}) == "opencode-go"
    original = deepcopy(breakglass)
    assert pool.resolve_pool_vendor(breakglass) is None and not pool.pool_credential_ready(breakglass)

    adapter = SimpleNamespace(config=breakglass)
    exchange = SimpleNamespace(request={"model": "opencode-go/glm-5.3"}, headers={}, sink=SimpleNamespace())
    invoke = Mock()
    with patch.object(SubscriptionPoolClient, "acquire_lease") as acquire:
        pool.run_pool_attempt(adapter, exchange, invoke, Mock(), Mock())

    acquire.assert_not_called()
    lease_socket.connect.assert_not_called()
    assert invoke.call_args.args[0] is adapter and adapter.config == original  # api_key_ref не подменён


def _short_pool_attempt(
    monkeypatch: pytest.MonkeyPatch, base: PoolResilienceRuntime, *, m1: bool, m2: bool
) -> tuple[PoolResilienceRuntime, Mock, int]:
    """Попытка без свободных слотов; чужой слот освобождается во время первой аренды."""
    flags = replace(base.config.flags, m1_presend_failover_enabled=m1, m2_queue_enabled=m2)
    runtime = PoolResilienceRuntime.from_config(replace(base.config, flags=flags))
    monkeypatch.setattr(pool, "failover_runtime_from_config", lambda: runtime)
    sink = SimpleNamespace(client_gone=lambda: False, accepts_presend_errors=True)
    exchange = SimpleNamespace(request={"model": MODEL}, headers={}, sink=sink)
    adapter = SimpleNamespace(config={"id": "opencode-go-test"}, host="upstream", _fail=Mock())

    def shortage(**_lease: object) -> None:
        if acquire.call_count == 1:
            runtime.on_lease_released(exchange, time.monotonic(), "USER")
        raise PoolLeaseUnavailableError("no free slot")

    with patch.object(SubscriptionPoolClient, "acquire_lease", side_effect=shortage) as acquire:
        pool.run_pool_attempt(adapter, exchange, Mock(), Mock(), Mock(return_value=(MODEL, "request")))
    return runtime, adapter._fail, acquire.call_count


@pytest.mark.parametrize("m1", [False, True], ids=["m1-off", "m1-on"])
def test_m1_flag_switches_legacy_503_to_presend_refusal(
    resilience: PoolResilienceRuntime, lease_socket: MagicMock, monkeypatch: pytest.MonkeyPatch, m1: bool
) -> None:
    if m1:
        with pytest.raises(PoolCapacityRefusal):
            _short_pool_attempt(monkeypatch, resilience, m1=m1, m2=False)
    else:
        _, fail, _ = _short_pool_attempt(monkeypatch, resilience, m1=m1, m2=False)
        fail.assert_called_once()


@pytest.mark.parametrize("m2", [False, True], ids=["m2-off", "m2-on"])
def test_m2_flag_gates_release_accounting_and_queue_retry(
    resilience: PoolResilienceRuntime, lease_socket: MagicMock, monkeypatch: pytest.MonkeyPatch, m2: bool
) -> None:
    runtime, fail, attempts = _short_pool_attempt(monkeypatch, resilience, m1=False, m2=m2)
    fail.assert_called_once()
    assert attempts == 1 + m2  # повтор только после wait_for_slot
    assert runtime.queue.release_marker() == int(m2)
    observed = runtime.queue.wait_for_slot(MODEL, lambda: False, max_wait_s=0)
    assert (observed.s_eff_s is not None) is m2
