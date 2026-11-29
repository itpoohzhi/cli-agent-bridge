"""Потокобезопасный и межпроцессный реестр PGID потомков хаба (`children.json`).

Хаб стартует CLI-потомков лидерами новых сессий (`pgid == pid`). Запись `{pid, pgid, start,
bridge_pid, bridge_start, command}` переживает `SIGKILL` хаба (`AbandonProcessGroup=true`):
стартовый рипер (`HubLifecycleManager.reap_startup_orphans`) добивает осиротевшие группы, а
живой старый хаб при `SO_REUSEPORT`-handoff сохраняет своих дрейнящих потомков (`bridge_pid`
жив и `bridge_start` совпадает). Файл — JSON-список (общий контракт с `server.reconcile_children`).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from core.stdio_resident.process_reaper import get_process_start_time
from core.zero_canon_fs import replace_atomic_0600

STATE_DIR_ENV = "BRIDGE_CHILDREN_STATE_DIR"
KILL_WAIT_ENV = "BRIDGE_CHILD_KILL_WAIT_S"  # ожидание reap лидера после добивающего SIGKILL
_FILE_NAME = "children.json"
_LOGGER = logging.getLogger(__name__)
_THREAD_LOCK = threading.RLock()
_HUB_IDENTITY: dict[int, str] = {}


def default_state_dir() -> Path:
    """Каталог состояния: env `BRIDGE_CHILDREN_STATE_DIR`, иначе `<repo>/workspace/state`."""
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    return Path(override) if override else Path(__file__).resolve().parent.parent / "workspace" / "state"


def bridge_start_mismatch(pid: int, expected: object) -> bool:
    """`True` только при ДОКАЗАННОМ несовпадении `lstart` живого PID (PID reuse); неопределённость = `False`."""
    if not isinstance(expected, str) or not expected.strip():
        return False
    actual = get_process_start_time(pid)
    return bool(actual) and actual != expected.strip()


def _own_start() -> str:
    pid = os.getpid()
    with _THREAD_LOCK:
        if pid not in _HUB_IDENTITY:
            _HUB_IDENTITY.clear()  # после fork() идентичность родителя не наследуется
            _HUB_IDENTITY[pid] = get_process_start_time(pid)
        return _HUB_IDENTITY[pid]


@contextmanager
def _locked(directory: Path) -> Iterator[Path]:
    """Межпроцессный `flock` на `children.json.lock` плюс замок потоков процесса."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _THREAD_LOCK, open(directory / f"{_FILE_NAME}.lock", "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield directory / _FILE_NAME
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):  # формат снапшота рипера: {"schema_version": .., "children": [..]}
        data = data.get("children")
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


def _write(path: Path, entries: list[dict[str, Any]]) -> None:
    replace_atomic_0600(path, json.dumps(entries).encode("utf-8"))


def register_child(
    pid: int, pgid: int, command: str, start_time: str = "", state_dir: Path | str | None = None
) -> None:
    """Записывает потомка (best-effort: сбой реестра не должен ломать spawn-путь)."""
    if pid <= 1 or pgid <= 1:
        return
    try:
        entry = {
            "pid": pid, "pgid": pgid, "start": start_time or get_process_start_time(pid),
            "bridge_pid": os.getpid(), "bridge_start": _own_start(),
            "command": os.path.basename(str(command)),
        }
        own, own_start = os.getpid(), entry["bridge_start"]

        def _same_instance(e: dict[str, Any]) -> bool:
            """Тот же экземпляр процесса; запись осиротевшего хаба с переиспользованным `pid` не трогаем."""
            if e.get("pid") != pid:
                return False
            if entry["start"] and e.get("start") == entry["start"]:
                return True
            return e.get("bridge_pid") == own and e.get("bridge_start") == own_start

        with _locked(Path(state_dir) if state_dir else default_state_dir()) as path:
            entries = [e for e in _read(path) if not _same_instance(e)]
            _write(path, [*entries, entry])
    except Exception as exc:  # noqa: BLE001 - реестр вспомогателен, ход важнее
        _LOGGER.warning("child registry register failed pid=%s err=%s", pid, type(exc).__name__)


def unregister_child(
    pid: int, state_dir: Path | str | None = None, *, start: str = "", pgid: int | None = None
) -> None:
    """Удаляет потомка (best-effort); отсутствующая запись — no-op, файл не создаётся.

    Защита от PID reuse: при `start` удаляется только запись с совпавшим `(pid, start)`; без `start` — только
    запись ЭТОГО хаба (`bridge_pid` и `bridge_start` совпали; неопределённый `lstart` = не удаляем), чужую/переиспользованную живую запись не трогаем.
    `pgid` (если задан) дополнительно сужает совпадение.
    """
    if pid <= 1:
        return
    own, own_start = os.getpid(), "" if start else _own_start()

    def _match(e: dict[str, Any]) -> bool:
        if e.get("pid") != pid or (pgid is not None and e.get("pgid") != pgid):
            return False
        if start:
            return e.get("start") == start
        return e.get("bridge_pid") == own and bool(own_start) and e.get("bridge_start") == own_start  # PID reuse хаба

    try:
        directory = Path(state_dir) if state_dir else default_state_dir()
        if not (directory / _FILE_NAME).exists():
            return
        with _locked(directory) as path:
            entries = _read(path)
            kept = [e for e in entries if not _match(e)]
            if len(kept) != len(entries):
                _write(path, kept)
    except Exception as exc:  # noqa: BLE001
        with suppress(Exception):
            _LOGGER.warning("child registry unregister failed pid=%s err=%s", pid, type(exc).__name__)


def _is_pos_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 1


def _orphaned_group_alive(pid: int, pgid: int) -> bool:
    """Лидер `pid` доказанно мёртв (`kill(pid, 0)` -> ESRCH, не таймаут `ps`), а группа `pgid == pid` ещё жива.

    Занятый PGID ядро не отдаёт новому PID: выжившие члены — гарантированно осиротевшие потомки нашего лидера.
    """
    if pgid != pid:
        return False
    try:
        os.kill(pid, 0)
        return False  # лидер жив (или зомби): идентичность не доказана
    except ProcessLookupError:
        pass
    except OSError:  # чужой uid / неопределённость
        return False
    try:
        os.killpg(pgid, 0)
    except PermissionError:  # группа существует, часть членов под другим uid
        return True
    except OSError:
        return False
    return True


def _is_live_own_child(e: dict[str, Any]) -> bool:
    """Группа потомка жива и принадлежит нам: лидер доказан (`lstart` + `getpgid`) либо мёртв, но группа жива."""
    pid, pgid, start = e.get("pid"), e.get("pgid"), str(e.get("start") or "").strip()
    if not (_is_pos_int(pid) and _is_pos_int(pgid) and start):
        return False
    actual = get_process_start_time(pid)
    if not actual:
        return _orphaned_group_alive(pid, pgid)
    if actual != start:
        return False  # PID переиспользован
    try:
        return os.getpgid(pid) == pgid
    except OSError:  # процесс уже завершён
        return False


def own_registered_pgids(state_dir: Path | str | None = None) -> set[int]:
    """PGID живых групп потомков ЭТОГО хаба из `children.json` (включая группы с умершим лидером; чужие и PID-reuse — нет)."""
    try:
        directory = Path(state_dir) if state_dir else default_state_dir()
        if not (directory / _FILE_NAME).exists():
            return set()
        own, own_start = os.getpid(), _own_start()
        with _locked(directory) as path:
            mine = [e for e in _read(path) if e.get("bridge_pid") == own and e.get("bridge_start") == own_start]
        return {int(e["pgid"]) for e in mine if _is_live_own_child(e)}
    except Exception as exc:  # noqa: BLE001
        with suppress(Exception):
            _LOGGER.warning("child registry own pgids read failed err=%s", type(exc).__name__)
        return set()


def _float_env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def finalize_group_close(proc: Any, pid: int, start: str, dead: bool) -> None:
    """Итог закрытия группы: мёртвая -> unregister; иначе добиваем лидера, запись остаётся стартовому риперу."""
    if dead:
        unregister_child(pid, start=start)
        return
    if proc.poll() is None:
        with suppress(OSError):
            proc.kill()
        with suppress(Exception):
            proc.wait(timeout=_float_env(KILL_WAIT_ENV, 2.0))
    _LOGGER.warning("process group pid=%s survived close; registry entry kept for startup reaper", pid)
