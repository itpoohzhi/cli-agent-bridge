"""Guards that translate client-side disconnect signals into ResidentStreamError."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Final, NoReturn

from core.stdio_resident.runtime_types import ResidentStreamError

CLIENT_DISCONNECTED_CODE: Final[str] = "client_disconnected"


def is_client_disconnected_error(exc: BaseException) -> bool:
    """Return True when the exception carries the client_disconnected code."""
    return getattr(exc, "code", None) == CLIENT_DISCONNECTED_CODE


def raise_client_disconnected(reason: str = CLIENT_DISCONNECTED_CODE) -> NoReturn:
    """Raise a ResidentStreamError tagged as a client disconnect."""
    raise ResidentStreamError(reason, code=CLIENT_DISCONNECTED_CODE)


def emit_sse_or_raise(
    sse_writer: Callable[[str], object] | None,
    payload: str,
    *,
    detached: bool = False,
) -> bool:
    """Emit an SSE payload; raise on False unless detached."""
    if sse_writer is None:
        return False
    ok = sse_writer(payload)
    if ok is False and not detached:
        raise_client_disconnected("client_disconnected: sse_writer returned False")
    return True


def tick_keepalive_or_raise(
    keepalive: Callable[[], object] | None,
    now: float,
    last_hb: float,
    interval: float,
    *,
    detached: bool = False,
) -> float:
    """Run a keepalive tick when due; raise on False unless detached."""
    if keepalive is None or now - last_hb < interval:
        return last_hb
    ok = keepalive()
    if ok is False and not detached:
        raise_client_disconnected("client_disconnected: keepalive returned False")
    return now


def check_cancel_event(turn_ctx: Mapping[str, object] | None) -> None:
    """Raise when the turn context carries a set cancel_event."""
    if turn_ctx is None:
        return None
    ev = turn_ctx.get("cancel_event")
    is_set_fn = getattr(ev, "is_set", None)
    if callable(is_set_fn) and bool(is_set_fn()):
        raise_client_disconnected("client_disconnected: cancel_event set")


def wrap_keepalive_or_raise(
    keepalive: Callable[[], object] | None,
    *,
    detached: bool = False,
) -> Callable[[], bool] | None:
    """Wrap a keepalive so a False result raises unless detached."""
    if keepalive is None:
        return None

    def _checked() -> bool:
        ok = keepalive()
        if ok is False and not detached:
            raise_client_disconnected("client_disconnected: keepalive returned False")
        return bool(ok)

    return _checked
