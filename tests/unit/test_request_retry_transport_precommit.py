"""`raise_scoped_refusal`: positive `precommit_proven` wiring on the raised 502."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from core.request_retry_transport import raise_scoped_refusal
from core.route_attempts import RouteRefusal

_PRECOMMIT_BODY = json.dumps(
    {
        "error": {
            "message": "agy_error",
            "x_lossless_failure": {
                "reason": "pre_turn_startup_failed",
                "pre_commit": True,
                "out_bytes": 0,
                "chunks_delivered": 0,
            },
        }
    }
).encode()


def _sink() -> SimpleNamespace:
    return SimpleNamespace(scope=object(), accepts_presend_errors=True)


def test_trusted_loopback_proven_precommit_is_set_on_the_raised_refusal() -> None:
    error = RouteRefusal(502, (), _PRECOMMIT_BODY)
    error.local_trusted = True  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(RouteRefusal) as exc_info:
        raise_scoped_refusal(_sink(), error, 502, _PRECOMMIT_BODY)
    assert exc_info.value.precommit_proven is True  # pyright: ignore[reportAttributeAccessIssue]


def test_untrusted_backend_never_gets_precommit_proven() -> None:
    error = RouteRefusal(502, (), _PRECOMMIT_BODY)
    error.local_trusted = False  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(RouteRefusal) as exc_info:
        raise_scoped_refusal(_sink(), error, 502, _PRECOMMIT_BODY)
    assert exc_info.value.precommit_proven is False  # pyright: ignore[reportAttributeAccessIssue]


def test_non_502_status_never_gets_the_attribute_set() -> None:
    error = RouteRefusal(503, (), _PRECOMMIT_BODY)
    error.local_trusted = True  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(RouteRefusal) as exc_info:
        raise_scoped_refusal(_sink(), error, 503, _PRECOMMIT_BODY)
    assert getattr(exc_info.value, "precommit_proven", None) is None


def test_no_scope_or_no_presend_acceptance_returns_without_raising() -> None:
    error = RouteRefusal(502, (), _PRECOMMIT_BODY)
    error.local_trusted = True  # pyright: ignore[reportAttributeAccessIssue]
    raise_scoped_refusal(SimpleNamespace(scope=None), error, 502, _PRECOMMIT_BODY)
    raise_scoped_refusal(
        SimpleNamespace(scope=object(), accepts_presend_errors=False),
        error,
        502,
        _PRECOMMIT_BODY,
    )
    assert getattr(error, "precommit_proven", None) is None
