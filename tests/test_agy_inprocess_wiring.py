"""Фаза 4 single-bridge: wiring in-process AGY-адаптера в EngineRuntime.start (симметрично zen)."""
from __future__ import annotations

import pytest

from core.adapter_hooks import StartupResult
from core.backend_adapter import (
    AdapterRegistry, BackendAdapter, Qualification, StreamSink, TurnContext, TurnResult,
)
from core.engine_runtime import EngineRuntime


class _FakeInProcessAdapter(BackendAdapter):
    kind = "agy"
    adapter_api = 2

    def __init__(self, backend_id: str = "agy", *, ok: bool = True, raises: bool = False) -> None:
        super().__init__(backend_id, {}, None, None)
        self.started = False
        self.startup_calls = 0
        self.shut_down = False
        self._ok = ok
        self._raises = raises

    def startup(self) -> StartupResult:
        self.started = True
        self.startup_calls += 1
        if self._raises:
            raise RuntimeError("startup_boom")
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
    adapter = _FakeInProcessAdapter("agy")
    runtime = _runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, lambda: adapter)
    runtime.start()
    assert adapter.started is True
    assert runtime.registry.get("agy") is adapter
    assert runtime.agy_adapter is adapter
    assert runtime.zen_adapter is None


def test_start_is_noop_for_single_adapter_profile() -> None:
    adapter = _FakeInProcessAdapter("agy")
    runtime = EngineRuntime.for_single_adapter(adapter, git_head_sha="x", boot_ts="0")
    runtime.start()
    assert runtime.agy_adapter is None


def test_start_assigns_both_fields_when_both_enabled() -> None:
    agy = _FakeInProcessAdapter("agy")
    zen = _FakeInProcessAdapter("opencode-zen")
    runtime = EngineRuntime.for_hub(
        AdapterRegistry(), type("B", (), {"git_head_sha": "x", "boot_ts": "0"})(),
        env={"BRIDGE_AGY_IN_PROCESS_ENABLED": "true", "BRIDGE_ZEN_IN_PROCESS_ENABLED": "true"},
        agy_factory=lambda: agy, zen_factory=lambda: zen,
    )
    runtime.start()
    assert runtime.agy_adapter is agy
    assert runtime.zen_adapter is zen
    assert runtime.registry.get("agy") is agy
    assert runtime.registry.get("opencode-zen") is zen


def test_start_skips_agy_adapter_when_disabled() -> None:
    adapter = _FakeInProcessAdapter("agy")
    runtime = _runtime({}, lambda: adapter)
    runtime.start()
    assert adapter.started is False
    assert runtime.registry.get("agy") is None


def test_start_failure_shuts_down_and_reraises() -> None:
    adapter = _FakeInProcessAdapter("agy", ok=False)
    runtime = _runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, lambda: adapter)
    with pytest.raises(RuntimeError, match="namespace_locked"):
        runtime.start()
    assert adapter.shut_down is True
    assert runtime.registry.get("agy") is None


def test_start_is_idempotent_for_agy() -> None:
    adapter = _FakeInProcessAdapter("agy")
    runtime = _runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, lambda: adapter)
    runtime.start()
    runtime.start()
    assert runtime.registry.get("agy") is adapter
    assert adapter.startup_calls == 1


def test_zen_startup_failure_rolls_back_started_agy() -> None:
    agy = _FakeInProcessAdapter("agy")
    zen = _FakeInProcessAdapter("opencode-zen", ok=False)
    runtime = EngineRuntime.for_hub(
        AdapterRegistry(), type("B", (), {"git_head_sha": "x", "boot_ts": "0"})(),
        env={"BRIDGE_AGY_IN_PROCESS_ENABLED": "true", "BRIDGE_ZEN_IN_PROCESS_ENABLED": "true"},
        agy_factory=lambda: agy, zen_factory=lambda: zen,
    )
    with pytest.raises(RuntimeError, match="namespace_locked"):
        runtime.start()
    assert agy.shut_down is True
    assert runtime.agy_adapter is None
    assert runtime.registry.get("agy") is None
    assert runtime.registry.get("opencode-zen") is None


def test_register_failure_shuts_down_and_reraises() -> None:
    class _RefusingRegistry(AdapterRegistry):
        def register(self, adapter: object) -> None:
            raise ValueError("duplicate_backend_id:agy")

    adapter = _FakeInProcessAdapter("agy")
    runtime = EngineRuntime.for_hub(
        _RefusingRegistry(), type("B", (), {"git_head_sha": "x", "boot_ts": "0"})(),
        env={"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, agy_factory=lambda: adapter,
    )
    with pytest.raises(ValueError, match="duplicate_backend_id"):
        runtime.start()
    assert adapter.shut_down is True
    assert runtime.agy_adapter is None


def test_startup_exception_shuts_down_and_reraises() -> None:
    adapter = _FakeInProcessAdapter("agy", raises=True)
    runtime = _runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, lambda: adapter)
    with pytest.raises(RuntimeError, match="startup_boom"):
        runtime.start()
    assert adapter.shut_down is True
    assert runtime.agy_adapter is None
    assert runtime.registry.get("agy") is None


def test_partial_register_failure_deregisters_and_retry_succeeds() -> None:
    agy = _FakeInProcessAdapter("agy")
    zen = _FakeInProcessAdapter("opencode-zen")
    registry = AdapterRegistry()
    registry.register(_FakeInProcessAdapter("opencode-zen"))
    runtime = EngineRuntime.for_hub(
        registry, type("B", (), {"git_head_sha": "x", "boot_ts": "0"})(),
        env={"BRIDGE_AGY_IN_PROCESS_ENABLED": "true", "BRIDGE_ZEN_IN_PROCESS_ENABLED": "true"},
        agy_factory=lambda: agy, zen_factory=lambda: zen,
    )
    with pytest.raises(ValueError, match="duplicate_backend_id"):
        runtime.start()
    assert agy.shut_down is True
    assert runtime.registry.get("agy") is None
    assert runtime.agy_adapter is None
    registry.unregister("opencode-zen")
    runtime.start()
    assert runtime.registry.get("agy") is agy
    assert runtime.agy_adapter is agy


def test_start_adopts_fleet_registered_agy_adapter() -> None:
    """Флот уже зарегистрировал бэкенд 'agy' (kind: agy): второй экземпляр не создаётся.

    Живой дефект 37236fb3: resolve создавал дефолтный AgyAdapter() при зарегистрированном
    fleet-экземпляре -> duplicate_backend_id:agy -> отказ загрузки хаба (crash-loop).
    """
    fleet_adapter = _FakeInProcessAdapter("agy")
    registry = AdapterRegistry()
    registry.register(fleet_adapter)
    factory_calls: list[int] = []

    def factory() -> BackendAdapter:
        factory_calls.append(1)
        return _FakeInProcessAdapter("agy")

    runtime = EngineRuntime.for_hub(
        registry, type("B", (), {"git_head_sha": "x", "boot_ts": "0"})(),
        env={"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}, agy_factory=factory,
    )
    runtime.start()
    assert factory_calls == []
    assert fleet_adapter.started is True
    assert registry.get("agy") is fleet_adapter
    assert runtime.agy_adapter is fleet_adapter
