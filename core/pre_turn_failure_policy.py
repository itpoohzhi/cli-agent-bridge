"""Pure zero-I/O policy: positive proof of a pre-turn startup failure (W1).

Agent-agnostic (AD-001): decides only from the terminal `out` facts of one spawn
(`rc`, `response_started`, `tool_events`, `out_bytes`, `text`, `reasoning`,
`result`, `num_turns`) and an injected transport-error predicate
(`core/transport_failure_classifier.py`); never from the connected agent's name.
Fail-closed: any ambiguous or wrong-typed fact, or a disabled kill-switch,
yields `None` -- no positive pre-commit proof is ever produced by guesswork.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, cast

_MISSING: Final[object] = object()
PRE_TURN_STARTUP_REASON: Final[str] = "pre_turn_startup_failed"
_PRE_TURN_PHASE: Final[str] = "A"


@dataclass(frozen=True, slots=True)
class PreTurnFailure:
    """Positive proof that the agent process failed before any model turn ran."""

    reason: str
    phase: str
    had_progress: bool


def _is_zero_int(value: object) -> bool:
    return type(value) is int and value == 0


def _is_empty_str(value: object) -> bool:
    return isinstance(value, str) and value == ""


def _is_empty_mapping(value: object) -> bool:
    return isinstance(value, Mapping) and len(cast("Mapping[object, object]", value)) == 0


def _num_turns_ok(value: object) -> bool:
    return not isinstance(value, bool) and value in (None, 0)


def detect_pre_turn_failure(
    out: Mapping[str, object],
    *,
    out_bytes: object = _MISSING,
    is_transport_error: Callable[[object], bool],
    enabled: bool = True,
) -> PreTurnFailure | None:
    """Positive pre-turn proof: non-zero `int` `rc`, zero observable output and a
    classified transport-transient `err`. Any non-`bool`/non-`int` fact, any
    observed output, or a disabled kill-switch is fail-closed (`None`). `out_bytes`
    defaults to `out["out_bytes"]`; a caller may pass a separately proven value.
    """
    if enabled is not True:
        return None
    rc = out.get("rc")
    if type(rc) is not int or rc == 0:
        return None
    if out.get("response_started") is not False:
        return None
    if not _is_zero_int(out.get("tool_events")):
        return None
    if not _is_empty_str(out.get("text")):
        return None
    if not _is_empty_str(out.get("reasoning")):
        return None
    if not _is_zero_int(out.get("out_bytes") if out_bytes is _MISSING else out_bytes):
        return None
    if not _is_empty_mapping(out.get("result")):
        return None
    if not _num_turns_ok(out.get("num_turns")):
        return None
    if not is_transport_error(out.get("err")):
        return None
    return PreTurnFailure(PRE_TURN_STARTUP_REASON, _PRE_TURN_PHASE, False)
