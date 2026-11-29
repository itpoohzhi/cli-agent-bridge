"""Shutdown моста останавливает codex_standby_pool (WA-03)."""
from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from core.stdio_resident import codex_standby_adapter as standby  # noqa: E402


def _install_backends(monkeypatch: pytest.MonkeyPatch, log: list[str], *, fail: bool) -> None:
    def _shutdown(*_a: object, **_k: object) -> None:
        log.append("backends")
        if fail:
            raise RuntimeError("backends boom")

    monkeypatch.setattr(server, "BACKENDS", SimpleNamespace(shutdown=_shutdown))


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    log: list[str] = []

    def _no_exit(*_a: object, **_k: object) -> None:
        raise SystemExit(0)

    monkeypatch.setattr(server, "shutdown_all", lambda *a, **k: log.append("shutdown_all") or 0)
    monkeypatch.setattr(server, "_sweep_workspace", lambda *a, **k: None)
    monkeypatch.setattr(
        server,
        "TURN_MANAGER",
        SimpleNamespace(kill_all_active=lambda: log.append("kill_active")),
    )
    monkeypatch.setattr(server.os, "_exit", _no_exit)
    monkeypatch.setattr(standby, "shutdown_codex_standby_pool", lambda: log.append("standby"))
    return log


def test_kill_all_shuts_down_standby_after_backends(
    monkeypatch: pytest.MonkeyPatch, calls: list[str]
) -> None:
    _install_backends(monkeypatch, calls, fail=False)
    with contextlib.suppress(SystemExit):
        server._kill_all()
    assert calls.index("shutdown_all") < calls.index("backends") < calls.index("standby")


def test_kill_all_shuts_down_standby_when_backends_raise(
    monkeypatch: pytest.MonkeyPatch, calls: list[str]
) -> None:
    _install_backends(monkeypatch, calls, fail=True)
    with contextlib.suppress(BaseException):
        server._kill_all()
    assert "backends" in calls
    assert "standby" in calls


def test_force_kill_on_drain_shuts_down_standby_in_order(
    monkeypatch: pytest.MonkeyPatch, calls: list[str]
) -> None:
    _install_backends(monkeypatch, calls, fail=False)
    server._force_kill_all_on_drain()
    assert calls == ["kill_active", "shutdown_all", "backends", "standby"]


def test_force_kill_on_drain_shuts_down_standby_when_backends_raise(
    monkeypatch: pytest.MonkeyPatch, calls: list[str]
) -> None:
    _install_backends(monkeypatch, calls, fail=True)
    with pytest.raises(RuntimeError, match="backends boom"):
        server._force_kill_all_on_drain()
    assert calls[-1] == "standby"


def test_standby_helper_swallows_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> None:
        raise RuntimeError("standby boom")

    monkeypatch.setattr(standby, "shutdown_codex_standby_pool", _boom)
    server._shutdown_codex_standby()


def test_force_kill_on_drain_survives_standby_error(
    monkeypatch: pytest.MonkeyPatch, calls: list[str]
) -> None:
    def _boom() -> None:
        calls.append("standby")
        raise RuntimeError("standby boom")

    monkeypatch.setattr(standby, "shutdown_codex_standby_pool", _boom)
    _install_backends(monkeypatch, calls, fail=False)
    server._force_kill_all_on_drain()
    assert calls[-1] == "standby"
