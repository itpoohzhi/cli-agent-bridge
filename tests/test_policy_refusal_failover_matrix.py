"""Матрица регрессий F-001/F-002/F-003: policy-отказы не обходятся сменой учётки.

Харнесс переиспользован из `test_retry_budget_401`, но SOURCE-бэкенд берётся из
настоящего `fleet.json`: маркеры проверяются те, что реально уезжают в рантайм.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.request_retry_budget import begin_ledger_request, ledger_request_scope
from core.route_attempts import (
    failover_from_mapping,
    is_credential_refusal,
    is_policy_refusal,
    is_route_refusal_status,
)
from tests.test_retry_budget_401 import (
    BACKENDS,
    BODY,
    CHAT,
    MODEL,
    ROOT,
    SOURCE,
    TARGET,
    Case,
    drive,
    ledger_path,  # noqa: F401  (autouse-фикстура изоляции ledger)
    ledger_rows,
    rejecting,
)

REAL_SOURCE: dict[str, object] = json.loads(
    (ROOT / "fleet.json").read_text(encoding="utf-8"))["backends"][SOURCE]
DENIED = "Workspace access denied"
FRAUD = "Blocked: credit card fraud"
GO_LIMIT = "Go usage limit reached"


@pytest.fixture(autouse=True)
def real_source_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(BACKENDS, SOURCE, REAL_SOURCE)


def _body(kind: str, message: str) -> bytes:
    return json.dumps({"error": {"type": kind, "message": message}}).encode()


@pytest.mark.parametrize("kind,message", [
    ("policy_violation", DENIED),
    ("permission_error", FRAUD),
])
def test_disabled_ledger_keeps_policy_like_403_on_source(
        kind: str, message: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DURABLE_RETRY_LEDGER", "false")
    outcome = drive(Case(), rejecting({SOURCE: 403}, _body(kind, message)))
    assert (outcome.status, outcome.calls) == (403, [SOURCE])


@pytest.mark.parametrize("op_id", ["op-1", ""])
def test_ledger_policy_violation_is_terminal_not_conflict(
        op_id: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    if not op_id:  # allowlisted-маршрут с запасом попыток: failover был бы возможен
        monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_NO_OPERATION_ID_ATTEMPT_ROUTES", MODEL)
        monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_UNTRUSTED_ATTEMPT_CAP", "3")
    refused = rejecting({SOURCE: 403}, _body("policy_violation", DENIED))
    outcome = drive(Case(op_id=op_id), refused)
    assert outcome.initial_cap > 1
    assert (outcome.status, outcome.calls) == (403, [SOURCE])
    rows = ledger_rows(tmp_path / "retry-ledger.sqlite3")
    assert rows == [(outcome.operation_id, "TERMINAL", 1)]


@pytest.mark.parametrize("message", [
    "Refused: credit card generation is not allowed",
    "Your account does not have access to this model",
])
def test_ledger_narrow_markers_keep_permission_error_terminal(
        message: str, tmp_path: Path) -> None:
    outcome = drive(Case(), rejecting({SOURCE: 403}, _body("permission_error", message)))
    assert (outcome.status, outcome.calls) == (403, [SOURCE])
    rows = ledger_rows(tmp_path / "retry-ledger.sqlite3")
    assert rows == [(outcome.operation_id, "TERMINAL", 1)]


def test_ledger_go_usage_limit_fails_over(tmp_path: Path) -> None:
    refused = rejecting({SOURCE: 403}, _body("usage_limit_error", GO_LIMIT))
    outcome = drive(Case(), refused)
    assert (outcome.status, outcome.calls) == (200, [SOURCE, TARGET])
    rows = ledger_rows(tmp_path / "retry-ledger.sqlite3")
    assert [(op, attempts) for op, _state, attempts in rows] == [(outcome.operation_id, 2)]


@pytest.mark.parametrize("trusted", [True, False])
def test_unavailable_ledger_grants_no_attempts(
        trusted: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    # Заглушка без config/attempt_cap/begin_attempt: любое обращение даст AttributeError.
    monkeypatch.setattr("core.request_retry_budget.get_process_ledger",
                        lambda: SimpleNamespace(available=False))
    route = SimpleNamespace(
        handler=SimpleNamespace(headers={}, path=CHAT),
        ingress=SimpleNamespace(raw=BODY, hub_auth_ok=trusted),
        model_id=MODEL,
    )
    with ledger_request_scope(route):
        reservation = begin_ledger_request()
        assert reservation.decision.max_attempts == 0
        assert reservation.max_total_attempts == 1
        assert reservation.consume() is False


@pytest.mark.parametrize("kind,message,expected", [
    # expected: (policy, credential, route_status, route_failover)
    ("policy_violation", DENIED, (True, False, False, False)),
    ("forbidden", DENIED, (True, False, False, False)),
    ("permission_error", DENIED, (False, True, True, True)),
    ("permission_error", FRAUD, (False, False, False, False)),
    ("usage_limit_error", GO_LIMIT, (False, True, True, True)),
])
def test_403_classifiers_agree_on_real_backend_contract(
        kind: str, message: str, expected: tuple[bool, bool, bool, bool]) -> None:
    body = _body(kind, message)
    failover = failover_from_mapping(REAL_SOURCE)
    route_status = is_route_refusal_status(
        403, body, extra_statuses=failover.statuses,
        extra_error_types=failover.error_types, message_markers=failover.message_markers,
    )
    actual = (is_policy_refusal(403, body), is_credential_refusal(403, body),
              route_status, failover.is_refusal(403, body))
    assert actual == expected
