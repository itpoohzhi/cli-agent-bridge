"""Transport-ID probe routing with neutral unavailability and no retries."""

from __future__ import annotations

import logging
import re
from threading import RLock

from core.sq_outcome_classify import classify_sq_outcome, terminal_reason_tag
from core.sq_probe_contract import (
    ProbeBackendAdapter,
    ProbeTarget,
    ProbeUnavailable,
    is_probe_eligible,
)
from core.sq_types import Outcome, ProbeResult

_LOG = logging.getLogger(__name__)

def _probe_model(target: ProbeTarget) -> str:
    """Returns model identifier from target or pair for audit logging."""
    for obj in (target.pair, target):
        for attr in ("model", "model_id"):
            value: object = getattr(obj, attr, None)
            if isinstance(value, str) and value:
                return value
    return ""

def _log_probe_outcome(target: ProbeTarget, result: ProbeResult) -> None:
    """Emits a sanitized audit log entry for a probe outcome."""
    model = _probe_model(target)
    pair_label = str(target.pair)
    raw_outcome: object = getattr(result.outcome, "value", result.outcome)
    outcome_label = str(raw_outcome)
    raw_reason = result.detail or outcome_label
    reason = (
        raw_reason
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", raw_reason)
        else outcome_label
    )
    _LOG.info(
        "sq_probe_outcome pair=%s model=%s outcome=%s reason=%s",
        pair_label,
        model,
        outcome_label,
        reason,
        extra={
            "pair": pair_label,
            "model": model,
            "outcome": outcome_label,
            "reason": reason,
        },
    )

def _exception_probe_result(
    target: ProbeTarget, now_s: float, exc: Exception
) -> ProbeResult:
    """Builds a sanitized ProbeResult from an unexpected probe exception."""
    outcome = classify_sq_outcome(exc) or Outcome.FAIL_TRANSPORT
    if outcome is Outcome.FAIL_TERMINAL:
        detail = terminal_reason_tag(body=str(exc))
    else:
        detail = f"probe_exception:{type(exc).__name__}"
    return ProbeResult(
        target.pair,
        target.epoch,
        outcome,
        now_s,
        detail=detail,
    )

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
            result = ProbeResult(
                target.pair,
                target.epoch,
                Outcome.FAIL_OTHER,
                now_s,
                detail="probe_skipped_disabled",
            )
            _log_probe_outcome(target, result)
            return result
        if not self.ready(target):
            raise ProbeUnavailable("probe_unavailable")
        adapter = self._adapter(target)
        if adapter is None:
            raise ProbeUnavailable("probe_binding_removed")
        try:
            target.check_cancelled()
            result = adapter.probe(target, now_s)
            target.check_cancelled()
        except ProbeUnavailable:
            raise
        except Exception as exc:
            target.check_cancelled()
            result = _exception_probe_result(target, now_s, exc)
        _log_probe_outcome(target, result)
        return result
