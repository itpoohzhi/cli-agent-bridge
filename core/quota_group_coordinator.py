"""Межпроцессный координатор quota_group: flock на слот, fail-open.

Каталог 0700 принадлежит текущему uid; слоты — файлы `<hash>-<n>.lock`.
Файлы НИКОГДА не удаляются (ни при удержании, ни после): арбитраж — только ядро (flock).
PID в файле пишется под локом и нужен лишь для диагностики.
Любая ошибка или исчерпание ожидания -> `None` (запрос идёт без lease, не 5xx).
Ядро не читает env (BND-001): каталог и таймауты передаёт адаптер.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import stat
import tempfile
import threading
import time
import weakref
from typing import Iterator, Optional

DEFAULT_POLL_S = 0.05

_LOG = logging.getLogger(__name__)

# Активные lease'ы процесса. fork() без exec наследует их fd в потомке; потомок
# закрывает свои копии (только close, без LOCK_UN), поэтому flock родителя
# (привязан к open file description, живущему в родителе) не затрагивается.
_active_leases: "weakref.WeakSet[QuotaLease]" = weakref.WeakSet()
_active_lock = threading.Lock()


def _track_lease(lease: "QuotaLease") -> None:
    with _active_lock:
        _active_leases.add(lease)


def _release_inherited_leases() -> None:
    """after_in_child: закрыть унаследованные fd; в потомке жив один поток."""
    global _active_lock
    _active_lock = threading.Lock()  # лок мог быть захвачен другим потоком родителя
    try:
        inherited = list(_active_leases)
    except Exception:  # pragma: no cover - set мог быть изменён посреди fork
        return
    for lease in inherited:
        try:
            lease.release()
        except Exception:  # pragma: no cover - fail-open
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_release_inherited_leases)


class QuotaLease:
    """Удерживаемый слот; освобождается закрытием fd (идемпотентно, без unlink)."""

    def __init__(self, slot: int, path: str, fd: int) -> None:
        self.slot = slot
        self.path = path
        self._fd = fd
        _track_lease(self)

    def release(self) -> None:
        fd, self._fd = self._fd, -1
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "QuotaLease":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class QuotaGroupCoordinator:
    """Per-slot flock-координатор под приватным каталогом пользователя."""

    def __init__(self, base_dir: Optional[str] = None, poll_s: float = DEFAULT_POLL_S) -> None:
        self._uid = os.geteuid()
        self._base = base_dir or os.path.join(
            tempfile.gettempdir(), f"bridge-quota-{self._uid}"
        )
        self._poll_s = max(0.001, float(poll_s))

    @property
    def base_dir(self) -> str:
        return self._base

    def slot_name(self, group: str, slot: int) -> str:
        digest = hashlib.sha256(group.encode("utf-8")).hexdigest()[:24]
        return f"{digest}-{slot}.lock"

    def slot_path(self, group: str, slot: int) -> str:
        return os.path.join(self._base, self.slot_name(group, slot))

    def _open_dir(self) -> int:
        try:
            os.mkdir(self._base, 0o700)
        except FileExistsError:
            pass
        fd = os.open(
            self._base,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISDIR(st.st_mode)
                or st.st_uid != self._uid
                or st.st_mode & 0o077
            ):
                raise PermissionError("quota_dir_insecure")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _try_slot(self, dirfd: int, group: str, slot: int) -> Optional[QuotaLease]:
        name = self.slot_name(group, slot)
        fd = os.open(
            name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dirfd,
        )
        keep = False
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != self._uid
                or st.st_nlink != 1
            ):
                raise PermissionError("quota_slot_insecure")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
            # Файл мог быть подменён между open и flock: сверяем inode/dev с путём.
            cur = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            if (cur.st_ino, cur.st_dev) != (st.st_ino, st.st_dev):
                return None
            try:  # PID — только диагностика, под удерживаемым локом
                os.ftruncate(fd, 0)
                os.pwrite(fd, f"{os.getpid()}\n".encode("ascii"), 0)
            except OSError:
                pass
            keep = True
            return QuotaLease(slot, os.path.join(self._base, name), fd)
        finally:
            if not keep:
                os.close(fd)

    def acquire(
        self, group: str, slots: int, timeout_s: float
    ) -> Optional[QuotaLease]:
        """Слот группы или `None` (таймаут/любая ошибка) — вызывающий продолжает без lease."""
        try:
            return self._acquire(group, max(1, int(slots)), max(0.0, float(timeout_s)))
        except Exception as exc:  # fail-open: координатор не должен ронять запрос
            _LOG.warning("quota_group coordinator unavailable: %s", type(exc).__name__)
            return None

    def _acquire(self, group: str, slots: int, timeout_s: float) -> Optional[QuotaLease]:
        deadline = time.monotonic() + timeout_s
        dirfd = self._open_dir()
        try:
            start = os.getpid() % slots
            while True:
                for i in range(slots):
                    lease = self._try_slot(dirfd, group, (start + i) % slots)
                    if lease is not None:
                        return lease
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                time.sleep(min(self._poll_s, remaining))
        finally:
            os.close(dirfd)

    @contextlib.contextmanager
    def hold(
        self, group: str, slots: int, timeout_s: float
    ) -> Iterator[Optional[QuotaLease]]:
        lease = self.acquire(group, slots, timeout_s)
        try:
            yield lease
        finally:
            if lease is not None:
                lease.release()
