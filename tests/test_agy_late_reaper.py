from collections.abc import Callable, Sequence
from contextlib import ExitStack
from queue import Queue
from threading import Event, Thread
from typing import Any
from unittest.mock import Mock, patch

import pytest

from adapters.agy_late_reaper import BoundedLateReaper

_WAIT_S = 5


class _ObservedReaper(BoundedLateReaper):
    def __init__(self, max_pending: int) -> None:
        super().__init__(max_pending=max_pending)
        self.completed: Queue[None] = Queue()

    def _run_job(self, readers: Sequence[Any], cleanup: Callable[[], None]) -> None:
        super()._run_job(readers, cleanup)
        self.completed.put(None)


class _BlockedReader:
    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()

    def reap(self) -> None:
        self.started.set()
        self.release.wait()


def test_cleanup_starts_after_reader_finishes() -> None:
    reaper = _ObservedReaper(max_pending=1)
    reader = _BlockedReader()
    cleanup = Mock()

    with ExitStack() as home, ExitStack() as transferred:
        home.callback(cleanup)
        try:
            assert reaper.submit([reader], transferred.close)
            worker = reaper._worker
            assert worker is not None
            transferred.enter_context(home.pop_all())
            assert reader.started.wait(_WAIT_S)
            cleanup.assert_not_called()
            assert reaper.active_count == 1
        finally:
            reader.release.set()

        reaper.completed.get(timeout=_WAIT_S)
        worker.join(_WAIT_S)
        assert not worker.is_alive()
        assert reaper._worker is None
        cleanup.assert_called_once_with()
    assert reaper.active_count == 0


def test_full_reaper_refuses_ownership_without_starting_another_worker() -> None:
    reaper = _ObservedReaper(max_pending=1)
    reader = _BlockedReader()
    cleanup, refused_cleanup = Mock(), Mock()
    refused_reader = Mock()

    try:
        assert reaper.submit([reader], cleanup)
        worker = reaper._worker
        assert worker is not None
        assert reader.started.wait(_WAIT_S)
        with patch.object(Thread, "start") as start:
            assert reaper.submit([refused_reader], refused_cleanup) is False
            start.assert_not_called()
        assert reaper.active_count == 1
    finally:
        reader.release.set()

    reaper.completed.get(timeout=_WAIT_S)
    worker.join(_WAIT_S)
    assert not worker.is_alive()
    cleanup.assert_called_once_with()
    refused_reader.reap.assert_not_called()
    refused_cleanup.assert_not_called()
    assert reaper.active_count == 0


@pytest.mark.parametrize("error", [RuntimeError, OSError, None])
def test_submit_without_live_worker_keeps_ownership_with_caller(
    error: type[Exception] | None,
) -> None:
    reaper = _ObservedReaper(max_pending=1)
    refused_reader, refused_cleanup = Mock(), Mock()

    with patch.object(Thread, "start", side_effect=error) as start:
        assert reaper.submit([refused_reader], refused_cleanup) is False
        start.assert_called_once()
    assert reaper._worker is None
    assert reaper.active_count == 0

    blocker = _BlockedReader()
    reader, cleanup = Mock(wraps=blocker), Mock()
    try:
        assert reaper.submit([reader], cleanup)
        worker = reaper._worker
        assert worker is not None
    finally:
        blocker.release.set()
    reaper.completed.get(timeout=_WAIT_S)
    worker.join(_WAIT_S)
    assert not worker.is_alive()
    reader.reap.assert_called_once_with()
    cleanup.assert_called_once_with()
    refused_reader.reap.assert_not_called()
    refused_cleanup.assert_not_called()
    assert reaper.active_count == 0


def test_reader_error_still_reaps_remaining_readers_and_cleans_up() -> None:
    reaper = _ObservedReaper(max_pending=1)
    blocker = _BlockedReader()
    broken, remaining, cleanup = Mock(), Mock(wraps=blocker), Mock()
    broken.reap.side_effect = RuntimeError

    try:
        assert reaper.submit([broken, remaining], cleanup)
        worker = reaper._worker
        assert worker is not None
    finally:
        blocker.release.set()
    reaper.completed.get(timeout=_WAIT_S)
    worker.join(_WAIT_S)
    assert not worker.is_alive()
    broken.reap.assert_called_once_with()
    remaining.reap.assert_called_once_with()
    cleanup.assert_called_once_with()
    assert reaper.active_count == 0


def test_cleanup_error_releases_capacity_and_worker_continues() -> None:
    reaper = _ObservedReaper(max_pending=2)
    reader = _BlockedReader()
    broken_cleanup, queued_cleanup = Mock(side_effect=RuntimeError), Mock()

    try:
        assert reaper.submit([reader], broken_cleanup)
        worker = reaper._worker
        assert worker is not None
        assert reader.started.wait(_WAIT_S)
        with patch.object(Thread, "start") as start:
            assert reaper.submit([], queued_cleanup)
            start.assert_not_called()
        assert reaper.active_count == 2
        queued_cleanup.assert_not_called()
    finally:
        reader.release.set()

    reaper.completed.get(timeout=_WAIT_S)
    reaper.completed.get(timeout=_WAIT_S)
    worker.join(_WAIT_S)
    assert not worker.is_alive()
    broken_cleanup.assert_called_once_with()
    queued_cleanup.assert_called_once_with()
    assert reaper.active_count == 0
