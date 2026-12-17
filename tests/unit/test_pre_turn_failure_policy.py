"""`detect_pre_turn_failure`: positive pre-turn proof is fail-closed on any ambiguity."""

from __future__ import annotations

from typing import Any

import pytest

from core.pre_turn_failure_policy import (
    PRE_TURN_STARTUP_REASON,
    PreTurnFailure,
    detect_pre_turn_failure,
)
from core.transport_failure_classifier import classify_transport_failure
from core.transport_failure_contracts import FailureKind

USERINFO_EOF = (
    'Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": EOF'
)
TLS_HANDSHAKE_TIMEOUT = "net/http: TLS handshake timeout"


def _transport(err: object) -> bool:
    return classify_transport_failure(err).kind is FailureKind.NETWORK_TRANSIENT


def _base(**overrides: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "rc": 1,
        "response_started": False,
        "tool_events": 0,
        "out_bytes": 0,
        "text": "",
        "reasoning": "",
        "result": {},
        "num_turns": None,
        "err": USERINFO_EOF,
    }
    out.update(overrides)
    return out


@pytest.mark.parametrize("err", [USERINFO_EOF, TLS_HANDSHAKE_TIMEOUT])
def test_positive_proof_for_known_transient_transport_errors(err: str) -> None:
    result = detect_pre_turn_failure(_base(err=err), is_transport_error=_transport)
    assert result == PreTurnFailure(PRE_TURN_STARTUP_REASON, "A", False)


@pytest.mark.parametrize("num_turns", [None, 0])
def test_num_turns_none_or_zero_is_accepted(num_turns: object) -> None:
    assert (
        detect_pre_turn_failure(
            _base(num_turns=num_turns), is_transport_error=_transport
        )
        is not None
    )


@pytest.mark.parametrize(
    "err",
    [
        "401 Unauthorized",
        "403 Forbidden",
        "PERMISSION_DENIED: not eligible",
        "invalid model selection",
    ],
)
def test_fatal_auth_errors_never_prove_pre_turn(err: str) -> None:
    assert (
        detect_pre_turn_failure(_base(err=err), is_transport_error=_transport) is None
    )


def test_response_started_true_is_rejected() -> None:
    assert (
        detect_pre_turn_failure(
            _base(response_started=True), is_transport_error=_transport
        )
        is None
    )


@pytest.mark.parametrize("tool_events", [1, True, 1.0, "0", None])
def test_nonzero_or_wrong_typed_tool_events_is_rejected(tool_events: object) -> None:
    assert (
        detect_pre_turn_failure(
            _base(tool_events=tool_events), is_transport_error=_transport
        )
        is None
    )


@pytest.mark.parametrize("out_bytes", [1, True, 1.0, "0"])
def test_nonzero_or_wrong_typed_out_bytes_is_rejected(out_bytes: object) -> None:
    assert (
        detect_pre_turn_failure(
            _base(out_bytes=out_bytes), is_transport_error=_transport
        )
        is None
    )


@pytest.mark.parametrize("text", ["x", None, 0])
def test_nonempty_or_missing_text_is_rejected(text: object) -> None:
    assert (
        detect_pre_turn_failure(_base(text=text), is_transport_error=_transport) is None
    )


@pytest.mark.parametrize("reasoning", ["x", None, 0])
def test_nonempty_or_missing_reasoning_is_rejected(reasoning: object) -> None:
    assert (
        detect_pre_turn_failure(
            _base(reasoning=reasoning), is_transport_error=_transport
        )
        is None
    )


@pytest.mark.parametrize("result", [{"status": "ERROR"}, None, [], "x"])
def test_nonempty_or_non_mapping_result_is_rejected(result: object) -> None:
    assert (
        detect_pre_turn_failure(_base(result=result), is_transport_error=_transport)
        is None
    )


@pytest.mark.parametrize("num_turns", [1, 2, True, False])
def test_nonzero_or_bool_num_turns_is_rejected(num_turns: object) -> None:
    assert (
        detect_pre_turn_failure(
            _base(num_turns=num_turns), is_transport_error=_transport
        )
        is None
    )


@pytest.mark.parametrize("rc", [0, True, "1", 1.0, None])
def test_zero_bool_or_non_int_rc_is_rejected(rc: object) -> None:
    assert detect_pre_turn_failure(_base(rc=rc), is_transport_error=_transport) is None


def test_disabled_kill_switch_is_fail_closed() -> None:
    assert (
        detect_pre_turn_failure(_base(), is_transport_error=_transport, enabled=False)
        is None
    )


def test_untyped_enabled_flag_is_fail_closed() -> None:
    assert (
        detect_pre_turn_failure(_base(), is_transport_error=_transport, enabled=1)
        is None
    )  # type: ignore[arg-type]


def test_is_transport_error_predicate_is_always_consulted() -> None:
    assert (
        detect_pre_turn_failure(_base(), is_transport_error=lambda _err: False) is None
    )
    assert (
        detect_pre_turn_failure(_base(), is_transport_error=lambda _err: True)
        is not None
    )


def test_explicit_out_bytes_argument_overrides_the_out_mapping() -> None:
    out = _base()
    _ = out.pop("out_bytes", None)
    assert detect_pre_turn_failure(out, is_transport_error=_transport) is None
    assert (
        detect_pre_turn_failure(out, out_bytes=0, is_transport_error=_transport)
        is not None
    )


@pytest.mark.parametrize("out_bytes", [None, 1, True, False, "0", 0.0])
def test_explicit_non_zero_or_wrong_typed_out_bytes_argument_is_rejected(
    out_bytes: object,
) -> None:
    assert (
        detect_pre_turn_failure(
            _base(out_bytes=0), out_bytes=out_bytes, is_transport_error=_transport
        )
        is None
    )
