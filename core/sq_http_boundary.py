"""Translate Sliding Quarantine storage failures at the HTTP response boundary."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from core.sq_bundle_store import BundleCommitError, CommitStatus
from core.sq_cache_lock import CacheLockError
from core.sq_checkpoint import CheckpointCorruptError

SQ_PERSISTENCE_ERRORS = (CacheLockError, CheckpointCorruptError, BundleCommitError)
SQ_STORAGE_UNAVAILABLE = "sq_storage_unavailable"
SQ_STORAGE_MESSAGE = "Sliding Quarantine storage is temporarily unavailable"
SQ_STORAGE_RETRY_AFTER_S = 5
_LOG = logging.getLogger(__name__)


def is_sq_boundary_error(exc: BaseException) -> bool:
    """Classify before the client ValueError handler: a corrupt checkpoint is a ValueError."""
    return (
        isinstance(exc, SQ_PERSISTENCE_ERRORS)
        or (isinstance(exc, RuntimeError) and str(exc).startswith("sq_"))
        or (isinstance(exc, ValueError) and str(exc).startswith("SQ checkpoint "))
    )


def should_skip_route_cb(exc: BaseException) -> bool:
    """Storage failures carry no information about the upstream route."""
    return is_sq_boundary_error(exc)


def is_commit_unknown(exc: BaseException) -> bool:
    return isinstance(exc, BundleCommitError) and exc.status is CommitStatus.COMMIT_UNKNOWN


def log_sq_boundary_error(exc: BaseException, *, phase: str) -> None:
    if is_commit_unknown(exc):
        kind = "commit_unknown"
    elif isinstance(exc, SQ_PERSISTENCE_ERRORS):
        kind = type(exc).__name__
    elif isinstance(exc, ValueError) and str(exc).startswith("SQ checkpoint "):
        kind = "checkpoint_capacity_exceeded"
    elif type(exc) is RuntimeError and str(exc) == "sq_storage_fail_closed":
        kind = "storage_fail_closed"
    elif type(exc) is RuntimeError and str(exc) == "sq_startup_checkpoint_not_persisted":
        kind = "startup_checkpoint_not_persisted"
    else:
        kind = "sq_runtime_error"
    _LOG.warning("sq_http_boundary_error kind=%s phase=%s", kind, phase)


class SQRequestBoundaryState(Enum):
    NOT_STARTED = "not_started"
    COMMITTED = "committed"
    FINISHED = "finished"


@dataclass(slots=True)
class SQRequestBoundary:
    """Commit before the first wire write and finish before the terminal write."""

    phase: SQRequestBoundaryState = SQRequestBoundaryState.NOT_STARTED
    sse_started: bool = False

    def commit(self, *, sse_started: bool = False) -> None:
        if self.phase is not SQRequestBoundaryState.FINISHED:
            self.phase = SQRequestBoundaryState.COMMITTED
            self.sse_started |= sse_started

    def finish(self) -> None:
        self.phase = SQRequestBoundaryState.FINISHED


class _Writer(Protocol):
    def write(self, data: bytes, /) -> object: ...
    def flush(self) -> None: ...


class SQHttpHandler(Protocol):
    close_connection: bool

    @property
    def wfile(self) -> _Writer: ...

    def _send(
        self, code: int, payload: dict[str, dict[str, str]], *,
        extra_headers: dict[str, str],
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class _RequestBoundaryBinding:
    headers: object
    boundary: SQRequestBoundary


def sq_request_boundary(handler: SQHttpHandler) -> SQRequestBoundary:
    """Share wire state with the emitter. HTTP parsing replaces headers on keep-alive."""
    headers: object = getattr(handler, "headers", None)
    binding: object = getattr(handler, "_sq_request_boundary", None)
    if isinstance(binding, _RequestBoundaryBinding) and binding.headers is headers:
        return binding.boundary
    state = SQRequestBoundary()
    setattr(handler, "_sq_request_boundary", _RequestBoundaryBinding(headers, state))
    return state


def _error_payload() -> dict[str, dict[str, str]]:
    return {"error": {"message": SQ_STORAGE_MESSAGE, "type": SQ_STORAGE_UNAVAILABLE,
                      "code": SQ_STORAGE_UNAVAILABLE}}


SQ_STORAGE_BODY = json.dumps(_error_payload()).encode("utf-8")
_SSE_ERROR = b"data: " + SQ_STORAGE_BODY + b"\n\ndata: [DONE]\n\n"


def handle_sq_http_error(
    handler: SQHttpHandler,
    error: BaseException,
    *,
    model_id: str = "",
    model_len: int = 0,
    sse_started: bool = False,
    headers_sent: bool = False,
) -> bool:
    """Return whether the error belongs to SQ, including an already finished response."""
    if not is_sq_boundary_error(error):
        return False
    state = sq_request_boundary(handler)
    if headers_sent or sse_started or getattr(handler, "_headers_already_sent", False):
        state.commit(sse_started=sse_started)
    phase = state.phase
    if phase is SQRequestBoundaryState.FINISHED:
        return True
    log_sq_boundary_error(error, phase=phase.value)
    handler.close_connection = True
    state.commit()
    state.finish()
    try:
        if phase is SQRequestBoundaryState.NOT_STARTED:
            handler._send(503, _error_payload(), extra_headers={
                "Retry-After": str(SQ_STORAGE_RETRY_AFTER_S), "Connection": "close",
            })
        elif state.sse_started:
            _ = handler.wfile.write(_SSE_ERROR)
            handler.wfile.flush()
    except OSError:
        _LOG.debug("sq_http_boundary_write_failed phase=%s", phase.value)
    return True
