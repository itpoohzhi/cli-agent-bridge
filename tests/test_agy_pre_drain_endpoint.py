"""Management `/v1/drain` agy-bridge: аутентификация, идемпотентный запуск, listener открыт для опроса."""
from __future__ import annotations

import http.client
import importlib.util
import json
import signal
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core import subbridge_drain_control as drain_control
from core.subbridge_lifecycle import SubbridgeHooks, SubbridgeLifecycle

REPO = Path(__file__).resolve().parents[1]
KEY = "pre-drain-key"


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGY_BRIDGE_KEY", KEY)
    monkeypatch.setenv("BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED", "true")
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location("agy_pre_drain_under_test", REPO / "bridges" / "agy-bridge" / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    life = module._LIFECYCLE
    held = {"n": 1}
    monkeypatch.setattr(life, "active_procs", lambda: held["n"])
    httpd = module.Server(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    yield module, life, httpd, held
    held["n"] = 0
    if life.is_draining():
        life.drain_completed.wait(5)
    httpd.shutdown()
    thread.join(5)
    httpd.server_close()
    life.reset()


def call(httpd: Any, method: str, path: str, auth: bool = True) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=3)
    headers = {"Authorization": f"Bearer {KEY}"} if auth else {}
    conn.request(method, path, body=b"{}" if method == "POST" else None, headers=headers)
    resp = conn.getresponse()
    out = resp.status, json.loads(resp.read() or b"{}")
    conn.close()
    return out


def test_drain_endpoint_requires_auth(bridge) -> None:
    _, life, httpd, _ = bridge
    assert call(httpd, "POST", "/v1/drain", auth=False)[0] == 401
    assert call(httpd, "GET", "/v1/drain", auth=False)[0] == 401
    assert not life.is_draining()


def test_post_starts_drain_once_and_get_polls_while_listener_is_open(bridge) -> None:
    _, life, httpd, held = bridge
    status, first = call(httpd, "POST", "/v1/drain")
    assert (status, first["draining"], first["started"]) == (200, True, True)
    status, again = call(httpd, "POST", "/v1/drain")  # exempt от барьера 503 и идемпотентен
    assert (status, again["started"]) == (200, False)
    status, polled = call(httpd, "GET", "/v1/drain")
    assert status == 200 and polled["drain_completed"] is False and polled["active"] == 1
    assert call(httpd, "POST", "/v1/chat/completions")[0] == 503
    held["n"] = 0
    assert life.drain_completed.wait(5)
    status, done = call(httpd, "GET", "/v1/drain")
    assert status == 200
    assert done["draining"] is True and done["state"] == "stopped"
    assert done["active"] == 0 and done["drain_completed"] is True
    h_status, health = call(httpd, "GET", "/health")
    assert h_status == 200 and health["draining"] is True and health["ok"] is False
    assert call(httpd, "POST", "/v1/chat/completions")[0] == 503


def test_graceful_close_listener_is_idempotent_and_refuses_new_connections(bridge) -> None:
    _, _, httpd, _ = bridge
    port = httpd.server_address[1]
    # Соединение принято ДО закрытия listener (keepalive HTTP/1.1) и должно пережить его.
    live = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    headers = {"Authorization": f"Bearer {KEY}"}
    live.request("GET", "/v1/drain", headers=headers)
    first = live.getresponse()
    assert first.status == 200
    first.read()
    httpd.graceful_close_listener()
    httpd.graceful_close_listener()
    assert httpd._listener_closed is True
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
        pass
    live.request("GET", "/v1/drain", headers=headers)
    second = live.getresponse()
    assert second.status == 200
    assert json.loads(second.read() or b"{}")["draining"] is False
    live.close()


def test_lifecycle_is_wired_to_config_and_pool_hook(bridge) -> None:
    module, life, _, _ = bridge
    assert life.config_path == module.DYNAMIC_CONFIG_PATH
    assert life.hooks.on_drain_start_fn == module._PERSISTENT_POOL.stop_replenish


def test_standby_prewarm_is_blocked_after_drain_start(monkeypatch: pytest.MonkeyPatch) -> None:
    from agy_runtime import persistent_standby_pool as sp

    manager = sp.AgyStandbyManager()
    monkeypatch.setattr(manager, "_policy", lambda cfg: (True, True, 1.0, 5, 1.0))
    started = Mock()
    monkeypatch.setattr(sp.threading, "Thread", started)
    manager.block_prewarm()
    manager.schedule_prewarm(Mock(), Mock(), Mock(), "/tmp", {}, Mock())
    started.assert_not_called()


def test_management_drain_keeps_listener_open_but_signal_drain_closes_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED", "true")
    cfg = tmp_path / "absent.json"
    for via_http in (True, False):
        life = SubbridgeLifecycle(hooks=SubbridgeHooks(active_procs_fn=lambda: 0), workspace=tmp_path, config_path=cfg)
        server = Mock()
        if via_http:
            assert drain_control.trigger(life, server) is True
            assert life.drain_completed.wait(5)
            assert server.graceful_close_listener.called is False
            server.shutdown.assert_not_called()
            life.handle_signal(signal.SIGTERM)
            life._watch(server)
        else:
            life.run_drain_once(server)
        assert server.graceful_close_listener.called is (not via_http)
        server.shutdown.assert_called_once()
        life.reset()


def test_post_returns_only_after_drain_is_entered(bridge) -> None:
    _, life, httpd, _ = bridge
    status, body = call(httpd, "POST", "/v1/drain")
    assert status == 200 and body["started"] is True
    assert body["state"] == "draining" and body["draining"] is True and body["drain_completed"] is False
    assert life.is_draining() is True and life.drain_entered.is_set()
    assert call(httpd, "POST", "/v1/chat/completions")[0] == 503  # барьер уже закрыт, без гонки


def test_post_payload_is_a_typed_contract(bridge) -> None:
    _, _, httpd, _ = bridge
    _, body = call(httpd, "POST", "/v1/drain")
    dto = drain_control.parse_drain_status(body)
    assert isinstance(dto, drain_control.DrainStatusDTO) and (dto.active, dto.state) == (1, "draining")
    assert set(body) == set(drain_control.DrainTriggerDTO.__dataclass_fields__)
    polled = drain_control.parse_drain_status(call(httpd, "GET", "/v1/drain")[1])
    assert (polled.state, polled.active, polled.drain_completed) == (dto.state, dto.active, dto.drain_completed)


@pytest.mark.parametrize("patch", [
    {"active": False}, {"active": None}, {"active": -1}, {"draining": 1}, {"state": ""},
    {"drain_completed": True},  # завершён, но active == 1
])
def test_parse_drain_status_is_strict(patch: dict[str, Any]) -> None:
    good = {"ok": True, "draining": True, "state": "draining", "active": 1, "active_http_turns": 0,
            "active_procs": 1, "drain_completed": False}
    assert drain_control.parse_drain_status(good).active == 1
    with pytest.raises(ValueError):
        drain_control.parse_drain_status(good | patch)
    with pytest.raises(ValueError):
        drain_control.parse_drain_status({k: v for k, v in good.items() if k != "active_procs"})
    with pytest.raises(ValueError):
        drain_control.parse_drain_status([])


def test_thread_start_failure_rolls_back_and_allows_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    life = SubbridgeLifecycle(hooks=SubbridgeHooks(active_procs_fn=lambda: 0), workspace=tmp_path)
    server, attempts = Mock(), {"n": 0}

    class FlakyThread(threading.Thread):
        def start(self) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("can't start new thread")
            super().start()

    # подменяем только модуль drain_control: глобальный `threading.Thread` сервера не затрагивается
    monkeypatch.setattr(drain_control, "threading", SimpleNamespace(Thread=FlakyThread, Event=threading.Event))
    with pytest.raises(RuntimeError, match="can't start"):
        drain_control.trigger(life, server)
    assert life.async_drain_started is False and life.keep_listener_open is False
    assert life.state == "READY" and not life.is_draining()
    payload = drain_control.management_payload(life, server, start=True)  # повтор успешен
    assert payload["started"] is True
    assert life.drain_completed.wait(5)
    life.reset()


def test_http_post_after_thread_start_failure_can_start_drain(bridge, monkeypatch: pytest.MonkeyPatch) -> None:
    _, life, httpd, _ = bridge
    attempts = {"n": 0}

    class FlakyThread(threading.Thread):
        def start(self) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(drain_control, "threading", SimpleNamespace(Thread=FlakyThread, Event=threading.Event))
    try:
        status, body = call(httpd, "POST", "/v1/drain")
    except (OSError, http.client.HTTPException, ValueError):
        status, body = 0, {}
    assert not (status == 200 and body.get("started") is True)
    assert life.async_drain_started is False and not life.is_draining()
    status, body = call(httpd, "POST", "/v1/drain")
    assert (status, body["started"], body["state"]) == (200, True, "draining")


def test_exact_path_exemption_during_drain(bridge) -> None:
    _, _, httpd, _ = bridge
    assert call(httpd, "POST", "/v1/drain")[0] == 200
    assert call(httpd, "POST", "/v1/drain")[0] == 200
    assert call(httpd, "POST", "/v1/drain?x=1")[0] == 200
    assert call(httpd, "GET", "/v1/drain?x=1")[0] == 200
    assert call(httpd, "POST", "/other/v1/drain")[0] == 503
    assert call(httpd, "POST", "/v1/messages/cancel")[0] != 503


def test_without_exact_paths_v1_drain_is_rejected_while_draining(tmp_path: Path) -> None:
    plain = SubbridgeLifecycle(hooks=SubbridgeHooks(active_procs_fn=lambda: 0), workspace=tmp_path)
    exempt = SubbridgeLifecycle(hooks=SubbridgeHooks(active_procs_fn=lambda: 0), workspace=tmp_path,
                                admission_exempt_exact_paths=("/v1/drain",))
    for life in (plain, exempt):
        assert life.admission_rejection("/v1/drain") is None  # без drain барьера нет
        life.handle_signal(15)
    assert plain.admission_rejection("/v1/drain")[0] == 503
    assert plain.admission_rejection("/v1/messages/cancel") is None
    assert exempt.admission_rejection("/v1/drain") is None
    assert exempt.admission_rejection("/v1/drain?x=1") is None
    assert exempt.admission_rejection("/other/v1/drain")[0] == 503
    assert exempt.admission_rejection("/v1/messages/cancel") is None


def test_serve_forever_pre_drain_stays_alive_until_sigterm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BRIDGE_KEY", KEY)
    monkeypatch.setenv("BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED", "true")
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location("agy_pre_drain_serve_under_test", REPO / "bridges" / "agy-bridge" / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    life = module._LIFECYCLE
    held = {"n": 1}
    monkeypatch.setattr(life, "active_procs", lambda: held["n"])

    class SpyServer(module.Server):
        shutdown_calls = 0

        def serve_forever(self, poll_interval: float = 0.01) -> None:
            super().serve_forever(poll_interval=poll_interval)

        def shutdown(self) -> None:
            self.shutdown_calls += 1
            super().shutdown()

    httpd = SpyServer(("127.0.0.1", 0), module.Handler)
    rc: list[int] = []
    thread = threading.Thread(target=lambda: rc.append(life.serve_forever(httpd, install_signals=False)), daemon=True)
    thread.start()
    try:
        status, started = call(httpd, "POST", "/v1/drain")
        assert (status, started["started"], started["draining"]) == (200, True, True)
        held["n"] = 0
        assert life.drain_completed.wait(5)
        status, done = call(httpd, "GET", "/v1/drain")
        assert status == 200 and done["drain_completed"] is True and done["draining"] is True
        assert done["state"] == "stopped" and done["active"] == 0
        assert call(httpd, "POST", "/v1/chat/completions")[0] == 503
        assert httpd.shutdown_calls == 0 and thread.is_alive()
        life.handle_signal(signal.SIGTERM)
        thread.join(5)
        assert not thread.is_alive() and rc == [0] and httpd.shutdown_calls == 1
    finally:
        held["n"] = 0
        if thread.is_alive():
            life.handle_signal(signal.SIGTERM)
            httpd.shutdown()
            thread.join(5)
        life.reset()
