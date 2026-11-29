"""Unit-тесты atexit-регистрации и идемпотентного shutdown Codex standby pool (без живого `codex`)."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from core.stdio_resident import codex_standby_adapter as mod


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_pool", None)
    monkeypatch.setattr(mod, "_atexit_registered", False)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
    register = MagicMock()
    pool_cls = MagicMock(side_effect=lambda *_a, **_k: MagicMock(name="pool"))
    monkeypatch.setattr(mod.atexit, "register", register)
    monkeypatch.setattr(mod, "DemandStandbyPool", pool_cls)
    monkeypatch.setattr(mod, "CodexStandbyAdapter", MagicMock())
    return {"register": register, "pool_cls": pool_cls}


def test_pool_creation_registers_atexit_shutdown(fakes: dict[str, MagicMock]) -> None:
    pool = mod.get_codex_standby_pool()
    assert pool is not None
    fakes["register"].assert_called_once_with(mod.shutdown_codex_standby_pool)


def test_repeated_get_returns_same_pool_and_registers_once(fakes: dict[str, MagicMock]) -> None:
    first = mod.get_codex_standby_pool()
    second = mod.get_codex_standby_pool()
    assert first is second
    assert fakes["pool_cls"].call_count == 1
    assert fakes["register"].call_count == 1


def test_recreation_after_shutdown_does_not_register_again(fakes: dict[str, MagicMock]) -> None:
    first = mod.get_codex_standby_pool()
    mod.shutdown_codex_standby_pool()
    second = mod.get_codex_standby_pool()
    assert second is not first
    assert fakes["register"].call_count == 1


def test_shutdown_calls_drain_and_shutdown_and_clears_singleton() -> None:
    pool = MagicMock()
    mod.set_codex_standby_pool(pool)
    mod.shutdown_codex_standby_pool()
    pool.drain_and_shutdown.assert_called_once_with()
    assert mod._pool is None


def test_shutdown_is_idempotent_on_repeated_call() -> None:
    pool = MagicMock()
    mod.set_codex_standby_pool(pool)
    mod.shutdown_codex_standby_pool()
    mod.shutdown_codex_standby_pool()
    assert pool.drain_and_shutdown.call_count == 1


def test_shutdown_without_pool_is_noop() -> None:
    mod.shutdown_codex_standby_pool()
    assert mod._pool is None


def test_shutdown_swallows_drain_errors() -> None:
    pool = MagicMock()
    pool.drain_and_shutdown.side_effect = RuntimeError("boom")
    mod.set_codex_standby_pool(pool)
    mod.shutdown_codex_standby_pool()
    pool.drain_and_shutdown.assert_called_once_with()
    assert mod._pool is None
