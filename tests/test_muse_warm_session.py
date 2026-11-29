"""Unit-тесты process group и os.killpg для _StdioMspTransport / MuseWarmStdioRegistry."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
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


def test_close_kills_grandchild_ignoring_sigterm_when_leader_exits_early(tmp_path):
    import os
    import signal
    import subprocess
    import sys
    import time

    from core.stdio_resident import muse_warm_client

    pid_file = tmp_path / "grandchild.pid"
    grandchild_code = (
        "import os, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "with open(sys.argv[1], 'w', encoding='ascii') as f:\n"
        "    f.write(str(os.getpid()))\n"
        "    f.flush()\n"
        "time.sleep(30)\n"
    )
    leader_code = (
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]])\n"
        "while not (os.path.exists(sys.argv[1]) and os.path.getsize(sys.argv[1]) > 0):\n"
        "    time.sleep(0.01)\n"
        "print('ready', flush=True)\n"
        "while True:\n"
        "    time.sleep(1)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", leader_code, str(pid_file), grandchild_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    pgid = os.getpgid(proc.pid)
    transport_cls = next(
        candidate
        for candidate in vars(muse_warm_client).values()
        if isinstance(candidate, type)
        and candidate.__module__ == muse_warm_client.__name__
        and callable(getattr(candidate, "close", None))
    )
    transport = transport_cls.__new__(transport_cls)
    transport._proc = proc
    transport._timeout_s = 2.0
    try:
        assert proc.stdout.readline() == "ready\n"
        grandchild_pid = int(pid_file.read_text(encoding="ascii"))
        transport.close()
        assert transport._proc.poll() is not None
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() >= deadline:
                raise AssertionError("grandchild process is still alive")
            time.sleep(0.01)
    finally:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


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


def test_close_kills_grandchild_ignoring_sigterm_when_leader_already_dead(tmp_path: Path) -> None:
    pid_file = tmp_path / "gc.pid"
    gc_code = (
        "import os, pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "p = pathlib.Path(sys.argv[1]); tmp = p.with_suffix('.tmp'); "
        "tmp.write_text(str(os.getpid()), encoding='utf-8'); os.replace(tmp, p); time.sleep(30)"
    )
    leader_code = (
        "import pathlib, subprocess, sys, time\np = pathlib.Path(sys.argv[1])\n"
        f"subprocess.Popen([sys.executable, '-c', {gc_code!r}, sys.argv[1]])\ndl = time.monotonic() + 5.0\n"
        "while time.monotonic() < dl and (not p.exists() or not p.read_text(encoding='utf-8').strip()): "
        "time.sleep(0.01)\nsys.exit(0)"
    )
    transport = _StdioMspTransport([sys.executable, "-c", leader_code, str(pid_file)], lambda _m, _p: False, 2.0)
    pgid, gc_pid = transport._pgid, None
    try:
        assert pgid is not None
        assert transport._proc.wait(timeout=5.0) == 0
        assert transport._proc.poll() == 0
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(gc_pid, 0)
        assert os.getpgid(gc_pid) == pgid
        transport.close()
        with pytest.raises(ProcessLookupError):
            os.kill(gc_pid, 0)
        with pytest.raises(ProcessLookupError):
            os.killpg(pgid, 0)
        assert transport._closed is True
        transport.close()
        assert transport._closed is True
    finally:
        for kill_fn, target in ((os.kill, gc_pid), (os.killpg, pgid)):
            if target is not None:
                try:
                    kill_fn(target, signal.SIGKILL)
                except OSError:
                    pass
        for pipe in (transport._proc.stdin, transport._proc.stdout):
            if pipe is not None:
                pipe.close()


def test_close_sets_closed_idempotent_when_group_survives_sigkill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _StdioMspTransport.__new__(_StdioMspTransport)
    transport._closed = False
    transport._timeout_s = 0.05
    transport._pgid = 42424
    calls: list[int] = []
    proc = _make_mock_proc(pid=42424)
    proc.poll.return_value = 0
    transport._proc = proc
    monkeypatch.setattr(transport, "_pid_present", lambda _p: False)
    monkeypatch.setattr(transport, "_group_alive", lambda _p: True)
    monkeypatch.setattr(transport, "_wait_group_exit", lambda _p, _t: False)
    monkeypatch.setattr(transport, "_signal_group", lambda _p, sig, _fb: calls.append(int(sig)))
    transport.close()
    transport.close()
    assert transport._closed is True
    assert calls == [int(signal.SIGTERM), int(signal.SIGKILL)]


def test_close_skips_killpg_when_leader_reaped_and_pid_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _StdioMspTransport.__new__(_StdioMspTransport)
    transport._closed = False
    transport._pgid = os.getpid()
    proc = _make_mock_proc(pid=transport._pgid)
    proc.poll.return_value = 0
    transport._proc = proc
    transport._timeout_s = 0.05
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))
    transport.close()
    assert transport._closed is True
    assert killpg_calls == []
