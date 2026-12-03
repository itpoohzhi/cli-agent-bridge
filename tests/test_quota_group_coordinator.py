"""Координатор quota_group: исключение между процессами, fail-open, wiring адаптера."""
from __future__ import annotations

import multiprocessing
import os
import time
from pathlib import Path

import pytest

from adapters.passthrough_adapter import PassthroughAdapter
from core.quota_group_coordinator import QuotaGroupCoordinator

GROUP = "grp-test"


def _coord(tmp_path: Path) -> QuotaGroupCoordinator:
    return QuotaGroupCoordinator(str(tmp_path / "q"), poll_s=0.01)


def _hold_worker(base: str, ready, release) -> None:  # type: ignore[no-untyped-def]
    lease = QuotaGroupCoordinator(base, poll_s=0.01).acquire(GROUP, 1, 5.0)
    ready.set()
    if lease is None:
        raise SystemExit(3)
    release.wait(15)
    lease.release()


def _serial_worker(base: str, log: str) -> None:
    with QuotaGroupCoordinator(base, poll_s=0.01).hold(GROUP, 1, 30.0) as lease:
        if lease is None:
            raise SystemExit(3)
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, f"in {os.getpid()}\n".encode())
            time.sleep(0.05)
            os.write(fd, f"out {os.getpid()}\n".encode())
        finally:
            os.close(fd)


def test_slot_exclusion_in_process_and_release(tmp_path: Path) -> None:
    c = _coord(tmp_path)
    first = c.acquire(GROUP, 1, 0)
    assert first is not None
    assert c.acquire(GROUP, 1, 0.1) is None
    first.release()
    first.release()  # идемпотентно
    second = c.acquire(GROUP, 1, 0)
    assert second is not None
    second.release()


def test_multiple_slots_and_pid_diagnostics_no_unlink(tmp_path: Path) -> None:
    c = _coord(tmp_path)
    a, b = c.acquire(GROUP, 2, 0), c.acquire(GROUP, 2, 0)
    assert a is not None and b is not None and a.slot != b.slot
    assert c.acquire(GROUP, 2, 0) is None
    assert Path(a.path).read_text().strip() == str(os.getpid())
    a.release()
    b.release()
    assert Path(a.path).exists() and Path(b.path).exists()
    assert (Path(c.base_dir).stat().st_mode & 0o777) == 0o700


def test_multiprocess_exclusion_and_handoff(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("fork")
    c = _coord(tmp_path)
    ready, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold_worker, args=(c.base_dir, ready, release))
    proc.start()
    try:
        assert ready.wait(10)
        assert c.acquire(GROUP, 1, 0.2) is None  # слот удерживает другой процесс
    finally:
        release.set()
        proc.join(10)
    assert proc.exitcode == 0
    lease = c.acquire(GROUP, 1, 2.0)
    assert lease is not None
    lease.release()


def test_multiprocess_critical_sections_never_overlap(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("fork")
    c = _coord(tmp_path)
    log = tmp_path / "log.txt"
    procs = [ctx.Process(target=_serial_worker, args=(c.base_dir, str(log))) for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
    assert [p.exitcode for p in procs] == [0] * 4
    lines = log.read_text().split("\n")[:-1]
    assert len(lines) == 8
    for i in range(0, 8, 2):
        kind_in, pid_in = lines[i].split()
        kind_out, pid_out = lines[i + 1].split()
        assert (kind_in, kind_out) == ("in", "out") and pid_in == pid_out


def test_timeout_is_bounded_and_fail_open(tmp_path: Path) -> None:
    c = _coord(tmp_path)
    holder = c.acquire(GROUP, 1, 0)
    assert holder is not None
    t0 = time.monotonic()
    with c.hold(GROUP, 1, 0.3) as lease:
        assert lease is None  # запрос продолжается без lease
    assert 0.25 <= time.monotonic() - t0 < 3.0
    holder.release()


def test_insecure_dir_fails_open(tmp_path: Path) -> None:
    base = tmp_path / "open"
    base.mkdir()
    os.chmod(base, 0o755)
    assert QuotaGroupCoordinator(str(base)).acquire(GROUP, 1, 0) is None


def test_symlinked_slot_is_rejected_fail_open(tmp_path: Path) -> None:
    c = _coord(tmp_path)
    ok = c.acquire("other", 1, 0)  # создаёт каталог
    assert ok is not None
    ok.release()
    target = tmp_path / "victim"
    target.write_text("keep")
    os.symlink(target, c.slot_path(GROUP, 0))
    assert c.acquire(GROUP, 1, 0) is None
    assert target.read_text() == "keep"


@pytest.mark.skipif(
    not (hasattr(os, "fork") and hasattr(os, "register_at_fork")),
    reason="requires os.fork and os.register_at_fork",
)
def test_fork_without_exec_child_releases_inherited_fd_parent_lease_unaffected(tmp_path: Path) -> None:
    c = QuotaGroupCoordinator(str(tmp_path / "q"))
    lease = c.acquire(GROUP, 1, 0)
    assert lease is not None
    inherited_fd = lease._fd
    assert inherited_fd >= 0
    from_child_r, from_child_w = os.pipe()
    to_child_r, to_child_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            fd_closed = False
            try:
                os.fstat(inherited_fd)
            except OSError:
                fd_closed = True
            code = 0 if (lease._fd == -1 and fd_closed) else 2
            os.write(from_child_w, bytes([code]))
            os.read(to_child_r, 1)  # потомок жив (без exec), пока родитель не отпустит
        finally:
            os._exit(code)
    try:
        assert os.read(from_child_r, 1) == b"\x00"  # в потомке fd закрыт, lease освобождён
        # Потомок ещё жив: родительский lease цел, слот по-прежнему занят.
        assert lease._fd == inherited_fd
        os.fstat(inherited_fd)
        assert c.acquire(GROUP, 1, 0) is None
        os.write(to_child_w, b"x")
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    finally:
        for fd in (from_child_r, from_child_w, to_child_r, to_child_w):
            try:
                os.close(fd)
            except OSError:
                pass
    lease.release()
    again = c.acquire(GROUP, 1, 0)
    assert again is not None
    again.release()


def _adapter(tmp_path: Path, **extra: object) -> PassthroughAdapter:
    cfg = {"base_url": "http://127.0.0.1:10830/x/v1", **extra}
    return PassthroughAdapter("b1", cfg, lambda: {})


def test_adapter_without_group_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_QUOTA_GROUP_DIR", str(tmp_path / "q"))
    with _adapter(tmp_path)._quota_lease() as lease:
        assert lease is None
    assert not (tmp_path / "q").exists()


def test_adapter_group_leases_and_fails_open_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_QUOTA_GROUP_DIR", str(tmp_path / "q"))
    monkeypatch.setenv("BRIDGE_QUOTA_GROUP_WAIT_S", "0.2")
    adapter = _adapter(tmp_path, quota_group=GROUP, quota_group_slots=1)
    with adapter._quota_lease() as first:
        assert first is not None
        with adapter._quota_lease() as second:
            assert second is None  # слот занят: fail-open, не исключение
    with adapter._quota_lease() as again:
        assert again is not None


def test_adapter_kill_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_QUOTA_GROUP_DIR", str(tmp_path / "q"))
    monkeypatch.setenv("BRIDGE_QUOTA_GROUP_COORDINATOR", "0")
    with _adapter(tmp_path, quota_group=GROUP)._quota_lease() as lease:
        assert lease is None
    assert not (tmp_path / "q").exists()
