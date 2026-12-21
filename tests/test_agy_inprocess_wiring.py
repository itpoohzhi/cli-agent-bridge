"""Фаза 4 single-bridge: wiring in-process AGY-адаптера в EngineRuntime.start (симметрично zen)."""
from __future__ import annotations

import pytest

from core.adapter_hooks import StartupResult
from core.backend_adapter import (
    AdapterRegistry, BackendAdapter, Qualification, StreamSink, TurnContext, TurnResult,
)
from core.engine_runtime import EngineRuntime


class _FakeAgyAdapter(BackendAdapter):
    kind = "agy"
    adapter_api = 2

    def __init__(self, *, ok: bool = True) -> None:
        super().__init__("agy", {}, None, None)
        self.started = False
        self.shut_down = False
        self._ok = ok

    def startup(self) -> StartupResult:
        self.started = True
        return StartupResult(ok=self._ok, reason="" if self._ok else "namespace_locked")

    def shutdown(self) -> None:
        self.shut_down = True

    def get_models(self) -> list[object]:
        return []

    def qualify(self) -> Qualification:
        return Qualification(True, "")

    def spawn_session(self, ctx: TurnContext) -> object:
        return "sid"

    def close_session(self, sid: object) -> None:
        return None

    def execute_turn(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        raise NotImplementedError

    def is_healthy(self) -> bool:
        return self.started


def _runtime(env: dict[str, str], factory) -> EngineRuntime:
    registry = AdapterRegistry()
    return EngineRuntime.for_hub(
        registry, type("B", (), {"git_head_sha": "x", "boot_ts": "0"})(),
        env=env, agy_factory=factory,
    )


def test_start_registers_started_agy_adapter_when_enabled() -> None:
    adapter = _FakeAgyAdapter()
    runtime = _runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, lambda: adapter)
    runtime.start()
    assert adapter.started is True
    assert runtime.registry.get("agy") is adapter


def test_start_skips_agy_adapter_when_disabled() -> None:
    adapter = _FakeAgyAdapter()
    runtime = _runtime({}, lambda: adapter)
    runtime.start()
    assert adapter.started is False
    assert runtime.registry.get("agy") is None


def test_start_failure_shuts_down_and_reraises() -> None:
    adapter = _FakeAgyAdapter(ok=False)
    runtime = _runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, lambda: adapter)
    with pytest.raises(RuntimeError, match="namespace_locked"):
        runtime.start()
    assert adapter.shut_down is True
    assert runtime.registry.get("agy") is None


def test_start_is_idempotent_for_agy() -> None:
    adapter = _FakeAgyAdapter()
    runtime = _runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, lambda: adapter)
    runtime.start()
    runtime.start()
    assert runtime.registry.get("agy") is adapter
