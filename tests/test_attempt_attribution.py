"""Проверки приватности атрибуции и передачи отказа при повторе."""

from __future__ import annotations

# pyright: reportPrivateUsage=false

import hmac
import re
from inspect import signature
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock, sentinel

import pytest

from core import passthrough_pool_lease as pool_lease
from core import request_retry_dispatch as retry_dispatch
from core.attempt_attribution import (
    SLOT_HMAC_KEY_ENV,
    build_attribution,
    clear_for_retry,
    make_slot_ref,
    sanitize_id,
    sanitize_slot_ref,
)
from core.refusal_log import (
    REFUSAL_ID_MAX_CHARS_ENV,
    REFUSAL_LINE_MAX_BYTES_ENV,
    REFUSAL_REASON_MAX_CHARS_ENV,
    REFUSAL_SCAN_MAX_BYTES_ENV,
    format_gate_refusal_fields,
)
from core.route_attempts import RouteRefusal

if TYPE_CHECKING:
    from core.request_retry_orchestrator import RequestRetryOrchestrator
    from core.route_cb_guard import CBAttemptGuard

_KEY = b"attempt-attribution-fixture"
_EMAIL = "slot-owner@example.invalid"
_ACCOUNT = "acct_12345"
_SLOT_REF = "s_0123456789abcdef"
_BACKEND = "native"
_MODEL = "demo/v1"
_REQUEST = "req-123"


def test_make_slot_ref_is_hmac_only() -> None:
    slots = (_EMAIL, _ACCOUNT)
    refs = [make_slot_ref(raw, trusted_owner=True, hmac_key=_KEY) for raw in slots]
    assert refs[0] != refs[1]
    for raw, ref in zip(slots, refs, strict=True):
        digest = hmac.digest(_KEY, raw.encode("utf-8"), "sha256").hex()
        assert ref == f"s_{digest[:16]}"
        assert len(ref) == 18 and len(ref) < 24
        assert raw not in ref
        assert make_slot_ref(raw, trusted_owner=True, hmac_key=_KEY) == ref


@pytest.mark.parametrize(
    ("raw", "trusted"), [(None, True), ("", True), ("  ", True), (_EMAIL, False)]
)
def test_make_slot_ref_requires_trusted_nonempty_slot(raw: str | None, trusted: bool) -> None:
    assert make_slot_ref(raw, trusted_owner=trusted, hmac_key=_KEY) == "none"


@pytest.mark.parametrize(
    "value",
    [_EMAIL, "id\r\nnext", "id next", "sk-demo", "ghp_demo", "eyJdemo", "BearerDemo", "a" * 65],
)
def test_sanitizers_reject_unsafe_values_whole(value: str) -> None:
    assert sanitize_id(value, default="fallback") == "fallback"
    assert sanitize_slot_ref(value) == "unknown"


@pytest.mark.parametrize("value", [_SLOT_REF, "none", "unknown"])
def test_sanitize_slot_ref_accepts_closed_format(value: str) -> None:
    assert sanitize_slot_ref(value) == value


@pytest.mark.parametrize(
    "value",
    ["", _ACCOUNT, _SLOT_REF[:-1], _SLOT_REF + "0", _SLOT_REF + "\n", "s_0123456789abcdeF"],
)
def test_sanitize_slot_ref_rejects_noncanonical_values(value: str) -> None:
    assert sanitize_slot_ref(value) == "unknown"


def test_clear_for_retry_keeps_request_fields() -> None:
    attr = build_attribution(
        backend=_BACKEND, model=_MODEL, request_id=_REQUEST,
        raw_slot=_ACCOUNT, trusted_owner=True, hmac_key=_KEY,
    )
    retry = clear_for_retry(attr)
    assert attr.slot_ref == make_slot_ref(_ACCOUNT, trusted_owner=True, hmac_key=_KEY)
    assert attr.slot_ref != "none"
    assert retry.slot_ref == "none"
    assert (retry.backend, retry.model, retry.request_id) == (_BACKEND, _MODEL, _REQUEST)


def test_gate_refusal_contains_no_slot_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        REFUSAL_ID_MAX_CHARS_ENV,
        REFUSAL_LINE_MAX_BYTES_ENV,
        REFUSAL_REASON_MAX_CHARS_ENV,
        REFUSAL_SCAN_MAX_BYTES_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    line = format_gate_refusal_fields(
        backend=_BACKEND, model=_MODEL, request_id=_REQUEST,
        state="blocked", detail="pool busy",
    )
    assert line == (
        f"backend={_BACKEND} model={_MODEL} request_id={_REQUEST}"
        " state=blocked detail='pool busy'"
    )
    assert "slot_ref" not in line


def _call_lease_hook(hook: object, **values: object) -> object:
    """Передаёт хуку только именованные поля его интерфейса."""
    assert callable(hook)
    return hook(**{name: values[name] for name in signature(hook).parameters if name in values})


def test_lease_telemetry_does_not_expose_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SLOT_HMAC_KEY_ENV, _KEY.decode("ascii"))
    clock = Mock(return_value=10.0)
    monkeypatch.setattr(
        pool_lease, "time", SimpleNamespace(monotonic=clock, time=clock), raising=False
    )
    monkeypatch.setattr(pool_lease, "monotonic", clock, raising=False)
    handler = Mock()
    handler._telemetry_meta = Mock()
    lease = SimpleNamespace(
        account_id=_EMAIL, slot_id=_ACCOUNT, slot=_ACCOUNT, secret_value=""
    )
    slot_ref = _call_lease_hook(
        pool_lease.lease_slot_ref, lease=lease, account_id=_EMAIL,
        raw_slot=_ACCOUNT, slot_id=_ACCOUNT, trusted_owner=True, hmac_key=_KEY,
    )
    assert isinstance(slot_ref, str)
    assert re.fullmatch(r"s_[0-9a-f]{16}", slot_ref) is not None
    assert len(slot_ref) < 24
    _call_lease_hook(
        pool_lease._record_lease_telemetry,
        exchange=SimpleNamespace(sink=SimpleNamespace(_handler=handler)),
        lease=lease,
    )
    assert handler._slot_ref == slot_ref
    handler._telemetry_meta.assert_not_called()


def test_record_attempt_error_notifies_sink_with_recorded_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Регрессия F-12: при записи отказа метаданные повтора не теряются."""
    monkeypatch.setattr(retry_dispatch, "client_gone_terminal_enabled", lambda: False)
    monkeypatch.setattr(retry_dispatch.QuotaRules, "from_config", lambda: sentinel.rules)
    error = RouteRefusal(429)
    recorded = RouteRefusal(429, response_headers=(("Retry-After", "17"),))
    route = SimpleNamespace(handler=object(), host=object())
    note_error = Mock()
    ports = SimpleNamespace(
        _route_failover=Mock(return_value=sentinel.failover), note_attempt_error=note_error
    )
    runtime = SimpleNamespace(should_defer_failure=Mock(return_value=False))
    record_error = Mock(return_value=recorded)
    guard = cast("CBAttemptGuard", SimpleNamespace(record_error=record_error))
    ctx = retry_dispatch._AttemptContext(
        route=route,
        spec=SimpleNamespace(backend=_BACKEND),
        body={},
        runtime=cast("RequestRetryOrchestrator", runtime),
        policy=None,
        ports=ports,
        route_count=1,
    )

    assert retry_dispatch._record_attempt_error(ctx, guard, error) is recorded
    record_error.assert_called_once_with(error, route.host, sentinel.failover, sentinel.rules)
    note_error.assert_called_once_with(route, _BACKEND, recorded)
    call = note_error.call_args
    assert call is not None
    refusal = call.args[2]
    assert refusal is recorded
    assert dict(refusal.response_headers)["Retry-After"] == "17"
