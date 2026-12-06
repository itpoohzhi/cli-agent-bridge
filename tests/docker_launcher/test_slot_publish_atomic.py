"""RED tests for REQ-AGY-003: agy_docker/slot_publish.py atomic publisher."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PUBLISH_SCRIPT = (
    REPO_ROOT / "bridges/agy-bridge/docker_launcher/agy_docker/slot_publish.py"
)


def _make_isolated_env(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path.resolve() / "iso"
    state_dir, work_dir = root / "state", root / "work"
    state_dir.mkdir(parents=True, mode=0o700)
    work_dir.mkdir(parents=True, mode=0o700)
    for d in (root, state_dir, work_dir):
        os.chmod(d, 0o700)
    return state_dir, work_dir


def _write_json_0600(path: Path, obj: dict[str, str]) -> bytes:
    raw = json.dumps(obj).encode("utf-8")
    path.write_bytes(raw)
    os.chmod(path, 0o600)
    return raw


def _run_publish(
    state_dir: Path, args: list[str], extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR"] = str(state_dir)
    if extra_env:
        env.update(extra_env)
    cmd = [sys.executable, "-I", str(PUBLISH_SCRIPT), *args]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)


def _writer_worker(
    state_dir_str: str,
    work_dir_str: str,
    dst_str: str,
    wid: int,
    err_q: multiprocessing.Queue,
) -> None:
    state_dir = Path(state_dir_str)
    src = Path(work_dir_str) / f"writer_{wid}.json"
    for idx in range(5):
        _write_json_0600(src, {"synthetic": f"W-{wid}-ITER-{idx}"})
        proc = _run_publish(
            state_dir, ["--src", str(src), "--dst", dst_str, "--kind", "token"]
        )
        if proc.returncode != 0:
            err_q.put((wid, idx, proc.returncode, proc.stderr))
            return


def _reader_worker(
    dst_str: str, stop_evt: multiprocessing.Event, stats_q: multiprocessing.Queue
) -> None:
    dst = Path(dst_str)
    reads = 0
    errors: list[str] = []
    while not stop_evt.is_set() or reads == 0:
        if not dst.exists():
            continue
        try:
            mode = stat.S_IMODE(dst.stat().st_mode)
            data = json.loads(dst.read_text(encoding="utf-8"))
            if mode != 0o600 or not isinstance(data, dict):
                errors.append(f"bad mode={oct(mode)} data={type(data)}")
            else:
                reads += 1
        except Exception as exc:
            errors.append(repr(exc))
    stats_q.put((reads, errors))


def _lock_holder_worker(
    lock_path_str: str,
    ready_evt: multiprocessing.Event,
    release_evt: multiprocessing.Event,
) -> None:
    fd = os.open(lock_path_str, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_evt.set()
        release_evt.wait(timeout=10.0)
    finally:
        os.close(fd)


@pytest.mark.parametrize("kind", ["token", "settings"])
def test_atomic_publish_happy_path(tmp_path: Path, kind: str) -> None:
    state_dir, work_dir = _make_isolated_env(tmp_path)
    src, dst = work_dir / f"src_{kind}.json", work_dir / f"dst_{kind}.json"
    raw = _write_json_0600(src, {"synthetic": f"SLOT-{kind}"})
    proc = _run_publish(
        state_dir, ["--src", str(src), "--dst", str(dst), "--kind", kind]
    )
    assert proc.returncode == 0
    assert dst.read_bytes() == raw
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600


def test_cli_rejects_lock_flag_without_publishing(tmp_path: Path) -> None:
    assert PUBLISH_SCRIPT.is_file(), "slot_publish.py must exist"
    state_dir, work_dir = _make_isolated_env(tmp_path)
    src, dst = work_dir / "src.json", work_dir / "dst.json"
    _write_json_0600(src, {"synthetic": "SLOT-SECRET"})
    proc = _run_publish(
        state_dir,
        ["--src", str(src), "--dst", str(dst), "--lock", str(state_dir / "x.lock")],
    )
    assert proc.returncode != 0
    assert not dst.exists()


@pytest.mark.parametrize("target", ["state_dir", "src", "dst"])
def test_rejects_symlink_in_chain_rc74(tmp_path: Path, target: str) -> None:
    state_dir, work_dir = _make_isolated_env(tmp_path)
    src, dst = work_dir / "src.json", work_dir / "dst.json"
    _write_json_0600(src, {"synthetic": "SLOT-SECRET"})
    if target == "state_dir":
        link = work_dir / "state_link"
        link.symlink_to(state_dir)
        state_dir = link
    elif target == "src":
        link = work_dir / "src_link.json"
        link.symlink_to(src)
        src = link
    elif target == "dst":
        real_dst = work_dir / "real_dst.json"
        _write_json_0600(real_dst, {"synthetic": "OLD"})
        dst.symlink_to(real_dst)
    proc = _run_publish(state_dir, ["--src", str(src), "--dst", str(dst)])
    assert proc.returncode == 74


@pytest.mark.parametrize("target", ["state_dir", "src_parent", "dst_parent"])
def test_rejects_group_other_writable_mode_rc74(tmp_path: Path, target: str) -> None:
    state_dir, work_dir = _make_isolated_env(tmp_path)
    src_dir, dst_dir = work_dir / "src_dir", work_dir / "dst_dir"
    src_dir.mkdir(mode=0o700)
    dst_dir.mkdir(mode=0o700)
    src, dst = src_dir / "src.json", dst_dir / "dst.json"
    _write_json_0600(src, {"synthetic": "SLOT-SECRET"})
    bad_dirs = {"state_dir": state_dir, "src_parent": src_dir, "dst_parent": dst_dir}
    os.chmod(bad_dirs[target], 0o720)
    proc = _run_publish(state_dir, ["--src", str(src), "--dst", str(dst)])
    assert proc.returncode == 74


@pytest.mark.parametrize("target", ["state_dir", "src", "dst"])
def test_rejects_foreign_uid_rc74(tmp_path: Path, target: str) -> None:
    state_dir, work_dir = _make_isolated_env(tmp_path)
    src, dst = work_dir / "src.json", work_dir / "dst.json"
    _write_json_0600(src, {"synthetic": "SLOT-SECRET"})
    if os.getuid() == 0:
        if target == "state_dir":
            os.chown(state_dir, 65534, 65534)
        elif target == "src":
            os.chown(src, 65534, 65534)
        else:
            dst_dir = work_dir / "foreign_dst"
            dst_dir.mkdir(mode=0o700)
            os.chown(dst_dir, 65534, 65534)
            dst = dst_dir / "dst.json"
    else:
        sys_dir = Path("/etc").resolve()
        if target == "state_dir":
            state_dir = sys_dir
        elif target == "src":
            src = (sys_dir / "hosts").resolve()
        else:
            dst = sys_dir / "agy_forbidden_dst.json"
    proc = _run_publish(state_dir, ["--src", str(src), "--dst", str(dst)])
    assert proc.returncode == 74


def test_concurrent_writers_and_reader_valid_json_0600(tmp_path: Path) -> None:
    state_dir, work_dir = _make_isolated_env(tmp_path)
    seed_src, dst = work_dir / "seed.json", work_dir / "shared_dst.json"
    _write_json_0600(seed_src, {"synthetic": "SEED"})
    seed_proc = _run_publish(
        state_dir, ["--src", str(seed_src), "--dst", str(dst), "--kind", "token"]
    )
    assert seed_proc.returncode == 0
    stop_evt = multiprocessing.Event()
    err_q: multiprocessing.Queue = multiprocessing.Queue()
    stats_q: multiprocessing.Queue = multiprocessing.Queue()
    reader = multiprocessing.Process(
        target=_reader_worker, args=(str(dst), stop_evt, stats_q)
    )
    writers = [
        multiprocessing.Process(
            target=_writer_worker,
            args=(str(state_dir), str(work_dir), str(dst), wid, err_q),
        )
        for wid in range(4)
    ]
    reader.start()
    for w in writers:
        w.start()
    for w in writers:
        w.join(timeout=30)
        assert w.exitcode == 0
    stop_evt.set()
    reader.join(timeout=10)
    assert reader.exitcode == 0
    assert err_q.empty(), f"writer error: {err_q.get()}"
    reads, read_errors = stats_q.get(timeout=5)
    assert reads >= 1 and read_errors == []
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600
    assert isinstance(json.loads(dst.read_text(encoding="utf-8")), dict)


def test_invalid_src_returns_65_and_leaves_dst_untouched(tmp_path: Path) -> None:
    state_dir, work_dir = _make_isolated_env(tmp_path)
    src, dst = work_dir / "bad.json", work_dir / "dst.json"
    orig_bytes = _write_json_0600(dst, {"synthetic": "ORIGINAL"})
    orig_ino = dst.stat().st_ino
    src.write_bytes(b'{"synthetic": "BROKEN"')
    os.chmod(src, 0o600)
    proc = _run_publish(state_dir, ["--src", str(src), "--dst", str(dst)])
    assert proc.returncode == 65
    assert dst.read_bytes() == orig_bytes
    assert dst.stat().st_ino == orig_ino


def test_held_flock_returns_75_and_leaves_dst_untouched(tmp_path: Path) -> None:
    state_dir, work_dir = _make_isolated_env(tmp_path)
    src, dst = work_dir / "src.json", work_dir / "dst.json"
    _write_json_0600(src, {"synthetic": "NEW-VALUE"})
    orig_bytes = _write_json_0600(dst, {"synthetic": "ORIGINAL"})
    orig_ino = dst.stat().st_ino
    ready_evt, release_evt = multiprocessing.Event(), multiprocessing.Event()
    holder = multiprocessing.Process(
        target=_lock_holder_worker,
        args=(str(state_dir / ".lock"), ready_evt, release_evt),
    )
    holder.start()
    try:
        assert ready_evt.wait(timeout=5.0)
        proc = _run_publish(
            state_dir,
            ["--src", str(src), "--dst", str(dst)],
            extra_env={"AGY_SLOT_PUBLISH_LOCK_TIMEOUT_S": "0.2"},
        )
    finally:
        release_evt.set()
        holder.join(timeout=5.0)
    assert proc.returncode == 75
    assert dst.read_bytes() == orig_bytes
    assert dst.stat().st_ino == orig_ino


def test_directory_fd_rejects_foreign_owner(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from docker_launcher.agy_docker import slot_publish
    monkeypatch.setattr(os, "fstat", lambda _fd: SimpleNamespace(st_mode=0o40700, st_uid=os.getuid() + 1, st_size=0))
    with ExitStack() as stack, pytest.raises(slot_publish.PublishError) as exc:
        slot_publish.directory_fd(stack, tmp_path)
    assert exc.value.status == 74


def test_directory_fd_rejects_nonsticky_0777_and_accepts_sticky_root(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from docker_launcher.agy_docker import slot_publish
    real_fstat, calls = os.fstat, [0]
    monkeypatch.setattr(os, "fstat", lambda _fd: SimpleNamespace(st_mode=0o40777, st_uid=0, st_size=0))
    with ExitStack() as stack, pytest.raises(slot_publish.PublishError) as exc:
        slot_publish.directory_fd(stack, tmp_path)
    assert exc.value.status == 74
    monkeypatch.setattr(os, "fstat", lambda fd: SimpleNamespace(st_mode=0o41777, st_uid=0, st_size=0) if (calls.__setitem__(0, calls[0] + 1) or calls[0] <= 2) else real_fstat(fd))
    with ExitStack() as stack:
        assert slot_publish.directory_fd(stack, tmp_path) >= 0


def test_publish_rejects_fifo_lock(tmp_path):
    import os

    state_dir = tmp_path
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_bytes(b"payload")
    os.mkfifo(state_dir / ".lock", 0o600)
    proc = _run_publish(state_dir, ["--src", str(src), "--dst", str(dst)])
    assert proc.returncode == 74
