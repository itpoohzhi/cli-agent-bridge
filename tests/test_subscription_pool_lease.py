"""Integration checks against a real local AF_UNIX JSON-RPC service."""

from __future__ import annotations

import json
import logging
import os
import socket
import tempfile
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core import passthrough_pool_lease as pool
from core import runtime_env
from core import transport_credentials as credentials
from core.subscription_pool_client import (
    PoolClientConfig,
    PoolLeaseUnavailableError,
    SubscriptionPoolClient,
    redact_secrets,
)

SECRET = "oc_sk_dummy_secret_value_1234567890"
Server = tuple[Path, list[dict[str, Any]], dict[str, Any]]


def _reply(request: dict[str, Any], calls: list[dict[str, Any]],
           state: dict[str, Any]) -> dict[str, Any]:
    calls.append(request)
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
    if state.get("rpc_error"):
        response["error"] = {"code": -32000, "message": f"{SECRET} Bearer private-token"}
    elif request["method"] == "report_outcome":
        response["result"] = {"accepted": True}
    else:
        count = sum(call["method"] == "acquire_lease" for call in calls)
        params = request["params"]
        slot = ("sub2", "sub3")[(count - 1) % 2]
        descriptor = {
            "lease_id": f"lease-{count}", "slot_id": slot,
            "vendor_id": params["vendor_id"], "model_id": params["model_id"],
            "session_id": params["session_id"], "revision": count,
            "expires_at": "2099-01-01T00:00:00+00:00",
        }
        response["result"] = {
            "descriptor": descriptor,
            "egress_profile_id": state.get("egress_profile_id", "direct"),
            "credential": {"secret_value": SECRET} if state["credential"] else None,
        }
    return response


def _serve(listener: socket.socket, stop: threading.Event,
           calls: list[dict[str, Any]], state: dict[str, Any],
           failures: list[BaseException]) -> None:
    while not stop.is_set():
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            continue
        try:
            with connection:
                connection.settimeout(1)
                data = bytearray()
                while b"\n" not in data:
                    chunk = connection.recv(4096)
                    if not chunk:
                        raise RuntimeError("mock_request_incomplete")
                    data.extend(chunk)
                request = json.loads(bytes(data).split(b"\n", 1)[0])
                response = _reply(request, calls, state)
                connection.sendall((json.dumps(response) + "\n").encode())
        except Exception as exc:
            failures.append(exc)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="bpool-") as td:
        path = Path(td) / "l.sock"
        calls: list[dict[str, Any]] = []
        state: dict[str, Any] = {"credential": True}
        failures: list[BaseException] = []
        stop = threading.Event()
        monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "true")
        monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_FALLBACK_MODE", "static_fallback")
        monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_VENDORS", "opencode-go")
        monkeypatch.setenv("BRIDGE_POOL_LEASE_SOCKET", str(path))
        monkeypatch.setenv("BRIDGE_POOL_LEASE_TIMEOUT_S", "0.5")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(0.05)
            thread = threading.Thread(
                target=_serve, args=(listener, stop, calls, state, failures), daemon=True,
            )
            thread.start()
            try:
                yield path, calls, state
            finally:
                stop.set()
                thread.join(timeout=2)
                assert not thread.is_alive()
                assert not failures


def _attempt() -> tuple[Any, Any]:
    adapter = SimpleNamespace(config={
        "id": "opencode-go-claude", "timeout_s": 180,
        "api_key_ref": "file:/must/not/be/read",
    })
    exchange = SimpleNamespace(
        request={"model": "claude-sonnet"}, headers={"x-opencode-session": "session"},
        sink=SimpleNamespace(),
    )
    return adapter, exchange


def test_disabled_never_opens_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "false")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("OFF path opened a socket")

    monkeypatch.setattr(socket, "socket", forbidden)
    adapter, exchange = _attempt()
    context = pool.acquire_attempt_lease(adapter, exchange)
    assert context.adapter is adapter and context.lease is None
    context.close()


def test_round_robin_and_credential_precedence(
    server: Server, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("static credential was read")

    monkeypatch.setattr(credentials, "_file_key", forbidden)
    slots: list[str] = []
    for _ in range(4):
        adapter, exchange = _attempt()
        context = pool.acquire_attempt_lease(adapter, exchange)
        assert context.lease is not None
        slots.append(context.lease.slot_id)
        assert context.lease.account_id == context.lease.slot_id
        assert credentials.resolve_credential(context.adapter.config) == SECRET
        assert context.adapter.config["_leased_egress_profile_id"] == "direct"
        assert "_leased_credential" not in adapter.config
        assert "_leased_egress_profile_id" not in adapter.config
        context.close()
    assert slots == ["sub2", "sub3", "sub2", "sub3"]
    acquisitions = [call["params"] for call in server[1]
                    if call["method"] == "acquire_lease"]
    assert all(call["ttl_s"] == 240 and call["pinned_slot_id"] is None
               for call in acquisitions)
    assert len({call["operation_id"] for call in acquisitions}) == 4


@pytest.mark.parametrize(("status", "healthy", "scope", "reason"), [
    (200, True, "ACCOUNT", "ok"),
    (429, False, "ACCOUNT", "http_429"),
    (401, False, "ACCOUNT", "http_401"),
    (402, False, "ACCOUNT", "http_402"),
    (503, False, "TRANSIENT", "http_503"),
    (None, False, "TRANSIENT", "TimeoutError"),
])
def test_report_in_finally(
    server: Server, status: int | None, healthy: bool, scope: str, reason: str,
) -> None:
    adapter, exchange = _attempt()

    def runtime_type(*args: Any) -> Any:
        response = None if status is None else SimpleNamespace(
            status=status, getheader=lambda name: "30" if status == 429 else None,
        )
        return SimpleNamespace(response=response, close=lambda: None)

    def invoke(current: Any, factory: Any) -> None:
        runtime = factory(current, exchange, None)
        try:
            if status is None:
                raise TimeoutError("upstream_timeout")
        finally:
            runtime.close()

    args = (adapter, exchange, invoke, runtime_type, lambda *args: ("m", "r"))
    if status is None:
        with pytest.raises(TimeoutError):
            pool.run_pool_attempt(*args)
    else:
        pool.run_pool_attempt(*args)
    reports = [call["params"] for call in server[1]
               if call["method"] == "report_outcome"]
    assert len(reports) == 1
    report = reports[0]
    assert (report["healthy"], report["scope"], report["reason"]) == (healthy, scope, reason)
    assert report["target"] == "opencode-go:sub2"
    assert report["revision"] == 1 and report["session_id"] == "session"
    if status == 429:
        remaining = datetime.fromisoformat(report["retry_after"]) - datetime.now(UTC)
        assert 0 < remaining.total_seconds() <= 30
    else:
        assert report["retry_after"] is None


@pytest.mark.parametrize("mode", ["static_fallback", "fail_closed"])
def test_missing_credential_always_fails_closed(
    server: Server, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    server[2]["credential"] = False
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_FALLBACK_MODE", mode)
    with pytest.raises(PoolLeaseUnavailableError, match="pool_credential_missing"):
        pool.acquire_attempt_lease(*_attempt())


def test_unavailable_socket_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_POOL_LEASE_SOCKET", str(tmp_path / "missing.sock"))
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_FALLBACK_MODE", "static_fallback")
    adapter, exchange = _attempt()
    assert pool.acquire_attempt_lease(adapter, exchange).adapter is adapter
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_FALLBACK_MODE", "fail_closed")
    with pytest.raises(PoolLeaseUnavailableError):
        pool.acquire_attempt_lease(adapter, exchange)


def test_redaction_and_reporting_failure(
    server: Server, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    context = pool.acquire_attempt_lease(*_attempt())
    assert context.lease is not None
    assert SECRET not in repr(context.lease) + str(context.lease)
    assert SECRET not in redact_secrets(SECRET)
    assert redact_secrets("Bearer private-token explicit", ("explicit",)) == (
        "<REDACTED> <REDACTED>"
    )
    server[2]["rpc_error"] = True
    context.record_status(200)
    context.close()
    context.close()
    client = SubscriptionPoolClient(PoolClientConfig(server[0], 0.5))
    with pytest.raises(PoolLeaseUnavailableError) as caught:
        client.acquire_lease(vendor_id="opencode-go", model_id="m", session_id="s", ttl_s=60)
    assert SECRET not in str(caught.value) + repr(caught.value) + caplog.text
    assert "private-token" not in str(caught.value) + caplog.text


def test_pool_client_config_reads_hot_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hot_socket = str(tmp_path / "hot.sock")
    hot_values = {
        "BRIDGE_POOL_LEASE_SOCKET": hot_socket,
        "BRIDGE_POOL_LEASE_TIMEOUT_S": "3.5",
        "BRIDGE_POOL_LEASE_MAX_LINE_BYTES": "32768",
    }
    monkeypatch.delenv("BRIDGE_POOL_LEASE_SOCKET", raising=False)
    monkeypatch.delenv("BRIDGE_POOL_LEASE_TIMEOUT_S", raising=False)
    monkeypatch.delenv("BRIDGE_POOL_LEASE_MAX_LINE_BYTES", raising=False)
    monkeypatch.setattr(
        runtime_env,
        "get_hot_env_value",
        lambda name: hot_values.get(name, ""),
        raising=False,
    )
    before = dict(os.environ)
    config = PoolClientConfig.from_env()
    assert config.socket_path == Path(hot_socket)
    assert config.timeout_s == 3.5
    assert config.max_line_bytes == 32768
    assert dict(os.environ) == before

    hot_values.clear()
    monkeypatch.setenv("BRIDGE_POOL_LEASE_SOCKET", str(tmp_path / "env.sock"))
    monkeypatch.setenv("BRIDGE_POOL_LEASE_TIMEOUT_S", "1.25")
    fallback = PoolClientConfig.from_env()
    assert fallback.socket_path == tmp_path / "env.sock"
    assert fallback.timeout_s == 1.25
    assert fallback.max_line_bytes == 16384


def test_unobserved_response_reports_transient_unhealthy(server: Server) -> None:
    adapter, exchange = _attempt()

    def runtime_type(*args: Any) -> Any:
        return SimpleNamespace(response=None, close=lambda: None)

    def invoke(current: Any, factory: Any) -> None:
        runtime = factory(current, exchange, None)
        runtime.close()

    pool.run_pool_attempt(adapter, exchange, invoke, runtime_type, lambda *args: ("m", "r"))
    reports = [call["params"] for call in server[1] if call["method"] == "report_outcome"]
    assert len(reports) == 1
    report = reports[0]
    assert (report["healthy"], report["scope"], report["reason"]) == (
        False, "TRANSIENT", "unobserved_response",
    )
    assert report["target"] == "opencode-go:sub2"
    assert report["retry_after"] is None


@pytest.mark.parametrize("config_key", ["egress_profile_id", "pool_egress_profile_id"])
@pytest.mark.parametrize("mode", ["static_fallback", "fail_closed"])
def test_egress_profile_mismatch_fails_closed(
    server: Server, monkeypatch: pytest.MonkeyPatch, config_key: str, mode: str,
) -> None:
    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_FALLBACK_MODE", mode)
    server[2]["egress_profile_id"] = "profile_b"
    failures: list[tuple[Any, ...]] = []
    adapter, exchange = _attempt()
    adapter.config[config_key] = "profile_a"
    adapter.host = None
    adapter._fail = lambda *args, **kwargs: failures.append((args, kwargs))

    def forbidden_invoke(current: Any, factory: Any) -> None:
        raise AssertionError("credentials must not be sent on egress mismatch")

    pool.run_pool_attempt(
        adapter, exchange, forbidden_invoke, lambda *args: None, lambda *args: ("m", "r"),
    )
    assert len(failures) == 1
    assert failures[0][0][1:3] == (503, "route_unavailable")

    acquisitions = [call["params"] for call in server[1] if call["method"] == "acquire_lease"]
    assert len(acquisitions) == 1
    assert acquisitions[0]["egress_profile_id"] == "profile_a"

    reports = [call["params"] for call in server[1] if call["method"] == "report_outcome"]
    assert len(reports) == 1
    report = reports[0]
    assert (report["healthy"], report["scope"], report["reason"], report["target"]) == (
        False, "EGRESS", "egress_profile_mismatch", "profile_b",
    )

    with pytest.raises(PoolLeaseUnavailableError, match="egress_profile_mismatch"):
        pool.acquire_attempt_lease(adapter, exchange)


def test_resolve_pool_vendor_matches_compiled_fleet_backends(
    server: Server, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_path = Path(__file__).resolve().parents[1] / "fleet.json"
    backends: dict[str, dict[str, Any]] = json.loads(
        fleet_path.read_text(encoding="utf-8"),
    )["backends"]

    for backend_name in ("opencode-go", "opencode-go-subq", "opencode-go-claude"):
        cfg = backends[backend_name]
        assert pool.resolve_pool_vendor(cfg) == "opencode-go", backend_name
        assert pool.pool_credential_ready(cfg) is True, backend_name

    # Explicit owned_by-only shape matching opencode-go-claude and adapter-name-only fallback
    assert pool.resolve_pool_vendor({"owned_by": "opencode-go-claude"}) == "opencode-go"
    assert pool.resolve_pool_vendor({}, "opencode-go-subq") == "opencode-go"
    assert pool.resolve_pool_vendor({"kind": "passthrough"}, adapter_name="opencode-go") == (
        "opencode-go"
    )

    # Zero false positives on non-opencode-go backends from compiled fleet.json
    for backend_name in ("neuralwatt", "opencode-zen", "opencode-resident"):
        cfg = backends[backend_name]
        assert pool.resolve_pool_vendor(cfg, backend_name) is None, backend_name
        assert pool.pool_credential_ready(cfg) is False, backend_name

    # Runtime acquire_attempt_lease passes adapter.name fallback into resolve_pool_vendor
    adapter = SimpleNamespace(name="opencode-go-subq", config={"timeout_s": 180})
    exchange = SimpleNamespace(
        request={"model": "qwen3-coder"},
        headers={"x-opencode-session": "session"},
        sink=SimpleNamespace(),
    )
    context = pool.acquire_attempt_lease(adapter, exchange)
    try:
        assert context.lease is not None
        assert context.lease.vendor_id == "opencode-go"
    finally:
        context.close()

    monkeypatch.setenv("BRIDGE_SUBSCRIPTION_POOL_ENABLED", "false")
    assert pool.pool_credential_ready(backends["opencode-go"]) is False


def test_429_lease_is_released_before_next_attempt_acquires_other_slot(
    server: Server,
) -> None:
    """Каждый повтор получает новый lease: 429 закрывается до следующего acquire."""
    slots: list[str] = []

    def run_with_status(status: int) -> None:
        adapter, exchange = _attempt()

        def runtime_type(current: Any, *args: Any) -> Any:
            slots.append(str(current.config["_leased_slot_id"]))
            return SimpleNamespace(
                response=SimpleNamespace(status=status, getheader=lambda name: "30"),
                close=lambda: None,
            )

        def invoke(current: Any, factory: Any) -> None:
            runtime = factory(current, exchange, None)
            runtime.close()

        pool.run_pool_attempt(
            adapter, exchange, invoke, runtime_type, lambda *args: ("m", "r"),
        )

    run_with_status(429)
    run_with_status(200)

    leases = [call["params"] for call in server[1]
              if call["method"] == "acquire_lease"]
    assert len(leases) == 2
    assert all(call["pinned_slot_id"] is None for call in leases)
    assert slots == ["sub2", "sub3"]

    reports = [call["params"] for call in server[1]
               if call["method"] == "report_outcome"]
    assert len(reports) == 2
    assert (reports[0]["healthy"], reports[0]["scope"], reports[0]["reason"]) == (
        False, "ACCOUNT", "http_429",
    )
    assert reports[0]["retry_after"] is not None
    assert (reports[1]["healthy"], reports[1]["scope"], reports[1]["reason"]) == (
        True, "ACCOUNT", "ok",
    )
