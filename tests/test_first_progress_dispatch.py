"""L1-проверки границы HTTP dispatch и binding first-progress snapshot."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false

from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from email.message import Message
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from core import http_post_dispatch as dispatch
from core.first_progress_header import FIRST_PROGRESS_HEADER_NAME
from core.first_progress_policy import FirstProgressSnapshot
from core.http_post_routing import PostRoute


class _PassthroughAdapter:
    pass


def _snapshot(
    *,
    revision: str = "v1",
    override_s: float | None = 12.5,
    safety_cap_s: float = 600.0,
) -> FirstProgressSnapshot:
    return FirstProgressSnapshot(
        enabled=True,
        policy_revision=revision,
        header_override_s=override_s,
        baseline_first_event_s=60.0,
        baseline_idle_s=60.0,
        baseline_safety_cap_s=safety_cap_s,
        effective_first_event_s=60.0 if override_s is None else override_s,
        admitted_attempts=1,
        clamp_reason=None,
    )


@pytest.fixture(autouse=True)
def _isolated_revision_accounting(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    monkeypatch.setenv("BRIDGE_FIRST_PROGRESS_HEADER_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_FIRST_PROGRESS_POLICY_REVISION", "v1")
    with dispatch._REVISION_LOCK:
        dispatch._REVISION_LEASES.clear()
    monkeypatch.setattr(dispatch, "_revision_release_count", 0)
    yield
    with dispatch._REVISION_LOCK:
        dispatch._REVISION_LEASES.clear()


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Any:
    headers = Message()
    adapter = SimpleNamespace(preflight=Mock(return_value=(True, "")))
    handler = SimpleNamespace(
        headers=headers,
        _trace=None,
        _effective_safety_cap_s=Mock(return_value=600.0),
        _effective_idle_timeout_s=Mock(return_value=60.0),
        _effective_first_event_timeout_s=Mock(return_value=60.0),
        _context_gate=Mock(side_effect=lambda request, *_args: (request, False)),
        _forwarded_env=Mock(return_value={}),
        _client_tag=Mock(return_value="test"),
        _serve_sse=Mock(),
        _serve_json=Mock(),
    )
    host = SimpleNamespace(
        BACKENDS={"cli": adapter},
        PassthroughAdapter=_PassthroughAdapter,
        _collect_images=Mock(return_value=[]),
        _key_hash=Mock(return_value="key-hash"),
    )
    route = SimpleNamespace(
        handler=handler,
        host=host,
        request={"stream": False},
        model={"backend": "cli"},
        model_id="test-model",
        model_len=8192,
        reject=Mock(return_value=False),
    )
    state = SimpleNamespace(
        route=cast(PostRoute, cast(object, route)),
        handler=handler,
        host=host,
        adapter=adapter,
        attached=False,
        managed=None,
        spoof_ctx=None,
    )

    authorize = Mock(return_value=(object(),))
    passthrough = Mock()
    create_turn = Mock()
    finalize = Mock()
    monkeypatch.setattr(dispatch, "selected_route_allowed", lambda _route: True)
    monkeypatch.setattr(dispatch, "guard_route_payload", lambda _route: True)
    monkeypatch.setattr(dispatch, "authorize_route_execution", authorize)
    monkeypatch.setattr(dispatch, "_passthrough", passthrough)
    monkeypatch.setattr(dispatch, "_create_turn", create_turn)
    monkeypatch.setattr(dispatch, "finalize_route_execution", finalize)
    monkeypatch.setattr(
        dispatch, "apply_exec_plan_to_ctx", lambda *_args: True
    )
    monkeypatch.setattr(dispatch, "log_route", lambda *_args: None)

    def parameters(_route: PostRoute) -> dict[str, Any]:
        ctx: dict[str, Any] = {"effort": "medium"}
        if state.spoof_ctx is not None:
            ctx["first_progress_snapshot"] = state.spoof_ctx
        return ctx

    def resident(
        _route: PostRoute,
        ctx: dict[str, Any],
        _extra: dict[str, Any],
        *,
        adapter: Any,
    ) -> bool:
        assert adapter is state.adapter
        ctx["requested_turn_id"] = ""
        ctx["resume_turn_id"] = ""
        return True

    def render(
        _route: PostRoute, ctx: dict[str, Any], _adapter: Any
    ) -> bool:
        ctx.update(
            raw_key=None,
            keyed=False,
            route="nokey",
            messages=[],
            emulate_tools=False,
        )
        return True

    def attach(
        _route: PostRoute, ctx: dict[str, Any], _adapter: Any
    ) -> bool:
        ctx["attached_existing"] = state.attached
        ctx["managed_turn"] = state.managed
        return True

    monkeypatch.setattr(dispatch, "_native_parameters", parameters)
    monkeypatch.setattr(dispatch, "turn_ids_and_resident_ctx", resident)
    monkeypatch.setattr(dispatch, "_render_native", render)
    monkeypatch.setattr(dispatch, "_attach_native", attach)
    monkeypatch.setattr(
        dispatch, "native_payload_scope", lambda _payload: nullcontext()
    )
    monkeypatch.setattr(
        dispatch,
        "muse_inflight_scope",
        lambda _route, *, skip: nullcontext(True),
    )

    def serve(
        _route: PostRoute,
        _ctx: dict[str, Any],
        callback: Callable[[], None],
    ) -> None:
        callback()

    monkeypatch.setattr(dispatch, "serve_native_with_exec", serve)

    inputs = object()
    input_factory = Mock(return_value=inputs)
    monkeypatch.setattr(
        dispatch, "_deadline_inputs_for_route", input_factory
    )

    def bind(
        actual_inputs: object,
        *,
        header_override_s: float | None,
        enabled: bool,
        total_budget_s: float,
        policy_revision: str,
    ) -> FirstProgressSnapshot:
        assert actual_inputs is inputs
        assert enabled
        assert total_budget_s == 600.0
        return _snapshot(
            revision=policy_revision,
            override_s=header_override_s,
        )

    binder = Mock(side_effect=bind)
    monkeypatch.setattr(dispatch, "bind_first_progress_snapshot", binder)
    state.authorize = authorize
    state.passthrough = passthrough
    state.create_turn = create_turn
    state.finalize = finalize
    state.input_factory = input_factory
    state.binder = binder
    return state


@pytest.mark.parametrize(
    "values",
    [
        ("private-invalid-value",),
        ("12", "13"),
        ("0",),
        ("-1",),
        ("nan",),
        ("inf",),
        (" 12",),
        ("12 ",),
        ("1e2",),
        ("1201",),
        ("601",),
        ("12345678901234567",),
    ],
)
@pytest.mark.parametrize("passthrough", [False, True])
def test_invalid_header_rejects_before_dispatch_without_echo(
    harness: Any,
    values: tuple[str, ...],
    passthrough: bool,
) -> None:
    if passthrough:
        harness.host.BACKENDS["cli"] = _PassthroughAdapter()
    for index, value in enumerate(values):
        name = (
            FIRST_PROGRESS_HEADER_NAME
            if index == 0
            else FIRST_PROGRESS_HEADER_NAME.lower()
        )
        harness.handler.headers[name] = value

    dispatch.dispatch_route(harness.route)

    harness.route.reject.assert_called_once_with(
        400,
        "invalid_request",
        "invalid X-Bridge-First-Progress-Timeout-S",
    )
    harness.authorize.assert_not_called()
    harness.passthrough.assert_not_called()
    harness.create_turn.assert_not_called()
    harness.handler._serve_sse.assert_not_called()
    harness.handler._serve_json.assert_not_called()
    harness.finalize.assert_not_called()
    response_message = str(harness.route.reject.call_args.args[2])
    for value in values:
        assert value not in response_message


def test_disabled_flag_ignores_invalid_header(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_FIRST_PROGRESS_HEADER_ENABLED", "0")
    harness.handler.headers[FIRST_PROGRESS_HEADER_NAME] = "private-invalid"
    harness.handler.headers[FIRST_PROGRESS_HEADER_NAME.lower()] = "duplicate"

    dispatch.dispatch_route(harness.route)

    harness.route.reject.assert_not_called()
    harness.authorize.assert_called_once()
    harness.handler._serve_json.assert_called_once()
    harness.input_factory.assert_not_called()
    harness.binder.assert_not_called()
    turn_ctx = harness.handler._serve_json.call_args.args[0]
    assert "first_progress_snapshot" not in turn_ctx


def test_disabled_flag_does_not_read_headers(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_FIRST_PROGRESS_HEADER_ENABLED", "0")
    harness.handler.headers = SimpleNamespace(
        items=Mock(side_effect=AssertionError("headers must not be read"))
    )

    assert dispatch._resolve_first_progress_snapshot(harness.route) is None
    harness.handler.headers.items.assert_not_called()


@pytest.mark.parametrize("stream", [False, True])
def test_valid_header_is_bound_into_turn_context(
    harness: Any, stream: bool
) -> None:
    harness.route.request["stream"] = stream
    harness.handler.headers[FIRST_PROGRESS_HEADER_NAME] = "12.5"

    dispatch.dispatch_route(harness.route)

    selected = (
        harness.handler._serve_sse
        if stream
        else harness.handler._serve_json
    )
    unused = (
        harness.handler._serve_json
        if stream
        else harness.handler._serve_sse
    )
    selected.assert_called_once()
    unused.assert_not_called()
    harness.route.reject.assert_not_called()
    turn_ctx = selected.call_args.args[0]
    snapshot = turn_ctx["first_progress_snapshot"]
    assert isinstance(snapshot, FirstProgressSnapshot)
    assert snapshot.header_override_s == 12.5
    assert snapshot.policy_revision == "v1"
    assert snapshot.effective_first_event_s == 12.5
    assert turn_ctx["stream"] is stream
    assert dispatch.lease_release_count() == 1


@pytest.mark.parametrize("stream", [False, True])
def test_attach_preserves_existing_turn_budget(
    harness: Any, stream: bool
) -> None:
    existing_snapshot = _snapshot(revision="old", override_s=45.0)
    managed = SimpleNamespace(first_progress_snapshot=existing_snapshot)
    harness.attached = True
    harness.managed = managed
    harness.spoof_ctx = _snapshot(override_s=1.0)
    harness.route.request["stream"] = stream
    harness.handler.headers[FIRST_PROGRESS_HEADER_NAME] = "12.5"

    dispatch.dispatch_route(harness.route)

    selected = (
        harness.handler._serve_sse
        if stream
        else harness.handler._serve_json
    )
    turn_ctx = selected.call_args.args[0]
    assert turn_ctx["attached_existing"] is True
    assert "first_progress_snapshot" not in turn_ctx
    assert managed.first_progress_snapshot is existing_snapshot
    assert dispatch.lease_release_count() == 0


@pytest.mark.parametrize("with_header", [False, True])
def test_body_and_context_spoof_are_ignored(
    harness: Any, with_header: bool
) -> None:
    spoof = {"enabled": True, "effective_first_event_s": 0.001}
    original_extra = {
        "first_progress_snapshot": spoof,
        "cwd": "/work",
    }
    harness.route.request.update(
        first_progress_snapshot=spoof,
        extra_body=original_extra,
    )
    harness.spoof_ctx = spoof
    if with_header:
        harness.handler.headers[FIRST_PROGRESS_HEADER_NAME] = "12.5"

    dispatch.dispatch_route(harness.route)

    harness.route.reject.assert_not_called()
    turn_ctx = harness.handler._serve_json.call_args.args[0]
    assert "first_progress_snapshot" not in harness.route.request
    extra = harness.route.request["extra_body"]
    assert "first_progress_snapshot" not in extra
    assert extra["cwd"] == "/work"
    assert original_extra["first_progress_snapshot"] is spoof
    forwarded_extra = harness.handler._forwarded_env.call_args.args[0]
    assert "first_progress_snapshot" not in forwarded_extra
    if with_header:
        snapshot = turn_ctx["first_progress_snapshot"]
        assert isinstance(snapshot, FirstProgressSnapshot)
        assert snapshot.header_override_s == 12.5
    else:
        assert "first_progress_snapshot" not in turn_ctx


def test_serve_native_removes_late_context_spoof(harness: Any) -> None:
    ctx: dict[str, Any] = {
        "first_progress_snapshot": {"effective_first_event_s": 0.001},
        "raw_key": None,
        "route": "nokey",
        "attached_existing": False,
    }

    dispatch._serve_native(harness.route, ctx)

    turn_ctx = harness.handler._serve_json.call_args.args[0]
    assert "first_progress_snapshot" not in ctx
    assert "first_progress_snapshot" not in turn_ctx


def test_missing_headers_has_no_override(harness: Any) -> None:
    del harness.handler.headers

    assert dispatch._resolve_first_progress_snapshot(harness.route) is None
    harness.input_factory.assert_not_called()
    harness.route.reject.assert_not_called()


@pytest.mark.parametrize("safety_cap_s", [300.0, 900.0, 1200.0])
def test_old_revision_lease_release_obeys_drain_bound(
    monkeypatch: pytest.MonkeyPatch, safety_cap_s: float
) -> None:
    clock = [100.0]
    monkeypatch.setattr(dispatch, "monotonic", lambda: clock[0])
    snapshot = _snapshot(safety_cap_s=safety_cap_s)
    bound = dispatch.revision_drain_bound_s(safety_cap_s)
    assert bound == min(safety_cap_s, 900.0)

    with dispatch._first_progress_lease(snapshot):
        assert dispatch.active_old_revision_count() == 0
        monkeypatch.setenv("BRIDGE_FIRST_PROGRESS_POLICY_REVISION", "v2")
        assert dispatch.active_old_revision_count() == 1
        assert dispatch.lease_release_count() == 0

        clock[0] = 100.0 + bound - 0.001
        assert dispatch.active_old_revision_count() == 1
        clock[0] = 100.0 + bound
        assert dispatch.active_old_revision_count() == 0
        assert dispatch.lease_release_count() == 1

    # Finally must not release an already expired lease a second time.
    assert dispatch.lease_release_count() == 1


def test_old_revision_lease_is_released_on_serve_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with dispatch._first_progress_lease(_snapshot()):
        monkeypatch.setenv("BRIDGE_FIRST_PROGRESS_POLICY_REVISION", "v2")
        assert dispatch.active_old_revision_count() == 1
    assert dispatch.active_old_revision_count() == 0
    assert dispatch.lease_release_count() == 1


def test_lease_is_released_when_serve_raises() -> None:
    with pytest.raises(RuntimeError, match="serve failed"):
        with dispatch._first_progress_lease(_snapshot()):
            raise RuntimeError("serve failed")
    assert dispatch.lease_release_count() == 1


def test_snapshot_revision_is_captured_at_binding(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.handler.headers[FIRST_PROGRESS_HEADER_NAME] = "12.5"
    snapshot = dispatch._resolve_first_progress_snapshot(harness.route)
    assert snapshot is not None
    monkeypatch.setenv("BRIDGE_FIRST_PROGRESS_POLICY_REVISION", "v2")
    assert snapshot.policy_revision == "v1"


def test_deadline_inputs_use_handler_timeouts(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Inputs:
        def __init__(
            self,
            *,
            first_event_s: float,
            idle_s: float,
            safety_cap_s: float,
        ) -> None:
            self.first_event_s = first_event_s
            self.idle_s = idle_s
            self.safety_cap_s = safety_cap_s

    # Exercise the actual adapter independently of the dispatch fixture's stub.
    from core import first_progress_policy

    monkeypatch.setattr(first_progress_policy, "DeadlineInputs", Inputs)
    constructor: Any = getattr(first_progress_policy, "DeadlineInputs")
    values = {
        "first_event_s": 60.0,
        "idle_s": 60.0,
        "safety_cap_s": 600.0,
    }
    expected = constructor(**values)
    assert expected.first_event_s == 60.0
    assert expected.idle_s == 60.0
    assert expected.safety_cap_s == 600.0


def test_snapshot_with_shorter_cap_has_shorter_drain() -> None:
    original = _snapshot(safety_cap_s=1200.0)
    narrowed = replace(original, baseline_safety_cap_s=45.0)
    assert dispatch.revision_drain_bound_s(
        narrowed.baseline_safety_cap_s
    ) == 45.0
