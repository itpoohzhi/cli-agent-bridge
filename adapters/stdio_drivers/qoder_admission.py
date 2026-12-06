"""Shared provider admission across resident and ephemeral execution paths."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from core.stdio_resident.process_pool import SlotLeaseTimeoutError

_LOG = logging.getLogger(__name__)


def _log(event: str, provider_id: str, active: int, limit: int, trace_id: str) -> None:
    _LOG.info(
        "qoder_admission event=%s provider=%s active=%d limit=%d trace=%s",
        event, provider_id, active, limit, trace_id,
    )


class ProviderAdmissionGate:
    """Own synchronized active counts for every provider."""

    def __init__(self) -> None:
        self._active: dict[str, int] = {}
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    def active(self, provider_id: str) -> int:
        """Return a synchronized snapshot of a provider's active count."""
        with self._lock:
            return self._active.get(provider_id, 0)

    @contextmanager
    def permit(
        self, provider_id: str, limit: int, timeout_s: float = 30.0, trace_id: str = "",
    ) -> Iterator[None]:
        """Hold one provider permit until context exit, including exceptional exit.

        ``timeout_s == 0`` performs an immediate non-blocking acquire and raises
        ``SlotLeaseTimeoutError`` when the provider is already at its limit.
        """
        if limit < 1:
            raise ValueError("limit must be at least one")
        if not timeout_s >= 0:
            raise ValueError("timeout_s must be non-negative")
        with self._cond:
            deadline = time.monotonic() + timeout_s
            while self._active.get(provider_id, 0) >= limit:
                remaining = deadline - time.monotonic()
                if timeout_s == 0 or remaining <= 0:
                    _log("timeout", provider_id, self._active.get(provider_id, 0), limit, trace_id)
                    raise SlotLeaseTimeoutError("timed out waiting for a provider admission permit")
                _ = self._cond.wait(remaining)
            self._active[provider_id] = self._active.get(provider_id, 0) + 1
            _log("acquire", provider_id, self._active[provider_id], limit, trace_id)
        released = False
        try:
            yield
        finally:
            if not released:
                released = True
                with self._cond:
                    self._active[provider_id] = max(0, self._active.get(provider_id, 0) - 1)
                    self._cond.notify()
                    _log("release", provider_id, self._active[provider_id], limit, trace_id)


GATE = ProviderAdmissionGate()
