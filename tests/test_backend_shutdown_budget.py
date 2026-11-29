from __future__ import annotations

import time

from core.backend_adapter import AdapterRegistry


class _Adapter:
    def __init__(self, backend_id: str, delay: float = 0.0, fail: bool = False) -> None:
        self.id = backend_id
        self.delay = delay
        self.fail = fail
        self.calls = 0

    def shutdown(self) -> None:
        self.calls += 1
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("shutdown failed")


def _registry(*adapters: _Adapter) -> AdapterRegistry:
    registry = AdapterRegistry()
    registry._adapters = {adapter.id: adapter for adapter in adapters}
    return registry


def test_shutdown_excludes_requested_adapter() -> None:
    droid = _Adapter("droid")
    muse = _Adapter("muse")
    registry = _registry(droid, muse)

    registry.shutdown(exclude=("droid",), total_timeout_s=0.5)

    assert droid.calls == 0
    assert muse.calls == 1


def test_shutdown_continues_after_adapter_failure() -> None:
    failed = _Adapter("failed", fail=True)
    healthy = _Adapter("healthy")
    registry = _registry(failed, healthy)

    registry.shutdown(total_timeout_s=0.5)

    assert failed.calls == 1
    assert healthy.calls == 1


def test_shutdown_respects_total_timeout() -> None:
    adapters = tuple(_Adapter(str(index), delay=1.0) for index in range(3))
    registry = _registry(*adapters)

    started = time.monotonic()
    registry.shutdown(total_timeout_s=0.3)
    elapsed = time.monotonic() - started

    assert elapsed < 0.6
    assert all(adapter.calls == 1 for adapter in adapters)


def test_budget_from_env_rejects_nonfinite(monkeypatch) -> None:
    from core import shutdown_budget

    for raw in ("inf", "-inf", "nan", "-1", "bad"):
        monkeypatch.setenv("BRIDGE_BACKEND_SHUTDOWN_BUDGET_S", raw)
        assert shutdown_budget._budget_from_env() == shutdown_budget._DEFAULT_BUDGET_S
