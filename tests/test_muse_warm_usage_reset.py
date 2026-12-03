"""Сброс usage в warm-клиенте Muse и отсутствие модели по умолчанию (AD-001/REQ-P2-001)."""
from __future__ import annotations

from typing import Any

from core.stdio_resident.muse_warm_client import MuseWarmStdioRegistry


class FakeTransport:
    """Фейковый MSP-пир: пишет вызовы и снимок usage реестра на момент запроса."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.registry: MuseWarmStdioRegistry | None = None
        self.usage_at: dict[str, dict[str, Any]] = {}
        self.late_usage: dict[str, Any] | None = None

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((method, dict(params or {})))
        if self.registry is not None:
            self.usage_at[method] = self.registry.last_usage()
            if method == "session/leave" and self.late_usage is not None:
                self.registry.handle_notification("usage/changed", self.late_usage)
        return {"ok": True}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.calls.append((method, dict(params or {})))

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]

    def params_of(self, method: str) -> dict[str, Any]:
        return next(params for name, params in self.calls if name == method)


def _make() -> tuple[MuseWarmStdioRegistry, FakeTransport]:
    peer = FakeTransport()
    registry = MuseWarmStdioRegistry(transport_factory=lambda: peer)
    peer.registry = registry
    return registry, peer


def test_stale_usage_not_visible_after_run_turn() -> None:
    registry, peer = _make()
    registry.acquire_session("s1", model_id="m1")
    registry.handle_notification("usage/changed", {"tokens": 99})
    assert registry.last_usage() == {"tokens": 99}
    registry.run_turn("s1", "hi")
    assert peer.usage_at["turn/start"] == {}
    assert registry.last_usage() == {}


def test_usage_arriving_after_turn_start_is_kept() -> None:
    registry, _ = _make()
    registry.acquire_session("s1", model_id="m1")
    registry.run_turn("s1", "hi")
    registry.handle_notification("usage/changed", {"tokens": 7})
    assert registry.last_usage() == {"tokens": 7}


def test_late_usage_during_leave_is_readable() -> None:
    registry, peer = _make()
    registry.acquire_session("s1", model_id="m1")
    registry.handle_notification("usage/changed", {"tokens": 1})
    peer.late_usage = {"tokens": 5}
    registry.leave_session("s1")
    assert peer.usage_at["session/leave"] == {}
    assert registry.last_usage() == {"tokens": 5}
    assert registry.active_sessions() == ()


def test_late_usage_after_leave_is_readable() -> None:
    registry, _ = _make()
    registry.acquire_session("s1", model_id="m1")
    registry.leave_session("s1")
    registry.handle_notification("usage/changed", {"tokens": 3})
    assert registry.last_usage() == {"tokens": 3}


def test_unknown_session_leave_preserves_usage() -> None:
    registry, peer = _make()
    registry.handle_notification("usage/changed", {"tokens": 42})
    assert registry.leave_session("missing") == {}
    assert registry.last_usage() == {"tokens": 42}
    assert "session/leave" not in peer.methods()


def test_no_model_id_key_when_none() -> None:
    registry, peer = _make()
    registry.acquire_session("s1")
    params = peer.params_of("session/start")
    assert "modelId" not in params
    assert params["sessionId"] == "s1"
    assert params["config"] == {"developerPrompt": None}


def test_model_id_included_when_given() -> None:
    registry, peer = _make()
    registry.acquire_session("s1", model_id="custom-model")
    assert peer.params_of("session/start")["modelId"] == "custom-model"
