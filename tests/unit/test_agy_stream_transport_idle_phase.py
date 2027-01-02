"""L1: worker idle TimeoutError carries timeout_phase='idle'."""

from __future__ import annotations

import itertools
import time

import pytest

from adapters.stdio_drivers.agy_stream_transport import SubprocessWorkerTransport
from core.resident_retire_telemetry import RetireDiag, classify_execute_exception


def _read_nothing(*_args: object, **_kwargs: object) -> None:
    return None


def test_idle_timeout_is_tagged_with_idle_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = object.__new__(SubprocessWorkerTransport)
    monkeypatch.setattr(transport, "_prefetched_chunks", [], raising=False)
    monkeypatch.setattr(transport, "_read_step", _read_nothing)
    ticks = itertools.count()

    def fake_monotonic() -> float:
        return next(ticks) * 0.004

    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", fake_monotonic)
        with pytest.raises(TimeoutError) as excinfo:
            _ = list(transport.iter_chunks(0.01))

    exc = excinfo.value
    assert type(exc) is TimeoutError
    assert str(exc) == "worker idle timeout (0.01s)"
    assert getattr(exc, "timeout_phase", None) == "idle"
    assert classify_execute_exception(exc) == RetireDiag(
        reason="timeout",
        exc_class="TimeoutError",
        timeout_phase="idle",
    )


def test_untagged_timeout_classifies_with_unknown_phase() -> None:
    diag = classify_execute_exception(TimeoutError("plain"))

    assert diag == RetireDiag(
        reason="timeout",
        exc_class="TimeoutError",
        timeout_phase="unknown",
    )
