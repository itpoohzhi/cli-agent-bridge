"""Red-repro: failover при 401/403 pre-output под durable retry ledger.

Настоящие orchestrator, ledger-резервация, SQLite-ledger (в `tmp_path`) и `_key_failover`;
апстрим заменён сценарием «backend -> отказ». Сети и реального sleep нет.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import core.passthrough_facade as facade
from core.operation_ledger import AttemptOptions, DurableOperationLedger
from core.request_retry_budget import LedgerRetryReservation, ledger_attempt_scope, ledger_request_scope
from core.request_retry_dispatch import _key_failover
from core.request_retry_orchestrator import RequestRetryOrchestrator
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.resilience import RetryPolicy
from core.retry_control import RetryReservation
from core.route_attempts import RouteRefusal
from core.route_health_policy import RetryBudgetConfig

SOURCE, TARGET, THIRD = "opencode-go-claude", "claude-p", "third-backend"
MODEL, CHAT, BODY = "claude-haiku-5-5", "/v1/chat/completions", b'{"model":"claude-haiku-5-5"}'
ROOT = Path(__file__).resolve().parents[1]
BACKENDS = {
    SOURCE: {"failover_statuses": [401, 402, 403, 429, 503], "quota_group": "opencode-go-claude",
             "failover_error_types": ["authentication_error", "credit_exhausted",
                                      "payment_required", "rate_limit_error"],
             "failover_message_markers": ["workspace access denied", "credit exhausted",
                                          "insufficient credit", "subscription required",
                                          "usage limit", "go usage", "payment required",
                                          "invalid api key"]},
    TARGET: {"quota_group": "anthropic-claude"},
    THIRD: {"quota_group": "third"},
}
ERRORS = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error"}
WORKSPACE_DENIED = (b'{"type":"error","error":{"type":"permission_error",'
                    b'"message":"Workspace access denied"}}')

Attempt = Callable[[str, RequestRetryScope, RetryReservation], None]


@dataclass(frozen=True)
class Case:
    op_id: str = "op-1"
    trusted: bool = True
    path: str = CHAT
    budget: int | None = None


@dataclass
class Outcome:
    initial_cap: int
    calls: list[str] = field(default_factory=list)
    status: int = 0
    operation_id: str = ""


@dataclass
class Clock:
    value: float = 0.0

    def now(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


@pytest.fixture(autouse=True)
def ledger_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Изолированные ledger, динамический конфиг и retry bucket."""
    path = tmp_path / "retry-ledger.sqlite3"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent-config.json"))
    monkeypatch.setenv("BRIDGE_DURABLE_RETRY_LEDGER", "true")
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_PATH", str(path))
    for name in ("DEFAULT_ATTEMPT_CAP", "HARD_ATTEMPT_CAP", "UNTRUSTED_ATTEMPT_CAP",
                 "NO_OPERATION_ID_ATTEMPT_ROUTES"):
        monkeypatch.delenv("BRIDGE_OPERATION_LEDGER_" + name, raising=False)
    monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())
    return path


def _error_body(kind: str, message: str = "rejected by upstream") -> bytes:
    return json.dumps({"error": {"type": kind, "message": message}}).encode()


def refusal(status: int, body: bytes | None = None) -> RouteRefusal:
    payload = _error_body(ERRORS[status]) if body is None else body
    return RouteRefusal(status, (("Content-Type", "application/json"),), payload)


def rejecting(statuses: Mapping[str, int], body: bytes | None = None) -> Attempt:
    """Апстрим: backend из таблицы отказывает до вывода, остальные отвечают успешно."""
    def attempt(backend: str, _scope: RequestRetryScope, _reservation: RetryReservation) -> None:
        if backend in statuses:
            raise refusal(statuses[backend], body)
    return attempt


def _route(case: Case) -> SimpleNamespace:
    headers = {"X-Bridge-Operation-Id": case.op_id} if case.op_id else {}
    if case.budget is not None:
        headers["X-Bridge-Retry-Budget"] = str(case.budget)
    adapters = {name: SimpleNamespace(config=config) for name, config in BACKENDS.items()}
    return SimpleNamespace(
        handler=SimpleNamespace(headers=headers, path=case.path),
        ingress=SimpleNamespace(raw=BODY, hub_auth_ok=case.trusted),
        host=SimpleNamespace(BACKENDS=adapters),
        model_id=MODEL,
    )


def _runtime(route: SimpleNamespace, reservation: RetryReservation) -> RequestRetryOrchestrator:
    flags = RequestRetryFlags(
        request_retry_orchestrator_enabled=True, request_retry_same_route_enabled=True,
        request_retry_failover_enabled=True, retry_replay_gate_fix_enabled=True,
    )
    clock = Clock()
    return RequestRetryOrchestrator(
        RequestRetryScope(flags, route.handler.path, MODEL, "low"), RetryBudgetConfig(),
        reservation, RetryPolicy(rng=lambda a, b: 0), lambda: False,
        clock=clock.now, sleep=clock.sleep,
        key_failover=lambda a, b, e: _key_failover(facade, route, a, b, e),
    )


def drive(case: Case, attempt: Attempt, routes: tuple[str, ...] = (SOURCE, TARGET)) -> Outcome:
    route = _route(case)
    with ledger_request_scope(route):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), len(routes), allow_borrow=True)
        runtime = _runtime(route, reservation)
        outcome = Outcome(reservation.max_total_attempts,
                          operation_id=getattr(reservation, "operation_id", ""))

        def execute(backend: str) -> None:
            outcome.calls.append(backend)
            with ledger_attempt_scope():
                attempt(backend, runtime.scope, reservation)

        try:
            runtime.run(routes, execute)
            outcome.status = 200
        except RouteRefusal as error:
            outcome.status = error.status_code
    return outcome


def ledger_rows(path: Path) -> list[tuple[str, str, int]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT operation_id, state, attempts FROM operations").fetchall()


def test_401_with_operation_id_fails_over_to_distinct_backend() -> None:
    outcome = drive(Case(), rejecting({SOURCE: 401}))
    assert (outcome.status, outcome.calls) == (200, [SOURCE, TARGET])


def test_401_without_operation_id_gets_two_attempts() -> None:
    outcome = drive(Case(op_id=""), rejecting({SOURCE: 401}))
    assert (outcome.initial_cap, outcome.status, outcome.calls) == (2, 200, [SOURCE, TARGET])


def test_403_permission_without_operation_id_fails_over() -> None:
    outcome = drive(Case(op_id=""), rejecting({SOURCE: 403}, WORKSPACE_DENIED))
    assert (outcome.status, outcome.calls) == (200, [SOURCE, TARGET])


@pytest.mark.parametrize("op_id", ["", "op-1"])
@pytest.mark.parametrize("body", [
    b"", b"rejected by upstream", _error_body("permission_error"),
    _error_body("policy_violation"), _error_body("content_forbidden"),
    _error_body("authorization_denied"),
    _error_body("permission_error", "Content blocked by policy"),
])
def test_403_non_credential_refusal_is_terminal(body: bytes, op_id: str, ledger_path: Path) -> None:
    outcome = drive(Case(op_id=op_id), rejecting({SOURCE: 403}, body))
    assert (outcome.status, outcome.calls) == (403, [SOURCE])
    assert ledger_rows(ledger_path) == [(outcome.operation_id, "TERMINAL", 1)]


def test_all_backends_401_without_operation_id_stop_after_two() -> None:
    bad = rejecting({SOURCE: 401, TARGET: 401, THIRD: 401})
    outcome = drive(Case(op_id=""), bad, (SOURCE, TARGET, THIRD))
    assert (outcome.status, outcome.calls) == (401, [SOURCE, TARGET])


def test_allowlisted_no_op_id_route_stops_after_two_auth_refusals(
        monkeypatch: pytest.MonkeyPatch, ledger_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_NO_OPERATION_ID_ATTEMPT_ROUTES", MODEL)
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_UNTRUSTED_ATTEMPT_CAP", "3")
    bad = rejecting({SOURCE: 401, TARGET: 401, THIRD: 401})
    outcome = drive(Case(op_id=""), bad, (SOURCE, TARGET, THIRD))
    assert (outcome.initial_cap, outcome.status, outcome.calls) == (3, 401, [SOURCE, TARGET])
    assert ledger_rows(ledger_path) == [(outcome.operation_id, "TERMINAL", 2)]


@pytest.mark.parametrize("requested", [0, 1, 2, 3])
@pytest.mark.parametrize("hard", [1, 2, 3])
def test_no_op_id_cap_respects_hard_cap_and_budget(
        hard: int, requested: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_DEFAULT_ATTEMPT_CAP", "1")  # default <= hard
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_HARD_ATTEMPT_CAP", str(hard))
    outcome = drive(Case(op_id="", budget=requested), rejecting({}))
    assert (outcome.initial_cap, outcome.status) == (min(2, hard, max(1, requested)), 200)


@pytest.mark.parametrize("op_id", ["", "op-x"])
def test_untrusted_caller_never_gets_second_attempt(op_id: str) -> None:
    outcome = drive(Case(op_id=op_id, trusted=False), rejecting({SOURCE: 401}))
    assert (outcome.initial_cap, outcome.status, outcome.calls) == (1, 401, [SOURCE])


def _after_output(mode: str, error: RouteRefusal) -> Attempt:
    def attempt(_backend: str, scope: RequestRetryScope, reservation: RetryReservation) -> None:
        if mode == "content_committed":
            scope.commit()
        else:
            assert isinstance(reservation, LedgerRetryReservation)
            reservation.before_publish()
            if mode == "published":
                reservation.after_publish()
        raise error
    return attempt


@pytest.mark.parametrize("op_id", ["", "op-1"])
@pytest.mark.parametrize("mode", ["publish_intent", "published", "content_committed"])
@pytest.mark.parametrize("status", [401, 403])
def test_401_403_after_output_is_never_replayed(
        status: int, mode: str, op_id: str, ledger_path: Path) -> None:
    error = refusal(status, WORKSPACE_DENIED if status == 403 else None)
    outcome = drive(Case(op_id=op_id), _after_output(mode, error))
    assert (outcome.status, outcome.calls) == (status, [SOURCE])
    ((_, state, attempts),) = ledger_rows(ledger_path)
    assert attempts == 1
    # content_committed: только scope.commit(), ledger не получает mark_publish_intent.
    if mode != "content_committed":
        assert state != "UNCOMMITTED"


@pytest.mark.parametrize("op_id", ["", "op-1"])
def test_messages_endpoint_has_no_key_failover_on_401(op_id: str) -> None:
    outcome = drive(Case(op_id=op_id, path="/v1/messages"), rejecting({SOURCE: 401}))
    assert (outcome.status, outcome.calls) == (401, [SOURCE])


@pytest.mark.parametrize("op_id", ["", "op-1"])
def test_invalid_request_stays_terminal_without_second_attempt(op_id: str, ledger_path: Path) -> None:
    outcome = drive(Case(op_id=op_id), rejecting({SOURCE: 400}))
    assert (outcome.status, outcome.calls) == (400, [SOURCE])
    assert ledger_rows(ledger_path) == [(outcome.operation_id, "TERMINAL", 1)]


def test_disabled_ledger_creates_no_database(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BRIDGE_DURABLE_RETRY_LEDGER", "false")
    outcome = drive(Case(), rejecting({SOURCE: 401}))
    assert (outcome.status, outcome.calls) == (200, [SOURCE, TARGET])
    assert list(tmp_path.glob("*.sqlite3*")) == []


def test_disabled_ledger_ignores_old_records(monkeypatch: pytest.MonkeyPatch, ledger_path: Path) -> None:
    ledger = DurableOperationLedger(ledger_path)
    route_key = f"{CHAT}:{MODEL}"
    decision = ledger.begin_attempt("op-1", route_key, "old-digest", AttemptOptions(trusted_caller=True))
    assert decision.allowed and ledger.mark_uncommitted_failure("op-1", route_key, permanent=True)
    monkeypatch.setenv("BRIDGE_DURABLE_RETRY_LEDGER", "false")
    outcome = drive(Case(), rejecting({SOURCE: 401}))
    assert (outcome.status, outcome.calls) == (200, [SOURCE, TARGET])
    assert ledger_rows(ledger_path) == [("op-1", "TERMINAL", 1)]


def test_opencode_go_claude_manifest_declares_permission_failover() -> None:
    manifest = yaml.safe_load((ROOT / "providers.d" / f"{SOURCE}.yaml").read_text(encoding="utf-8"))
    compiled = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))["backends"][SOURCE]
    declared = manifest.get("failover", {})
    assert manifest["transport"]["direct"]["http"]["path"] == "/chat/completions"
    assert sorted(declared.get("statuses", [])) == [401, 402, 403, 429, 503]
    assert "workspace access denied" in declared.get("message_markers", [])
    assert "permission_error" not in declared.get("error_types", [])
    assert sorted(compiled.get("failover_statuses", [])) == [401, 402, 403, 429, 503]
    assert "workspace access denied" in compiled.get("failover_message_markers", [])
    assert "permission_error" not in compiled.get("failover_error_types", [])
    bare_markers = {"credit", "subscription", "payment", "workspace", "credential"}
    assert bare_markers.isdisjoint(declared.get("message_markers", []))
    assert bare_markers.isdisjoint(compiled.get("failover_message_markers", []))
