"""Shared admission, bounded waiting, and exceptional release."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from adapters.stdio_drivers.qoder_admission import GATE, ProviderAdmissionGate
from core.stdio_resident.process_pool import SlotLeaseTimeoutError


def test_singleton_and_provider_isolation() -> None:
    assert isinstance(GATE, ProviderAdmissionGate)
    gate = ProviderAdmissionGate()
    assert gate.active("qoder-acp") == 0
    with gate.permit("qoder-acp", 1):
        with gate.permit("other", 1):
            assert gate.active("qoder-acp") == 1
            assert gate.active("other") == 1
    assert gate.active("qoder-acp") == gate.active("other") == 0


@pytest.mark.parametrize("limit, timeout", [(0, 1.0), (-1, 1.0), (1, -1.0)])
def test_invalid_arguments(limit: int, timeout: float) -> None:
    gate = ProviderAdmissionGate()
    with pytest.raises(ValueError), gate.permit("qoder-acp", limit, timeout):
        pytest.fail("invalid permit entered")
    assert gate.active("qoder-acp") == 0


def test_zero_timeout_acquires_available_permit_and_rejects_full_gate() -> None:
    gate = ProviderAdmissionGate()
    with gate.permit("qoder-acp", 1, timeout_s=0.0):
        assert gate.active("qoder-acp") == 1
        with pytest.raises(SlotLeaseTimeoutError):
            with gate.permit("qoder-acp", 1, timeout_s=0.0):
                pytest.fail("non-blocking acquire entered a full gate")
        assert gate.active("qoder-acp") == 1
    assert gate.active("qoder-acp") == 0
    with gate.permit("qoder-acp", 1, timeout_s=0.0):
        assert gate.active("qoder-acp") == 1
    assert gate.active("qoder-acp") == 0


@pytest.mark.parametrize("exception", [RuntimeError, GeneratorExit, KeyboardInterrupt])
def test_exception_releases_once(exception: type[BaseException]) -> None:
    gate = ProviderAdmissionGate()
    permit = gate.permit("qoder-acp", 1)
    with pytest.raises(exception), permit:
        assert gate.active("qoder-acp") == 1
        raise exception()
    assert gate.active("qoder-acp") == 0
    assert permit.__exit__(None, None, None) is False
    assert gate.active("qoder-acp") == 0
    with gate.permit("qoder-acp", 1):
        assert gate.active("qoder-acp") == 1


def test_timeout_keeps_existing_permit_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    gate = ProviderAdmissionGate()
    caplog.set_level(logging.INFO)
    with gate.permit("qoder-acp", 1, trace_id="holder"):
        with pytest.raises(SlotLeaseTimeoutError):
            with gate.permit("qoder-acp", 1, 0.01, "waiter"):
                pytest.fail("saturated permit entered")
        assert gate.active("qoder-acp") == 1
    assert gate.active("qoder-acp") == 0
    assert "event=acquire provider=qoder-acp active=1 limit=1 trace=holder" in caplog.text
    assert "event=timeout provider=qoder-acp active=1 limit=1 trace=waiter" in caplog.text
    assert "event=release provider=qoder-acp active=0 limit=1 trace=holder" in caplog.text


def test_waiter_enters_after_release() -> None:
    gate = ProviderAdmissionGate()
    started = threading.Event()
    entered = threading.Event()

    def waiter() -> None:
        started.set()
        with gate.permit("qoder-acp", 1, 2.0):
            entered.set()
            assert gate.active("qoder-acp") == 1

    with ThreadPoolExecutor(max_workers=1) as executor:
        with gate.permit("qoder-acp", 1):
            future = executor.submit(waiter)
            assert started.wait(1.0)
            assert not entered.is_set()
        future.result(timeout=3.0)
    assert entered.is_set()
    assert gate.active("qoder-acp") == 0


def test_resident_and_ephemeral_share_four_permits() -> None:
    gate = ProviderAdmissionGate()
    ready = threading.Barrier(5, timeout=2.0)
    release = threading.Event()

    def worker(path: str) -> None:
        with gate.permit("qoder-acp", 4, 2.0, path):
            ready.wait()
            assert release.wait(2.0)

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(worker, path)
            for path in ("resident-1", "resident-2", "resident-3", "ephemeral")
        ]
        try:
            ready.wait()
            assert gate.active("qoder-acp") == 4
            with pytest.raises(SlotLeaseTimeoutError):
                with gate.permit("qoder-acp", 4, 0.01, "overflow"):
                    pytest.fail("fifth shared permit entered")
            assert gate.active("qoder-acp") == 4
        finally:
            release.set()
        for future in futures:
            future.result(timeout=3.0)
    assert gate.active("qoder-acp") == 0
