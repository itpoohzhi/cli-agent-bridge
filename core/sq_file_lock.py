"""Bounded advisory file locks shared by SQ's durable stores."""

import errno
import math
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import fcntl

from core.sq_types import ConfigSnapshot


def open_regular(path: Path, flags: int) -> int:
    """Open a regular file without following its final component or blocking on FIFO."""
    descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("SQ path is not a regular file")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def file_lock(
    path: str | Path,
    *,
    file_lock_timeout_s: float = ConfigSnapshot().file_lock_timeout_s,
    file_lock_poll_s: float = ConfigSnapshot().file_lock_poll_s,
) -> Iterator[None]:
    """Acquire an exclusive nonblocking flock with a finite monotonic deadline."""
    if any(
        type(value) not in (int, float) or not math.isfinite(value) or value <= 0
        for value in (file_lock_timeout_s, file_lock_poll_s)
    ):
        raise ValueError(
            "SQ lock timeout and poll interval must be finite and positive"
        )
    descriptor = open_regular(Path(path), os.O_CREAT | os.O_RDWR)
    try:
        os.fchmod(descriptor, 0o600)
        deadline = time.monotonic() + file_lock_timeout_s
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EINTR):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("SQ file lock acquisition timed out") from error
                time.sleep(min(file_lock_poll_s, remaining))
        yield
    finally:
        os.close(descriptor)
