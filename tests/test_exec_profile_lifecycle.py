"""Проверки свежего процесса, отзыва до эффекта, attach и очереди cwd."""
from __future__ import annotations
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false
import json
import threading
from http import HTTPStatus
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch
import pytest
from core.exec_profile_config import ExecProfileConfigStore, hash_bearer_key
from core.exec_profile_dispatch import apply_exec_plan_to_ctx, serve_native_with_exec
from core.exec_profile_host import ExecProfileService
from core.exec_profile_cwd import inspect_exec_cwd
from core.exec_profile_sessions import ExecBusyError, ExecSessionRegistry, ExecTurnLease
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import PreDispatchResidentError, ResidentTurnOptions
from core.stdio_resident.runtime_wire import _send_turn_input
from tests.test_exec_profile_cwd import safe_root as safe_root  # noqa: F401
from tests.test_exec_profile_http import Harness, _error, _run, _wire, harness as harness  # noqa: F401
from tests.test_exec_profile_sessions import plan, wait_for_count
from tests.test_resident_runtime import _env

@dataclass(frozen=True, slots=True)
class Scenario:
    service: ExecProfileService
    lease: ExecTurnLease
    runtime: ResidentBridgeRuntime
    envelope: ResidentTurnEnvelope
    options: ResidentTurnOptions
    pool: Any
    config_path: Path

def _write_config(path: Path, epoch: str) -> None:
    grant = {"grant_id": epoch, "allowed_profiles": ["ro", "coder", "direct-full"],
             "allowed_cwd_roots": [str(path.parent)]}
    _ = path.write_text(json.dumps({"schema_version": "1.0", "grants": {hash_bearer_key("test-key"): grant}}))
    path.chmod(0o600)

@pytest.fixture
def scenario(monkeypatch: pytest.MonkeyPatch, safe_root: Path) -> Scenario:
    path = safe_root / "operator.json"
    _write_config(path, "first")
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_PATH", str(path))
    # Доверие родителей ФС проверяется отдельным набором; содержимое читается реально.
    service = ExecProfileService(ExecProfileConfigStore(trusted_parent_check=False))
    snapshot = service.load_snapshot()
    assert snapshot.valid
    execution = replace(plan(), canonical_cwd=str(safe_root), grant_id="first", config_generation=snapshot.generation)
    lease = service.acquire_lease(execution)
    pool = Mock()
    pool.idle_binding.return_value = None
    pool.acquire.return_value = SimpleNamespace(slot_id="slot", lease_id="slot-lease", handle=Mock(generation=0))
    def stream_turn(*_: object) -> Iterator[DecodedChunk]:
        yield DecodedChunk(text="done", is_terminal=True)
    driver = SimpleNamespace(stream_turn=stream_turn)
    runtime = ResidentBridgeRuntime(pool, driver, SimpleNamespace(max_slots=2))
    envelope = replace(_env(), secret=b"s" * 32, exec_plan=execution, cwd_norm=str(safe_root))
    options = ResidentTurnOptions(lambda: ["unused-cli"], extra_turn_context={"_exec_lease": lease, "_exec_service": service})
    return Scenario(service, lease, runtime, envelope, options, pool, path)

@pytest.mark.parametrize("profile", ["coder", "ro", "direct-full"])
def test_explicit_turns_never_reuse_warm_process(scenario: Scenario, profile: str) -> None:
    s = scenario
    s.service.release_lease(s.lease)
    execution = replace(s.lease.plan, requested_profile=profile, effective_profile=profile, requires_cwd_lock=profile != "ro")
    envelope = replace(s.envelope, secret=b"s" * 32, exec_plan=execution)
    for _ in range(2):
        lease = s.service.acquire_lease(execution)
        opts = replace(s.options, extra_turn_context={"_exec_lease": lease, "_exec_service": s.service})
        try:
            assert list(s.runtime.execute_turn(envelope, opts))[-1].text == "done"
        finally:
            s.service.release_lease(lease)
    assert s.pool.acquire.call_count == len(range(2))
    assert all(call.kwargs["is_ephemeral"] is True for call in s.pool.acquire.call_args_list)

@pytest.mark.parametrize("change", ["generation", "revoke", "malformed"])
def test_changed_grant_denies_before_slot_spawn(scenario: Scenario, change: str) -> None:
    s = scenario
    if change == "generation":
        _write_config(s.config_path, "second")
    elif change == "revoke":
        _ = s.service.revoke_all("operator-revoked")
    else:
        _ = s.config_path.write_text("{")
    with pytest.raises(PreDispatchResidentError, match="exec_profile_forbidden") as error:
        _ = list(s.runtime.execute_turn(s.envelope, s.options))
    assert error.value.http_status == HTTPStatus.FORBIDDEN
    s.pool.acquire.assert_not_called()
    s.pool.acquire.return_value.handle.write.assert_not_called()

@pytest.mark.parametrize("change", ["generation", "revoke"])
def test_changed_grant_denies_immediately_before_write(scenario: Scenario, change: str) -> None:
    s = scenario
    handle = Mock(generation=1)
    driver = SimpleNamespace(encode_turn=Mock(return_value=b"USER-TURN"))
    if change == "generation":
        _write_config(s.config_path, "second")
    else:
        _ = s.service.revoke_all("revoked-before-write")
    with pytest.raises(PreDispatchResidentError, match="exec_profile_forbidden") as error:
        _send_turn_input(driver, handle, "hello", dict(s.options.extra_turn_context or {}), 1.0)
    assert error.value.http_status == HTTPStatus.FORBIDDEN
    handle.write.assert_not_called()
    assert s.lease.phase == "AUTHORIZED"

def test_symlink_swap_denies_before_spawn(scenario: Scenario) -> None:
    s = scenario
    root = s.config_path.parent
    project, target = root / "project", root / "target"
    project.mkdir()
    target.mkdir()
    envelope = replace(s.envelope, secret=b"s" * 32, exec_plan=replace(s.lease.plan, canonical_cwd=str(project)))
    s.service.release_lease(s.lease)
    assert envelope.exec_plan is not None
    lease = s.service.acquire_lease(envelope.exec_plan)
    project.rmdir()
    project.symlink_to(target, target_is_directory=True)
    options = replace(s.options, extra_turn_context={"_exec_lease": lease, "_exec_service": s.service})
    try:
        with pytest.raises(PreDispatchResidentError):
            _ = list(s.runtime.execute_turn(envelope, options))
        s.pool.acquire.assert_not_called()
        s.pool.acquire.return_value.handle.write.assert_not_called()
    finally:
        s.service.release_lease(lease)

@pytest.mark.parametrize("through_dispatch", [False, True])
@pytest.mark.parametrize("failure", [EOFError, OSError])
def test_effect_before_write_and_failure_has_no_replay(
    scenario: Scenario,
    failure: type[Exception],
    through_dispatch: bool,
) -> None:
    s = scenario
    handle = s.pool.acquire.return_value.handle
    handle.generation = 0
    canary: list[bytes] = []
    def write(payload: bytes) -> None:
        assert s.lease.phase == "POSSIBLE_EFFECT"
        assert not s.lease.can_replay
        canary.append(payload)
        raise failure("после частичной записи")
    handle.write.side_effect = write
    s.runtime._driver = SimpleNamespace(encode_turn=Mock(return_value=b"USER-TURN"))
    handler = SimpleNamespace(_exec_lease=s.lease, server=SimpleNamespace(_exec_profiles=s.service))
    route = SimpleNamespace(handler=handler)
    serve = Mock(side_effect=lambda: list(s.runtime.execute_turn(s.envelope, s.options)))
    with pytest.raises(failure):
        if through_dispatch:
            serve_native_with_exec(route, {"attached_existing": False}, serve)
        else:
            serve()
    serve.assert_called_once()
    handle.write.assert_called_once()
    assert canary == [b"USER-TURN"]
    assert s.lease.phase == "UNKNOWN" and not s.lease.can_replay
    assert s.pool.release.call_args.kwargs["cancel"] is True

@pytest.mark.parametrize("field", ["requested_turn_id", "resume_turn_id"])
@pytest.mark.parametrize("scope", [None, "foreign-scope"])
def test_attach_requires_server_scope(field: str, scope: str | None) -> None:
    handler = Mock()
    host = Mock()
    host.TURN_MANAGER.get_turn.return_value = SimpleNamespace(exec_authorization_scope=scope)
    route = SimpleNamespace(handler=handler, host=host)
    assert not apply_exec_plan_to_ctx(route, {field: "old-turn", "authorization_scope": "scope"}, plan())
    status, error = handler._send.call_args.args
    assert status == HTTPStatus.FORBIDDEN and error["error"]["code"] == "exec_profile_forbidden"
    handler._serve_resilient.assert_not_called()

@pytest.mark.parametrize("profile", ["coder", "direct-full"])
def test_same_cwd_serializes_actual_dispatch(profile: str) -> None:
    registry = ExecSessionRegistry()
    first = registry.acquire(plan())
    events: list[str] = ["first-start"]
    entered = threading.Event()
    def second_turn() -> None:
        lease = registry.acquire(plan(profile))
        try:
            events.append("second-start")
            entered.set()
            assert lease.mark_possible_effect()
            events.append("second-end")
        finally:
            registry.release(lease)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(second_turn)
        wait_for_count(registry, 2)
        assert not entered.is_set()
        events.append("first-end")
        registry.release(first)
        pending.result(timeout=2)
    assert events == ["first-start", "first-end", "second-start", "second-end"]
    assert registry.active_leases_snapshot() == ()

def test_ro_dispatches_overlap() -> None:
    registry = ExecSessionRegistry()
    overlap = threading.Barrier(2)
    def reader() -> None:
        lease = registry.acquire(plan("ro"))
        try:
            assert lease.mark_possible_effect()
            _ = overlap.wait(timeout=2)
            assert len(registry.active_leases_snapshot()) == overlap.parties
            _ = overlap.wait(timeout=2)
        finally:
            registry.release(lease)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(reader) for _ in range(2)]
        for future in pending:
            future.result(timeout=3)
    assert registry.active_leases_snapshot() == ()

@pytest.mark.parametrize("waiters", [0, 1])
def test_cwd_queue_denies_before_user_turn(waiters: int) -> None:
    registry = ExecSessionRegistry(max_cwd_waiters=waiters, cwd_wait_timeout_s=0)
    first = registry.acquire(plan())
    write = Mock()
    try:
        with pytest.raises(ExecBusyError, match="exec_busy"):
            lease = registry.acquire(plan())
            write()
            registry.release(lease)
        write.assert_not_called()
        assert registry.active_leases_snapshot() == ((first.lease_id, "grant", "AUTHORIZED"),)
    finally:
        registry.release(first)

def test_cwd_queue_exhaustion_is_503_before_native_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "1")
    snapshot = replace(harness.load.return_value, cwd_wait_timeout_s=0)
    harness.load.return_value = snapshot
    first = harness.service.acquire_lease(replace(plan(), canonical_cwd="/canonical/project"))
    try:
        _run(harness, _wire(harness, {"model": "test"}, (("X-Exec-Profile", "coder"),)))
        _error(harness, 503, "exec_busy")
        assert len(harness.service.sessions.active_leases_snapshot()) == 1
    finally:
        harness.service.release_lease(first)

@pytest.mark.parametrize("failure", [OSError, RuntimeError])
@pytest.mark.parametrize("exec_mode", [False, True])
def test_stream_failure_after_dispatch_propagates(scenario: Scenario, failure: type[Exception], exec_mode: bool) -> None:
    s = scenario
    def stream_turn(*_: object) -> Iterator[DecodedChunk]:
        if exec_mode:
            assert s.lease.mark_possible_effect()
        chunk = DecodedChunk(text="partial")
        setattr(chunk, "dispatched", True)
        yield chunk
        raise failure("stream failed after dispatch")
    s.runtime._driver = SimpleNamespace(stream_turn=stream_turn)
    envelope = s.envelope if exec_mode else replace(s.envelope, secret=b"s" * 32, exec_plan=None)
    options = s.options if exec_mode else replace(s.options, extra_turn_context={})
    with patch.object(s.lease.__class__, "mark_completed") as completed:
        with pytest.raises(failure, match="stream failed after dispatch"):
            _ = list(s.runtime.execute_turn(envelope, options))
        completed.assert_not_called()
    if exec_mode:
        assert s.lease.phase == "UNKNOWN" and not s.lease.can_replay
    assert s.pool.release.call_args.kwargs["cancel"] is True

@pytest.mark.parametrize("profile", ["ro", "coder", "direct-full"])
@pytest.mark.parametrize("restriction", ["outside", "sensitive"])
def test_spawn_rechecks_current_cwd_policy(scenario: Scenario, monkeypatch: pytest.MonkeyPatch, profile: str, restriction: str) -> None:
    s = scenario
    snap = s.service.load_snapshot()
    grant = next(iter(snap.grants.values()))
    roots = (str(s.config_path.parent / "elsewhere"),) if restriction == "outside" else grant.allowed_cwd_roots
    snap = replace(snap, grants={"current": replace(grant, allowed_cwd_roots=roots)},
                   sensitive_roots=(str(s.config_path.parent),) if restriction == "sensitive" else ())
    execution = replace(s.lease.plan, effective_profile=profile)
    s.service.release_lease(s.lease)
    lease = s.service.acquire_lease(execution)
    options = replace(s.options, extra_turn_context={"_exec_lease": lease, "_exec_service": s.service})
    monkeypatch.setattr(s.service, "load_snapshot", Mock(side_effect=[s.service.load_snapshot(), snap]))
    envelope = replace(s.envelope, secret=b"s" * 32, exec_plan=execution)
    code = "cwd_outside_roots" if restriction == "outside" else "sensitive_cwd"
    with patch("core.stdio_resident.resident_runtime.inspect_exec_cwd", wraps=inspect_exec_cwd) as inspect:
        with pytest.raises(PreDispatchResidentError, match=code) as error:
            _ = list(s.runtime.execute_turn(envelope, options))
        check = inspect.call_args.args[0]
        assert (check.profile, check.allowed_cwd_roots, check.sensitive_roots) == (profile, roots, snap.sensitive_roots)
        assert inspect.call_args.kwargs == {"keep_dir_fd": False}
    assert error.value.http_status == HTTPStatus.BAD_REQUEST
    s.pool.acquire.assert_not_called()
