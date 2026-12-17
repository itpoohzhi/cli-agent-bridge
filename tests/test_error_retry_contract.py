from __future__ import annotations

import sys
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.error_taxonomy import (  # noqa: E402
    classify_upstream_error,
    error_response,
    extract_upstream_error_meta,
    sanitize_error_text,
)
from core.replay_policy import (  # noqa: E402
    apply_budget_to_proof,
    build_replay_proof,
    calculate_retry_budget,
    parse_retry_budget,
    parse_retry_budget_header,
    quota_failover_eligibility,
)
from core.route_attempts import (  # noqa: E402
    AttemptPhase,
    RouteAttemptRunner,
    RouteFailover,
    RouteRefusal,
    failover_from_mapping,
)
from core.route_health_policy import RetryBudgetConfig  # noqa: E402


def test_quota_contract_preserves_phrase_and_headers_without_secret() -> None:
    result = classify_upstream_error(
        "Individual quota reached; token=top-secret; retry-after: 17",
        headers={"Retry-After": "12"},
        request_id="req_123",
    )
    status, payload, headers = error_response(result)
    assert status == 429
    assert payload["error"] == {
        "message": "Individual quota reached; token=[REDACTED]; retry-after: 17",
        "type": "quota_exhausted",
        "code": "QUOTA",
        "request_id": "req_123",
        "retry_after": 12,
    }
    assert headers == {"X-Request-Id": "req_123", "Retry-After": "12"}
    assert result.retryable is False


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        ((0, False, 0, "connect"), True),
        ((0, False, 0, "send_headers"), False),
        ((0, False, 0, "before_first_byte"), False),
        ((1, False, 0, "connect"), False),
        ((0, True, 0, "connect"), False),
        ((0, False, 1, "connect"), False),
        ((0, False, 0, "response_body"), False),
    ],
)
def test_replay_proof_truth_table(facts: tuple[object, ...], expected: bool) -> None:
    assert build_replay_proof(*facts).allow_retry is expected


def test_attempt_budget_is_bounded_and_invalid_sizing_revokes_proof() -> None:
    budget = calculate_retry_budget(90, 2, remaining_s=60, backoff_s=3)
    assert budget.attempts == 3
    assert budget.attempt_s is not None
    assert budget.attempt_s <= 90 / 3
    proof = build_replay_proof(0, False, 0, "connect")
    invalid = calculate_retry_budget(None, 2)
    assert apply_budget_to_proof(proof, invalid).allow_retry is False


@pytest.mark.parametrize("value", [None, "", "0", "3", "-1", "1.0", "oops"])
def test_invalid_or_zero_retry_header_is_fail_closed(value: object) -> None:
    assert parse_retry_budget(value) == 0


@pytest.mark.parametrize("no_retry_value", ["1", "true", "True", "yes", "on", " 1 "])
def test_no_retry_header_forces_zero_budget_even_with_explicit_budget(
    no_retry_value: str,
) -> None:
    headers = {
        "X-Bridge-No-Retry": no_retry_value,
        "X-Bridge-Retry-Budget": "2",
    }
    assert parse_retry_budget_header(headers) == 0


@pytest.mark.parametrize("no_retry_value", [None, "", "0", "false", "no", "off"])
def test_no_retry_header_absent_or_false_leaves_budget_header_authoritative(
    no_retry_value: str | None,
) -> None:
    headers = {"X-Bridge-Retry-Budget": "2"}
    if no_retry_value is not None:
        headers["X-Bridge-No-Retry"] = no_retry_value
    assert parse_retry_budget_header(headers) == 2


def test_no_retry_header_is_case_insensitive_and_order_independent() -> None:
    headers = [("x-bridge-retry-budget", "1"), ("X-BRIDGE-NO-RETRY", "1")]
    assert parse_retry_budget_header(headers) == 0


def _http_message(*pairs: tuple[str, str]) -> HTTPMessage:
    message = HTTPMessage()
    for key, value in pairs:
        message.add_header(key, value)
    return message


@pytest.mark.parametrize(
    "no_retry_values",
    [("0", "1"), ("1", "0"), ("false", "true"), ("no", "yes"), ("off", "on")],
)
def test_repeated_no_retry_headers_any_true_wins_in_both_orders(
    no_retry_values: tuple[str, str],
) -> None:
    pairs = [("X-Bridge-Retry-Budget", "2")]
    pairs += [("X-Bridge-No-Retry", v) for v in no_retry_values]
    assert parse_retry_budget_header(_http_message(*pairs)) == 0


def test_repeated_no_retry_headers_mixed_case_names() -> None:
    message = _http_message(
        ("x-bridge-no-retry", "0"),
        ("X-BRIDGE-NO-RETRY", "1"),
        ("X-Bridge-Retry-Budget", "2"),
    )
    assert parse_retry_budget_header(message) == 0


@pytest.mark.parametrize("value", ["maybe", "0, 1", "1, 0", "false,true", " 0 , x "])
def test_ambiguous_or_comma_joined_no_retry_value_is_fail_closed(value: str) -> None:
    message = _http_message(
        ("X-Bridge-No-Retry", value), ("X-Bridge-Retry-Budget", "2")
    )
    assert parse_retry_budget_header(message) == 0


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "0, false"])
def test_all_falsy_no_retry_headers_keep_budget_authoritative(value: str) -> None:
    message = _http_message(
        ("X-Bridge-No-Retry", value),
        ("x-bridge-no-retry", "0"),
        ("X-Bridge-Retry-Budget", "2"),
    )
    assert parse_retry_budget_header(message) == 2


def test_retry_budget_header_without_items_method_is_fail_closed() -> None:
    assert parse_retry_budget_header(None) == 0
    assert parse_retry_budget_header(()) == 0


def test_quota_failover_is_default_off_and_requires_distinct_group() -> None:
    assert not quota_failover_eligibility("account-a", ["account-b"]).eligible
    assert not quota_failover_eligibility(
        "account-a", ["account-a", ""], opt_in_enabled=True
    ).eligible
    result = quota_failover_eligibility(
        "account-a", ["account-a", "account-b"], opt_in_enabled=True
    )
    assert (result.eligible, result.target_quota_group) == (True, "account-b")


@pytest.mark.parametrize(
    ("opt_in", "groups", "expected"),
    [(False, ("a", "b"), ["first"]), (True, ("a", "a"), ["first"]),
     (True, ("a", "b"), ["first", "second"])],
)
def test_working_router_applies_quota_group_opt_in(
    opt_in: bool, groups: tuple[str, str], expected: list[str]
) -> None:
    seen: list[str] = []
    lease = SimpleNamespace(finish=lambda *_: None, close=lambda: None)

    def execute(backend: str, attempt: Any) -> str:
        seen.append(backend)
        if backend == "first":
            attempt.advance(AttemptPhase.SENDING)
            attempt.advance(AttemptPhase.RESPONSE_HEADERS, 429)
            raise RouteRefusal(
                429,
                response_body=b'{"error":{"type":"quota_exhausted","message":"quota reached"}}',
            )
        return "ok"

    ports = SimpleNamespace(ready=lambda _: True, acquire=lambda *_: lease,
        execute=execute, retry_token=lambda: True, cancelled=lambda: False)
    failovers = {
        name: RouteFailover(frozenset({429}), quota_group=group,
            quota_failover_opt_in=opt_in if name == "first" else False)
        for name, group in zip(("first", "second"), groups, strict=True)
    }
    runner = RouteAttemptRunner(("first", "second"), ports,
        RetryBudgetConfig(), lambda: 0.0, failover_by_backend=failovers)
    if len(expected) == 1:
        with pytest.raises(RouteRefusal):
            runner.run()
    else:
        assert runner.run() == "ok"
    assert seen == expected


@pytest.mark.parametrize(
    ("message", "subtype"),
    [
        ("PI_AI_ERROR: interrupted", "unspecified"),
        ("interrupted: client_disconnect", "client_disconnect"),
        ("PI_AI_ERROR timeout", "timeout"),
        ("upstream_interrupted", "upstream_interrupted"),
    ],
)
def test_interrupted_is_terminal_with_causal_subtype(
    message: str, subtype: str
) -> None:
    result = classify_upstream_error(message)
    assert result.retryable is False
    assert result.cancellation_subtype == subtype


def test_transport_retry_requires_replay_proof() -> None:
    message = "socket premature EOF before response"
    assert not classify_upstream_error(message).retryable
    proof = build_replay_proof(0, False, 0, "before_first_byte", True)
    assert classify_upstream_error(message, replay_proof=proof).retryable


def test_authorization_bearer_value_is_fully_redacted() -> None:
    secret = "fake-secret-token"
    result = classify_upstream_error(f"failure Authorization: Bearer {secret}")
    assert result.message == "failure Authorization: Bearer [REDACTED]"
    assert secret not in result.error_body()["message"]


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ('"api_key": "opaque123"', '"api_key": "[REDACTED]"'),
        ('"token": "secret456"', '"token": "[REDACTED]"'),
        ('"authorization": "Basic dXNlcjpwYXNz"', '"authorization": "Basic [REDACTED]"'),
        ("token=opaque-val", "token=[REDACTED]"),
        ("Authorization: Basic dXNlcjpwYXNz", "Authorization: Basic [REDACTED]"),
        ("Authorization: Bearer xyz", "Authorization: Bearer [REDACTED]"),
        ("access_token='opaque'", "access_token='[REDACTED]'"),
        ("x-api-key=opaque", "x-api-key=[REDACTED]"),
    ],
)
def test_secret_fields_keep_diagnostic_prefix(raw: str, safe: str) -> None:
    assert sanitize_error_text(raw) == safe


@pytest.mark.parametrize(
    ("out", "expected"),
    [
        ({"status_code": 429, "headers": {"Retry-After": "4"}}, (429, {"Retry-After": "4"})),
        ({"upstream_status_code": None, "status_code": 429,
          "upstream_headers": None, "headers": {"Retry-After": "4"}},
         (429, {"Retry-After": "4"})),
        ({"upstream_status_code": 503, "status_code": 429,
          "upstream_headers": {"X": "canonical"}, "headers": {"X": "legacy"}},
         (503, {"X": "canonical"})),
    ],
)
def test_extract_upstream_error_meta_fallbacks(
    out: dict[str, object], expected: tuple[object, object]
) -> None:
    assert extract_upstream_error_meta(out) == expected


def test_structured_429_preserves_retry_after_without_quota_wording() -> None:
    result = classify_upstream_error(
        "request rejected", status_code=429, headers={"retry-after": "19"}
    )
    status, _, headers = error_response(result)
    assert (status, headers["Retry-After"]) == (429, "19")


def test_non_quota_error_keeps_legacy_agy_error_shape() -> None:
    result = classify_upstream_error("upstream rejected the request")
    assert (result.http_status, result.type, result.code) == (502, "agy_error", 502)


def test_interrupted_adds_subtype_without_changing_legacy_type() -> None:
    result = classify_upstream_error("PI_AI_ERROR: client_disconnect")
    assert (result.http_status, result.type, result.code) == (502, "agy_error", 502)
    assert result.cancellation_subtype == "client_disconnect"


def test_status_only_429_and_quota_429_have_distinct_failover_contracts() -> None:
    def run(body: bytes, opt_in: bool, groups: tuple[str, str]) -> list[str]:
        seen: list[str] = []
        lease = SimpleNamespace(finish=lambda *_: None, close=lambda: None)
        def execute(backend: str, attempt: Any) -> str:
            seen.append(backend)
            if backend == "first":
                attempt.advance(AttemptPhase.SENDING)
                attempt.advance(AttemptPhase.RESPONSE_HEADERS, 429)
                raise RouteRefusal(429, response_body=body)
            return "ok"
        ports = SimpleNamespace(ready=lambda _: True, acquire=lambda *_: lease,
            execute=execute, retry_token=lambda: True, cancelled=lambda: False)
        failovers = {name: RouteFailover(frozenset({429}), quota_group=group,
            quota_failover_opt_in=opt_in if name == "first" else False)
            for name, group in zip(("first", "second"), groups, strict=True)}
        runner = RouteAttemptRunner(("first", "second"), ports, RetryBudgetConfig(),
            lambda: 0.0, failover_by_backend=failovers)
        try:
            runner.run()
        except RouteRefusal:
            pass
        return seen

    assert run(b"", False, ("", "")) == ["first", "second"]
    quota = b'{"error":{"type":"quota_exhausted","message":"quota reached"}}'
    assert run(quota, False, ("a", "b")) == ["first"]
    assert run(quota, True, ("a", "a")) == ["first"]
    assert run(quota, True, ("", "b")) == ["first"]
    assert run(quota, True, ("a", "b")) == ["first", "second"]


def test_bare_secret_literals_redacted_without_stop_iteration() -> None:
    raw = (
        "upstream failed sk-proj1234567890 ghp_abcdef1234567890 "
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig12345678"
    )
    msg = classify_upstream_error(raw).message
    assert "sk-proj1234567890" not in msg
    assert "ghp_abcdef1234567890" not in msg
    assert "eyJhbGciOiJIUzI1NiJ9" not in msg
    assert msg.count("[REDACTED]") == 3


def test_quoted_secrets_with_escaped_and_nested_quotes_and_spaces() -> None:
    raw = (
        '{"password": "a\'b", "secret": "ab\\"cd"} '
        'password="my secret phrase" authorization="Basic dXNlcjpwYXNz"'
    )
    msg = classify_upstream_error(raw).message
    for leak in ("a'b", 'ab\\"cd', "my secret phrase", "dXNlcjpwYXNz"):
        assert leak not in msg
    assert "Basic [REDACTED]" in msg
    assert msg.count("[REDACTED]") == 4


def test_escaped_nested_json_and_truncated_unclosed_quote_redacted() -> None:
    for raw, leak in (
        (r'{\"password\": \"hunter2\"}', "hunter2"),
        (r'api_key=\"abc123opaque\"', "abc123opaque"),
        ('"token": "truncated_secret_value', "truncated_secret_value"),
        (r"password=\hunter2", "hunter2"),
        (r"password=abc\def", "def"),
    ):
        msg = classify_upstream_error(raw).message
        assert leak not in msg
        assert "[REDACTED]" in msg


def test_quota_body_with_non_429_status_still_enforces_opt_in() -> None:
    lease = SimpleNamespace(handle=object(), finish=lambda *_: None, close=lambda: None)
    quota_body = b'{"error":{"type":"resource_exhausted","message":"quota exceeded"}}'

    def run(opt_in: bool, groups: tuple[str, str]) -> list[str]:
        seen: list[str] = []

        def execute(backend: str, attempt: Any) -> str:
            seen.append(backend)
            if backend == "first":
                attempt.advance(AttemptPhase.SENDING)
                attempt.advance(AttemptPhase.RESPONSE_HEADERS, 503)
                raise RouteRefusal(503, response_body=quota_body)
            return "ok"

        ports = SimpleNamespace(
            ready=lambda _: True, acquire=lambda *_: lease,
            execute=execute, retry_token=lambda: True, cancelled=lambda: False,
        )
        failovers = {
            name: RouteFailover(frozenset({503}), quota_group=group,
                                quota_failover_opt_in=opt_in if name == "first" else False)
            for name, group in zip(("first", "second"), groups, strict=True)
        }
        runner = RouteAttemptRunner(("first", "second"), ports, RetryBudgetConfig(),
                                    lambda: 0.0, failover_by_backend=failovers)
        try:
            runner.run()
        except RouteRefusal:
            pass
        return seen

    assert run(False, ("a", "b")) == ["first"]
    assert run(True, ("a", "a")) == ["first"]
    assert run(True, ("a", "b")) == ["first", "second"]


_QUOTA_402 = b'{"error":{"type":"payment_required","message":"credit exhausted: quota reached"}}'
_QUOTA_403 = b'{"error":{"type":"permission_error","message":"quota exceeded for this account"}}'
_PLAIN_403 = b'{"error":{"type":"permission_error","message":"forbidden"}}'


def _orchestrated_failover(
    status: int, body: bytes, *, opt_in: bool, groups: tuple[str, str] = ("neuralwatt", "opencode-go"),
) -> list[str]:
    """Реальный `RequestRetryOrchestrator` + `_key_failover`: neuralwatt -> opencode-go."""
    from dataclasses import replace

    from core.request_retry_dispatch import _key_failover
    from core.request_retry_orchestrator import RequestRetryOrchestrator
    from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
    from core.resilience import RetryPolicy
    from core.retry_control import RetrySizing, RetryTokenBucket

    failovers = {
        "neuralwatt": RouteFailover(frozenset({402, 403, 429, 503}), quota_group=groups[0],
                                    quota_failover_opt_in=opt_in),
        "opencode-go": RouteFailover(frozenset({402, 403}), quota_group=groups[1]),
    }
    ports = SimpleNamespace(_route_failover=lambda _route, backend: failovers[backend])
    flags = replace(RequestRetryFlags(retry_replay_gate_fix_enabled=True),
                    request_retry_orchestrator_enabled=True, request_retry_failover_enabled=True)
    scope = RequestRetryScope(flags, "/v1/chat/completions", "deepseek-v4.1-flash", "")
    reservation = RetryTokenBucket(RetrySizing(100, .2, 3)).reserve(3, allow_borrow=True)
    runtime = RequestRetryOrchestrator(
        scope, RetryBudgetConfig(), reservation, RetryPolicy(rng=lambda a, b: 0), lambda: False,
        key_failover=lambda a, b, e: _key_failover(ports, object(), a, b, e),
    )
    calls: list[str] = []

    def execute(backend: str) -> None:
        calls.append(backend)
        if backend == "neuralwatt":
            raise RouteRefusal(status, response_body=body)

    try:
        runtime.run(("neuralwatt", "opencode-go"), execute)
    except RouteRefusal:
        pass
    return calls


@pytest.mark.parametrize(("status", "body"), [(402, _QUOTA_402), (403, _QUOTA_403), (429, _QUOTA_403)])
def test_neuralwatt_quota_errors_fail_over_to_opencode_go_with_opt_in(status: int, body: bytes) -> None:
    assert _orchestrated_failover(status, body, opt_in=True) == ["neuralwatt", "opencode-go"]


@pytest.mark.parametrize(("status", "body"), [(402, _QUOTA_402), (403, _QUOTA_403), (429, _QUOTA_403)])
def test_neuralwatt_quota_errors_stay_closed_without_opt_in(status: int, body: bytes) -> None:
    assert _orchestrated_failover(status, body, opt_in=False) == ["neuralwatt"]


def test_neuralwatt_402_does_not_leave_a_shared_quota_group() -> None:
    assert _orchestrated_failover(402, _QUOTA_402, opt_in=True, groups=("a", "a")) == ["neuralwatt"]


def test_plain_403_keeps_existing_auth_semantics_not_quota() -> None:
    # неквотовый 403 не проходит quota-гейт: прежняя key-failover семантика (source != target)
    assert _orchestrated_failover(403, _PLAIN_403, opt_in=False) == ["neuralwatt", "opencode-go"]


def test_compiled_fleet_marks_only_neuralwatt_with_quota_opt_in() -> None:
    import json

    fleet = json.loads((_REPO_ROOT / "fleet.json").read_text(encoding="utf-8"))
    opted = sorted(k for k, v in fleet["backends"].items() if v.get("quota_failover_opt_in") is True)
    assert opted == ["neuralwatt"]


def _real_fleet_backends() -> dict[str, Any]:
    import json

    return json.loads((_REPO_ROOT / "fleet.json").read_text(encoding="utf-8"))["backends"]


def test_compiled_fleet_carries_quota_group_for_quota_failover() -> None:
    backends = _real_fleet_backends()
    assert backends["neuralwatt"]["quota_group"] == "neuralwatt"
    assert backends["opencode-go"]["quota_group"] == "opencode-go"
    for name, entry in backends.items():
        if entry.get("quota_failover_opt_in") is True:
            group = entry.get("quota_group")
            assert isinstance(group, str) and group.strip(), name


def _real_fleet_failovers(*, same_group: bool = False) -> dict[str, RouteFailover]:
    backends = _real_fleet_backends()
    primary = dict(backends["neuralwatt"])
    reserve = dict(backends["opencode-go"])
    if same_group:
        reserve["quota_group"] = primary["quota_group"]
    return {"neuralwatt": failover_from_mapping(primary), "opencode-go": failover_from_mapping(reserve)}


def _real_fleet_chain(failovers: dict[str, RouteFailover]) -> list[str]:
    """`RouteAttemptRunner` на реальных записях fleet: 402 на neuralwatt -> 200 на opencode-go."""
    seen: list[str] = []

    def execute(backend: str, attempt: Any) -> str:
        seen.append(backend)
        if backend == "neuralwatt":
            attempt.advance(AttemptPhase.SENDING)
            attempt.advance(AttemptPhase.RESPONSE_HEADERS, 402)
            raise RouteRefusal(402, response_body=_QUOTA_402)
        return "ok"

    lease = SimpleNamespace(handle=object(), finish=lambda *_: None, close=lambda: None)
    ports = SimpleNamespace(
        ready=lambda _: True, acquire=lambda *_: lease,
        execute=execute, retry_token=lambda: True, cancelled=lambda: False,
    )
    runner = RouteAttemptRunner(("neuralwatt", "opencode-go"), ports, RetryBudgetConfig(),
                                lambda: 0.0, failover_by_backend=failovers)
    try:
        runner.run()
    except RouteRefusal:
        pass
    return seen


def test_real_fleet_records_fail_over_402_from_neuralwatt_to_opencode_go() -> None:
    failovers = _real_fleet_failovers()
    assert (failovers["neuralwatt"].quota_group, failovers["opencode-go"].quota_group) == (
        "neuralwatt", "opencode-go")
    assert failovers["neuralwatt"].quota_failover_opt_in is True
    assert _real_fleet_chain(failovers) == ["neuralwatt", "opencode-go"]


def test_real_fleet_records_with_shared_quota_group_do_not_fail_over() -> None:
    assert _real_fleet_chain(_real_fleet_failovers(same_group=True)) == ["neuralwatt"]


def test_real_fleet_records_work_through_request_retry_orchestrator() -> None:
    from dataclasses import replace

    from core.request_retry_dispatch import _key_failover
    from core.request_retry_orchestrator import RequestRetryOrchestrator
    from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
    from core.resilience import RetryPolicy
    from core.retry_control import RetrySizing, RetryTokenBucket

    def run(failovers: dict[str, RouteFailover]) -> list[str]:
        ports = SimpleNamespace(_route_failover=lambda _route, backend: failovers[backend])
        flags = replace(RequestRetryFlags(retry_replay_gate_fix_enabled=True),
                        request_retry_orchestrator_enabled=True, request_retry_failover_enabled=True)
        scope = RequestRetryScope(flags, "/v1/chat/completions", "deepseek-v4.1-flash", "")
        reservation = RetryTokenBucket(RetrySizing(100, .2, 3)).reserve(3, allow_borrow=True)
        runtime = RequestRetryOrchestrator(
            scope, RetryBudgetConfig(), reservation, RetryPolicy(rng=lambda a, b: 0), lambda: False,
            key_failover=lambda a, b, e: _key_failover(ports, object(), a, b, e),
        )
        calls: list[str] = []

        def execute(backend: str) -> None:
            calls.append(backend)
            if backend == "neuralwatt":
                raise RouteRefusal(402, response_body=_QUOTA_402)

        try:
            runtime.run(("neuralwatt", "opencode-go"), execute)
        except RouteRefusal:
            pass
        return calls

    assert run(_real_fleet_failovers()) == ["neuralwatt", "opencode-go"]
    assert run(_real_fleet_failovers(same_group=True)) == ["neuralwatt"]


def test_failover_from_mapping_strips_quota_group() -> None:
    assert failover_from_mapping({"quota_group": "  grp "}).quota_group == "grp"
    assert failover_from_mapping({"quota_group": 5}).quota_group == ""


_OPT_IN_STATES = [None, False, True]  # None — поле отсутствует (дефолт RouteFailover)


def _failover_chain(status: int, body: bytes, opt_in: bool | None) -> bool:
    from core.request_retry_dispatch import _key_failover

    extra = {} if opt_in is None else {"quota_failover_opt_in": opt_in}
    failovers = {
        "first": RouteFailover(frozenset({status}), quota_group="a", **extra),
        "second": RouteFailover(frozenset({status}), quota_group="b"),
    }
    ports = SimpleNamespace(_route_failover=lambda _route, backend: failovers[backend])
    return _key_failover(ports, object(), "first", "second", RouteRefusal(status, response_body=body))


@pytest.mark.parametrize("opt_in", _OPT_IN_STATES)
def test_402_selects_next_key_only_with_explicit_opt_in(opt_in: bool | None) -> None:
    assert _failover_chain(402, _QUOTA_402, opt_in) is (opt_in is True)
    # 402 без квотных слов тоже закрыт без opt-in
    assert _failover_chain(402, b'{"error":{"message":"payment required"}}', opt_in) is (opt_in is True)


@pytest.mark.parametrize("opt_in", _OPT_IN_STATES)
def test_402_is_in_failover_statuses_but_gated(opt_in: bool | None) -> None:
    from core.request_retry_dispatch import _FAILOVER_STATUS_CODES, _QUOTA_STATUS_CODES, _is_quota_failover

    assert 402 in _FAILOVER_STATUS_CODES and 402 not in _QUOTA_STATUS_CODES
    assert _is_quota_failover(402, "OTHER", opt_in=opt_in is True) is (opt_in is True)


def test_402_absent_from_route_statuses_does_not_fail_over() -> None:
    failovers = {"first": RouteFailover(frozenset({403, 429}), quota_group="a", quota_failover_opt_in=True),
                 "second": RouteFailover(frozenset({402}), quota_group="b")}
    from core.request_retry_dispatch import _key_failover

    ports = SimpleNamespace(_route_failover=lambda _route, backend: failovers[backend])
    assert _key_failover(ports, object(), "first", "second", RouteRefusal(402, response_body=_QUOTA_402)) is False


@pytest.mark.parametrize("opt_in", _OPT_IN_STATES)
def test_401_403_429_semantics_are_unchanged_by_the_402_gate(opt_in: bool | None) -> None:
    assert _failover_chain(401, b'{"error":{"message":"bad key"}}', opt_in) is True
    assert _failover_chain(403, _PLAIN_403, opt_in) is True
    assert _failover_chain(403, _QUOTA_403, opt_in) is (opt_in is True)
    assert _failover_chain(429, _QUOTA_403, opt_in) is (opt_in is True)
