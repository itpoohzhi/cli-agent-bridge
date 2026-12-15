"""Pool rotation check: a 429 lease is closed before the next acquire."""
from __future__ import annotations

import socket
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core import passthrough_pool_lease as pool
from tests import test_subscription_pool_lease as legacy


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[legacy.Server]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="bpool-rot-") as td:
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
                target=legacy._serve, args=(listener, stop, calls, state, failures), daemon=True,
            )
            thread.start()
            try:
                yield path, calls, state
            finally:
                stop.set()
                thread.join(timeout=2)
                assert not thread.is_alive()
                assert not failures


def test_429_lease_is_released_before_next_attempt_acquires_other_slot(
    server: legacy.Server,
) -> None:
    """Каждый повтор получает новый lease: 429 закрывается до следующего acquire."""
    slots: list[str] = []

    def run_with_status(status: int) -> None:
        adapter, exchange = legacy._attempt()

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
