"""Transport-ID probe routing with neutral unavailability and no retries."""

from threading import RLock

from core.sq_probe_contract import (
    ProbeBackendAdapter,
    ProbeTarget,
    ProbeUnavailable,
    is_probe_eligible,
)
from core.sq_types import Outcome, ProbeResult


class ProbeDispatcher:
    """Owns bindings, keyed by actual registry ID rather than semantic kind."""

    def __init__(self) -> None:
        self._adapters: dict[str, ProbeBackendAdapter] = {}
        self._lock = RLock()

    def register(self, transport_id: str, adapter: ProbeBackendAdapter) -> None:
        with self._lock:
            self._adapters[transport_id] = adapter

    def unregister(self, transport_id: str) -> None:
        """Remove a stale binding; in-flight callers must also be cancelled."""
        with self._lock:
            self._adapters.pop(transport_id, None)

    def _adapter(self, target: ProbeTarget) -> ProbeBackendAdapter | None:
        with self._lock:
            return self._adapters.get(target.pair.transport_id) or self._adapters.get(
                target.backend_kind
            )

    def ready(self, target: ProbeTarget) -> bool:
        """Cold readiness check, called outside runtime locks before leasing."""
        if not is_probe_eligible(target) or target.cancel_event.is_set():
            return False
        adapter = self._adapter(target)
        if adapter is None:
            return False
        try:
            check = getattr(adapter, "ready", None)
            return bool(check(target)) if callable(check) else True
        except Exception:
            return False

    def dispatch(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Unavailable attempts raise a neutral signal, never a backend failure."""
        if not is_probe_eligible(target):
            return ProbeResult(
                target.pair,
                target.epoch,
                Outcome.FAIL_OTHER,
                now_s,
                detail="probe_skipped_disabled",
            )
        if not self.ready(target):
            raise ProbeUnavailable("probe_unavailable")
        adapter = self._adapter(target)
        if adapter is None:
            raise ProbeUnavailable("probe_binding_removed")
        try:
            target.check_cancelled()
            result = adapter.probe(target, now_s)
            target.check_cancelled()
            return result
        except ProbeUnavailable:
            raise
        except Exception as exc:
            target.check_cancelled()
            return ProbeResult(
                target.pair,
                target.epoch,
                Outcome.FAIL_TRANSPORT,
                now_s,
                detail=f"probe_exception:{type(exc).__name__}",
            )
