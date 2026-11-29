"""Реестр потомков хаба и стартовый рипер при `AbandonProcessGroup=true` (SIGKILL хаба, handoff, PID reuse)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import core.hub_shutdown_hooks as hooks
from core.child_registry import (
    STATE_DIR_ENV, finalize_group_close, own_registered_pgids, register_child, unregister_child,
)
from core.lifecycle import KNOWN_CHILD_BINARIES, HubLifecycleManager, has_live_parent
from core.stdio_resident.process_reaper import get_process_start_time

ROOT = Path(__file__).resolve().parent.parent
_HUB_SCRIPT = """
import os, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from core.child_registry import register_child
from core.stdio_resident.process_io import ResidentProcessHandle
from core.stdio_resident.process_reaper import get_process_start_time
pgids = []
for name in ("codex", "claude"):  # argv[0] виден в `ps command`, как у реальных CLI-потомков
    proc = subprocess.Popen([name, "300"], executable="/bin/sleep", start_new_session=True)
    register_child(proc.pid, proc.pid, name, get_process_start_time(proc.pid))
    pgids.append(proc.pid)
handle = ResidentProcessHandle.spawn([sys.executable, "-c", "import time; time.sleep(300)"], os.getcwd(), os.environ)
pgids.append(handle.pid)
print(" ".join(map(str, pgids)), flush=True)
time.sleep(300)
"""


def _alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # зомби-лидер на macOS: живых членов нет
    return True


def _wait(predicate, timeout_s: float = 8.0) -> bool:  # noqa: ANN001
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _ppid(pid: int) -> int:
    out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout.strip()
    return int(out) if out else -1


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "state"
    monkeypatch.setenv(STATE_DIR_ENV, str(directory))
    monkeypatch.setenv("BRIDGE_ORPHAN_SIGTERM_GRACE_S", "1.0")
    return directory


def _spawn_hub(state_dir: Path) -> tuple[subprocess.Popen[str], list[int]]:
    hub = subprocess.Popen(
        [sys.executable, "-c", _HUB_SCRIPT, str(ROOT)], stdout=subprocess.PIPE, text=True,
        env={**os.environ, STATE_DIR_ENV: str(state_dir)},
    )
    assert hub.stdout is not None
    return hub, [int(x) for x in hub.stdout.readline().split()]


def _kill_hub(hub: subprocess.Popen[str], pgids: list[int]) -> None:
    hub.kill()
    hub.wait(timeout=10)
    assert _wait(lambda: all(_ppid(p) == 1 for p in pgids if _alive(p)))  # потомки осиротели (ppid=1)


def _reap_hub(hub: subprocess.Popen[str]) -> None:
    """Ранний сбой assert не оставляет хаб-имитатор (300 с sleeper) живым."""
    if hub.poll() is None:
        hub.kill()
    hub.wait(timeout=5.0)


def _entries(state_dir: Path) -> list[dict]:
    return json.loads((state_dir / "children.json").read_text(encoding="utf-8"))


def _cleanup(pgids: list[int]) -> None:
    for pgid in pgids:
        try:
            os.killpg(pgid, 9)
        except OSError:
            pass


def test_known_child_binaries_cover_cli_children() -> None:
    assert {"codex", "claude", "opencode"} <= KNOWN_CHILD_BINARIES


def test_registry_roundtrip_format_and_permissions(state: Path) -> None:
    register_child(4242, 4242, "/usr/local/bin/codex", "Mon Jan  1 00:00:00 2001", state_dir=state)
    register_child(4243, 4243, "claude", "Mon Jan  1 00:00:01 2001")  # state_dir из env
    entries = _entries(state)
    assert [e["pid"] for e in entries] == [4242, 4243]
    first = entries[0]
    assert set(first) == {"pid", "pgid", "start", "bridge_pid", "bridge_start", "command"}
    assert first["command"] == "codex" and first["bridge_pid"] == os.getpid()
    assert first["bridge_start"] == get_process_start_time(os.getpid())
    assert stat.S_IMODE((state / "children.json").stat().st_mode) == 0o600
    register_child(4242, 4242, "codex", "x", state_dir=state)  # повторный spawn того же PID не дублирует запись
    assert [e["pid"] for e in _entries(state)] == [4243, 4242]
    unregister_child(4242, state_dir=state)
    unregister_child(999999, state_dir=state)  # отсутствующая запись — no-op
    assert [e["pid"] for e in _entries(state)] == [4243]


def test_unregister_never_deletes_reused_pid_of_another_process(state: Path) -> None:
    """F-001: устаревший вызов `unregister_child(pid, start=old)` не удаляет новую живую запись с тем же PID."""
    register_child(4242, 4242, "codex", "new_start", state_dir=state)
    unregister_child(4242, state_dir=state, start="old_start")
    assert [(e["pid"], e["start"]) for e in _entries(state)] == [(4242, "new_start")]
    unregister_child(4242, state_dir=state, start="new_start", pgid=9999)  # чужой pgid — не совпало
    assert len(_entries(state)) == 1
    unregister_child(4242, state_dir=state, start="new_start", pgid=4242)
    assert _entries(state) == []


def test_finalize_group_close_unregisters_dead_and_keeps_entry_of_survivor(state: Path) -> None:
    """F-001/F-015: мёртвая группа -> запись удалена; выжившая -> лидер добит, запись остаётся стартовому риперу."""
    register_child(4242, 4242, "codex", "s", state_dir=state)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=True)
    try:
        register_child(proc.pid, proc.pid, "codex", "s", state_dir=state)
        finalize_group_close(proc, proc.pid, "s", False)
        assert proc.poll() is not None  # лидер добит даже при not dead
        assert {e["pid"] for e in _entries(state)} == {4242, proc.pid}  # запись не снята
        finalize_group_close(proc, proc.pid, "s", True)
        assert {e["pid"] for e in _entries(state)} == {4242}
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_unregister_without_start_only_removes_entries_owned_by_this_hub(state: Path) -> None:
    register_child(4242, 4242, "codex", "s", state_dir=state)
    foreign = {"pid": 4343, "pgid": 4343, "start": "s2", "bridge_pid": os.getpid() + 1, "bridge_start": "x", "command": "codex"}
    (state / "children.json").write_text(json.dumps([*_entries(state), foreign]))
    unregister_child(4343, state_dir=state)  # запись чужого хаба не трогаем
    unregister_child(4242, state_dir=state)
    assert [e["pid"] for e in _entries(state)] == [4343]


def test_unregister_without_start_keeps_entry_of_reused_hub_pid_with_other_bridge_start(state: Path) -> None:
    """F-001: PID хаба переиспользован — запись с тем же `bridge_pid`, но другим `bridge_start`, не удаляется."""
    stale = {"pid": 4242, "pgid": 4242, "start": "s", "bridge_pid": os.getpid(), "bridge_start": "OLD_HUB_START", "command": "codex"}
    state.mkdir(parents=True, exist_ok=True)
    (state / "children.json").write_text(json.dumps([stale]))
    unregister_child(4242, state_dir=state)
    assert [e["pid"] for e in _entries(state)] == [4242]


def test_unregister_without_file_creates_nothing_and_never_raises(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    unregister_child(123, state_dir=missing)
    assert not missing.exists()
    register_child(1, 1, "x", state_dir=missing)  # pid <= 1 игнорируется
    assert not missing.exists()
    blocked = tmp_path / "file"
    blocked.write_text("x")
    register_child(4242, 4242, "codex", "s", state_dir=blocked / "sub")  # best-effort: исключение не уходит в spawn-путь


def test_registry_is_safe_across_threads_and_processes(state: Path) -> None:
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from core.child_registry import register_child\n"
        "base = int(sys.argv[2])\n"
        "for i in range(15): register_child(base + i, base + i, 'codex', 's')\n"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(100000 + n * 100)], env={**os.environ, STATE_DIR_ENV: str(state)})
        for n in range(3)
    ]
    threads = [threading.Thread(target=lambda b=b: [register_child(b + i, b + i, "claude", "s") for i in range(15)]) for b in (200000, 200100)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(p.wait(timeout=60) == 0 for p in procs)
    assert len({e["pid"] for e in _entries(state)}) == 75  # 3 процесса + 2 потока по 15, без потерь записей


def test_sigkill_hub_children_are_reaped_on_startup(state: Path) -> None:
    hub, pgids = _spawn_hub(state)
    try:
        assert len(pgids) == 3 and all(_alive(p) for p in pgids)
        registered = _entries(state)
        assert {e["pgid"] for e in registered} == set(pgids)
        assert {e["command"] for e in registered} >= {"codex", "claude"}
        assert all(e["bridge_pid"] == hub.pid for e in registered)
        _kill_hub(hub, pgids)  # AbandonProcessGroup=true: потомки переживают хаб

        manager = HubLifecycleManager(state_dir=state.parent)
        reaped = manager.reap_startup_orphans(children_file=state / "children.json")
        assert sorted(reaped) == sorted(pgids)
        assert _wait(lambda: not any(_alive(p) for p in pgids))
        assert _entries(state) == []  # children.json очищен
    finally:
        _reap_hub(hub)
        _cleanup(pgids)


def test_so_reuseport_handoff_keeps_live_old_hub_children_then_reaps_after_it_dies(state: Path) -> None:
    hub_a, pgids = _spawn_hub(state)  # старый хаб A дрейнит активные слоты
    try:
        manager = HubLifecycleManager(state_dir=state.parent)  # новый хаб B стартует рядом
        assert manager.reap_startup_orphans(children_file=state / "children.json") == []
        assert all(_alive(p) for p in pgids)
        assert {e["pgid"] for e in _entries(state)} == set(pgids)  # записи A сохранены (retained)

        _kill_hub(hub_a, pgids)
        assert sorted(manager.reap_startup_orphans(children_file=state / "children.json")) == sorted(pgids)
        assert _wait(lambda: not any(_alive(p) for p in pgids))
        assert _entries(state) == []
    finally:
        _reap_hub(hub_a)
        _cleanup(pgids)


def _orphan_sleeper(state: Path) -> tuple[int, str, list[int]]:
    """Осиротевший `codex`-потомок: спавнит хаб-имитатор, затем SIGKILL хабу; запись реестра удаляется."""
    hub, pgids = _spawn_hub(state)
    try:
        _kill_hub(hub, pgids)
    except BaseException:
        _reap_hub(hub)
        _cleanup(pgids)
        raise
    pid = pgids[0]
    start = get_process_start_time(pid)
    (state / "children.json").unlink()
    return pid, start, pgids  # pgids нужны teardown'у: хаб-имитатор породил 3 группы, тест трогает одну


def test_pid_reuse_wrong_child_start_is_never_signalled(state: Path) -> None:
    pid, start, pgids = _orphan_sleeper(state)
    try:
        entry = {"pid": pid, "pgid": pid, "start": "Mon Jan  1 00:00:00 2001", "bridge_pid": 2**22 + 7, "command": "codex"}
        (state / "children.json").write_text(json.dumps([entry]), encoding="utf-8")
        manager = HubLifecycleManager(state_dir=state.parent)
        assert manager.reap_startup_orphans(children_file=state / "children.json") == []
        assert _alive(pid) and get_process_start_time(pid) == start  # чужой lstart: fail-closed, сигнала нет
    finally:
        _cleanup(pgids)


def test_pid_reuse_of_dead_hub_does_not_protect_orphans(state: Path) -> None:
    pid, start, pgids = _orphan_sleeper(state)
    me = os.getpid()
    try:
        stale = {"pid": pid, "pgid": pid, "start": start, "bridge_pid": me, "bridge_start": "Mon Jan  1 00:00:00 2001", "command": "codex"}
        assert has_live_parent(pid, stale) is False  # PID хаба переиспользован другим процессом (чужой lstart)
        live = {**stale, "bridge_start": get_process_start_time(me)}
        assert has_live_parent(pid, live) is True  # тот же PID и тот же lstart — хаб жив, потомков не трогаем
        # Legacy-записи (до апгрейда, без `bridge_start`): lstart сверить нечем -> решает только живость `bridge_pid`.
        legacy_live = {k: v for k, v in stale.items() if k != "bridge_start"}  # bridge_pid=me (жив)
        assert has_live_parent(pid, legacy_live) is True  # живой pre-upgrade хаб при rolling upgrade под защитой
        dead_pid = 2**22 + 7  # заведомо несуществующий PID (краш хаба до апгрейда); потомок осиротел (ppid=1)
        legacy_dead = {k: v for k, v in legacy_live.items() if k != "bridge_pid"} | {"bridge_pid": dead_pid}
        assert _ppid(pid) == 1
        assert has_live_parent(pid, legacy_dead) is False  # fail-closed на мёртвого хаба: рипер ЧИСТИТ сирот, не fail-open

        (state / "children.json").write_text(json.dumps([stale]), encoding="utf-8")
        manager = HubLifecycleManager(state_dir=state.parent)
        assert manager.reap_startup_orphans(children_file=state / "children.json") == [pid]
        assert _wait(lambda: not _alive(pid))
    finally:
        _cleanup(pgids)


def test_register_child_with_reused_pid_keeps_orphaned_entry_of_other_hub(state: Path) -> None:
    """RW-006: переиспользованный `pid` с новым `start` не затирает осиротевшую запись другого хаба."""
    state.mkdir(parents=True)
    orphan = {"pid": 4242, "pgid": 4242, "start": "old_start", "bridge_pid": 1, "bridge_start": "dead_hub", "command": "codex"}
    (state / "children.json").write_text(json.dumps([orphan]), encoding="utf-8")
    register_child(4242, 4242, "claude", "new_start", state_dir=state)
    entries = _entries(state)
    assert orphan in entries and len(entries) == 2
    assert {e["start"] for e in entries} == {"old_start", "new_start"}
    register_child(4242, 4242, "claude", "new_start", state_dir=state)  # тот же экземпляр — дедуп
    assert len(_entries(state)) == 2



def test_own_registered_pgids_requires_proven_identity(state: Path) -> None:
    """Только живой потомок с совпавшим `start` и `getpgid == pgid`; PID reuse, мёртвые и битые записи исключаются."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        start = get_process_start_time(proc.pid)
        assert start
        register_child(proc.pid, proc.pid, "codex", start, state_dir=state)
        assert own_registered_pgids(state) == {proc.pid}
        register_child(proc.pid, proc.pid, "codex", "Mon Jan  1 00:00:00 2001", state_dir=state)  # PID reuse
        assert own_registered_pgids(state) == set()
        register_child(proc.pid, os.getpgrp(), "codex", start, state_dir=state)  # pgid не совпал с реальным
        assert own_registered_pgids(state) == set()
    finally:
        proc.kill()
        proc.wait()
    register_child(proc.pid, proc.pid, "codex", start, state_dir=state)  # процесс завершён
    assert own_registered_pgids(state) == set()


_LEADER_SCRIPT = (
    "import subprocess, sys\n"
    "gc = subprocess.Popen(['sleep', '300'])\n"  # внук остаётся в группе лидера (без start_new_session)
    "print(gc.pid, flush=True)\n"
)


def test_own_registered_pgids_keeps_group_when_leader_died_but_grandchild_survives(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-009: лидер сессии умер (`kill(pid, 0)` -> ESRCH), внук жив в `pgid == pid` -> PGID возвращается и гасится."""
    from types import SimpleNamespace

    monkeypatch.setattr(hooks, "child_process_groups", lambda: [])
    leader = subprocess.Popen([sys.executable, "-c", _LEADER_SCRIPT], stdout=subprocess.PIPE, text=True, start_new_session=True)
    grandchild = 0
    try:
        assert leader.stdout is not None
        grandchild = int(leader.stdout.readline().strip())
        start = get_process_start_time(leader.pid)
        register_child(leader.pid, leader.pid, "codex", start or "lstart-stub", state_dir=state)
        assert leader.wait(timeout=10.0) == 0  # лидер собран: PID мёртв, группа жива благодаря внуку
        assert get_process_start_time(leader.pid) == ""
        os.killpg(leader.pid, 0)
        assert own_registered_pgids(state) == {leader.pid}
        hooks.shutdown_hub_children(
            SimpleNamespace(shutdown=lambda exclude=(): None), lambda: 0, SimpleNamespace(kill_all_active=lambda: None), lambda: None
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                os.killpg(leader.pid, 0)
            except (ProcessLookupError, PermissionError):
                break
            time.sleep(0.05)
        with pytest.raises((ProcessLookupError, PermissionError)):
            os.killpg(leader.pid, 0)  # выживший внук убит страховкой по PGID
        if grandchild:
            with pytest.raises(ProcessLookupError):
                os.kill(grandchild, 0)
    finally:
        if leader.poll() is None:
            leader.kill()
            leader.wait()
        if grandchild:
            try:
                os.killpg(leader.pid, 9)
            except OSError:
                pass


def test_own_registered_pgids_rejects_dead_leader_with_empty_group_and_nonleader_pgid(state: Path) -> None:
    """Мёртвый лидер и пустая группа -> `set()`; `pgid != pid` при мёртвом лидере идентичность не доказана."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    register_child(proc.pid, proc.pid, "codex", "lstart-stub", state_dir=state)
    assert own_registered_pgids(state) == set()
    register_child(proc.pid, os.getpgrp(), "codex", "lstart-stub", state_dir=state)
    assert own_registered_pgids(state) == set()
