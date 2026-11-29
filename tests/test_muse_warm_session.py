"""Unit-тесты process group и os.killpg для _StdioMspTransport / MuseWarmStdioRegistry."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Any
from unittest.mock import MagicMock

import pytest

from core.stdio_resident.muse_warm_client import (
    MuseWarmStdioRegistry,
    _StdioMspTransport,
)


def _make_mock_proc(pid: Any = 424242, wait_side_effect: Any = None) -> MagicMock:
    proc = MagicMock()
    proc.pid = pid
    proc.stdin = None
    proc.stdout = None
    proc.poll.return_value = None
    if wait_side_effect is not None:
        proc.wait.side_effect = wait_side_effect
    else:
        proc.wait.return_value = 0
    return proc


def test_popen_spawned_with_start_new_session(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    proc = _make_mock_proc(pid=11111)

    def fake_popen(argv: list[str], **kwargs: Any) -> MagicMock:
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    _StdioMspTransport(["/opt/muse-cli.sh", "serve"], lambda _m, _p: False, 5.0)

    assert captured["argv"] == ["/opt/muse-cli.sh", "serve"]
    assert captured["kwargs"]["start_new_session"] is True


def test_close_calls_killpg_sigterm_then_sigkill_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = _make_mock_proc(
        pid=424242,
        wait_side_effect=[subprocess.TimeoutExpired("muse", 0.5), 0],
    )
    killpg_calls: list[tuple[int, int]] = []

    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: proc)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))

    transport = _StdioMspTransport(["/opt/muse-cli.sh", "serve"], lambda _m, _p: False, 0.5)
    transport.close()

    assert killpg_calls == [(424242, signal.SIGTERM), (424242, signal.SIGKILL)]
    proc.terminate.assert_not_called()
    proc.kill.assert_not_called()


def test_close_ignores_process_lookup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _make_mock_proc(pid=555555)

    def raise_lookup(_pgid: int, _sig: int) -> None:
        raise ProcessLookupError("no such process group")

    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: proc)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "killpg", raise_lookup)

    transport = _StdioMspTransport(["/opt/muse-cli.sh", "serve"], lambda _m, _p: False, 0.5)
    transport.close()

    proc.terminate.assert_called_once()


def test_close_fallback_when_pgid_missing_with_wrapper_mock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = _make_mock_proc(
        pid=None,
        wait_side_effect=[subprocess.TimeoutExpired("muse", 0.2), 0],
    )
    killpg_calls: list[tuple[int, int]] = []

    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: proc)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))

    registry = MuseWarmStdioRegistry(wrapper_path="/tmp/missing-wrapper.sh")
    transport = _StdioMspTransport(
        ["/tmp/missing-wrapper.sh", "serve"],
        registry.handle_notification,
        0.2,
    )
    transport.close()

    assert killpg_calls == []
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()


def test_real_child_process_group_terminated_completely() -> None:
    child_code = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "sys.stdout.write('ready\\n'); sys.stdout.flush(); "
        "time.sleep(30)"
    )
    transport = _StdioMspTransport(
        [sys.executable, "-c", child_code],
        lambda _m, _p: False,
        2.0,
    )
    pgid: int | None = None
    try:
        assert transport._proc.stdout is not None
        ready = transport._proc.stdout.readline()
        assert ready == b"ready\n"
        pgid = os.getpgid(transport._proc.pid)
        assert pgid == transport._proc.pid
        assert pgid != os.getpgrp()
        os.killpg(pgid, 0)

        transport.close()

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        with pytest.raises(ProcessLookupError):
            os.killpg(pgid, 0)
    finally:
        transport.close()
        for pipe in (transport._proc.stdin, transport._proc.stdout):
            if pipe is not None:
                pipe.close()
