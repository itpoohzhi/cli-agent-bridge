"""Muse session retention, invalidation, identity, and concurrency regressions."""

from __future__ import annotations

import gc
import importlib
import json
import threading
import weakref
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from adapters.stdio_drivers.muse_driver import MuseMspDriver
from adapters.stdio_drivers.muse_session_lifecycle import (
    MuseRetainingDriver,
    MuseSessionLifecycleStore,
    SessionKey,
)


class Handle:
    """Weak-referenceable resident handle with identity-based equality."""

    def __init__(
        self,
        generation: int = 0,
        *,
        slot_id: str | None = None,
        pid: int | None = None,
    ) -> None:
        self.generation = generation
        self.ephemeral = False
        if slot_id is not None:
            self.slot_id = slot_id
        if pid is not None:
            self.pid = pid


def context(**updates: object) -> dict[str, object]:
    result: dict[str, object] = {
        "conversation_key": "conversation",
        "principal_hash": "principal",
        "tracker_action": "full",
    }
    result.update(updates)
    return result


def key(handle_id: str = "handle", generation: int = 0) -> SessionKey:
    return SessionKey(handle_id, generation, "", "", "principal|", "conversation")


def active_plan(driver: MuseRetainingDriver, handle: Handle) -> object:
    return driver._in_flight[driver._handle_id(handle)][1]


def find_adapter_symbol(name: str) -> object:
    """Find public bridge entry points without depending on their module layout."""
    import adapters

    root = Path(adapters.__file__).parent
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if f"class {name}" not in source and f"def {name}(" not in source:
            continue
        relative = path.relative_to(root).with_suffix("")
        parts = relative.parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        module = importlib.import_module(".".join(("adapters", *parts)))
        symbol = getattr(module, name, None)
        if symbol is not None:
            return symbol
    raise AssertionError(f"Could not locate bridge symbol {name}")


def test_standard_turn_commits_only_after_successful_teardown() -> None:
    driver = MuseRetainingDriver()
    handle = Handle()
    first = context()
    with (
        patch.object(MuseMspDriver, "prepare_turn", return_value=True) as prepare,
        patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True) as leave,
    ):
        assert driver.prepare_turn(handle, first)
        plan = active_plan(driver, handle)
        assert plan.start_new
        assert driver.lifecycle._sessions == {}
        assert driver.perform_turn_teardown(handle, first)
        assert driver._in_flight == {}
        second = context(tracker_action="delta")
        assert driver.prepare_turn(handle, second)
        retained = active_plan(driver, handle)
        assert retained.sid == plan.sid
        assert not retained.start_new
        assert not retained.require_full_prompt
        assert driver.perform_turn_teardown(handle, second)
        assert prepare.call_count == 1
        leave.assert_not_called()


def test_generation_change_encodes_full_history_in_new_session() -> None:
    driver = MuseRetainingDriver()
    handle = Handle(slot_id="slot-gen", pid=1001, generation=0)
    first = context()
    with (
        patch.object(MuseMspDriver, "prepare_turn", return_value=True),
        patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True) as leave,
    ):
        assert driver.prepare_turn(handle, first)
        plan = active_plan(driver, handle)
        assert plan.start_new is True
        first_sid = plan.sid
        first_payload = driver.encode_turn("FACT-991", first)
        assert b"FACT-991" in first_payload
        assert driver.perform_turn_teardown(handle, first)

        handle.generation += 1
        ctx = context()
        assert driver.prepare_turn(handle, ctx)
        plan = active_plan(driver, handle)
        assert plan.start_new is False
        assert plan.sid == first_sid
        assert leave.call_count == 0
        payload = driver.encode_turn("DELTA_TURN_2", ctx)
        assert b"DELTA_TURN_2" in payload
        assert driver.perform_turn_teardown(handle, ctx)

        respawned = Handle(slot_id="slot-gen", pid=2002, generation=0)
        second = context(_full_prompt_fallback="FULL HISTORY: FACT-991")
        assert driver.prepare_turn(respawned, second)
        plan = active_plan(driver, respawned)
        assert plan.start_new is True
        assert plan.sid != first_sid
        payload = driver.encode_turn("DELTA_ONLY", second)
        assert b"turn/start" in payload
        assert b"FULL HISTORY: FACT-991" in payload
        assert b"DELTA_ONLY" not in payload
        assert plan.sid.encode() in payload
        assert leave.call_count == 0


def test_generation_rollback_starts_new_session() -> None:
    driver = MuseRetainingDriver()
    handle = Handle(slot_id="slot-gen", pid=1001, generation=1)
    first = context()
    with (
        patch.object(MuseMspDriver, "prepare_turn", return_value=True),
        patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True) as leave,
    ):
        assert driver.prepare_turn(handle, first)
        first_sid = active_plan(driver, handle).sid
        driver.encode_turn("FACT-991", first)
        assert driver.perform_turn_teardown(handle, first)
        assert leave.call_count == 0

        handle.generation = 0
        second = context(_full_prompt_fallback="FULL HISTORY: FACT-991")
        assert driver.prepare_turn(handle, second)
        plan = active_plan(driver, handle)
        assert plan.start_new is True
        assert plan.sid != first_sid
        assert leave.call_count == 1
        assert leave.call_args.args[1]["_msp_session_id"] == first_sid


def test_failed_prepare_never_commits_or_reuses_sid() -> None:
    driver = MuseRetainingDriver()
    handle = Handle()
    failed = context()
    with (
        patch.object(MuseMspDriver, "prepare_turn", side_effect=[False, True]) as prepare,
        patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True),
    ):
        assert not driver.prepare_turn(handle, failed)
        failed_sid = prepare.call_args.args[1]["_msp_session_id"]
        driver.perform_turn_teardown(handle, failed)
        assert driver.lifecycle._sessions == {}
        assert driver._in_flight == {}
        assert driver.prepare_turn(handle, context(tracker_action="delta"))
        plan = active_plan(driver, handle)
        assert plan.start_new
        assert plan.require_full_prompt
        assert plan.sid != failed_sid


@pytest.mark.parametrize("failure", ["abort", "cancel", "teardown"])
def test_failed_turn_invalidates_and_requires_full_prompt(failure: str) -> None:
    driver = MuseRetainingDriver()
    handle = Handle()
    first = context()
    with (
        patch.object(MuseMspDriver, "prepare_turn", return_value=True),
        patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True) as leave,
        patch.object(MuseMspDriver, "build_cancel_payload", return_value=b"cancel"),
    ):
        assert driver.prepare_turn(handle, first)
        assert driver.perform_turn_teardown(handle, first)
        failed = context(tracker_action="delta")
        assert driver.prepare_turn(handle, failed)
        old_sid = active_plan(driver, handle).sid
        if failure == "abort":
            driver.abort_turn(failed, handle)
        elif failure == "cancel":
            assert driver.build_cancel_payload() == b"cancel"
        failed["_turn_ok"] = False
        assert driver.perform_turn_teardown(handle, failed)
        assert driver.lifecycle._sessions == {}
        assert driver._in_flight == {}
        assert leave.call_args.args[1]["_msp_session_id"] == old_sid
        assert leave.call_args.args[1]["_turn_ok"] is False
        assert driver.prepare_turn(handle, context(tracker_action="delta"))
        plan = active_plan(driver, handle)
        assert plan.start_new
        assert plan.require_full_prompt
        assert plan.sid != old_sid


@pytest.mark.parametrize("ephemeral", [False, True])
def test_immutable_mapping_context_uses_exact_session_id(ephemeral: bool) -> None:
    driver = MuseRetainingDriver()
    handle = Handle()
    ctx = MappingProxyType(context(ephemeral=ephemeral, zero_canon=ephemeral))
    with (
        patch.object(MuseMspDriver, "prepare_turn", return_value=True) as prepare,
        patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True) as leave,
    ):
        assert driver.prepare_turn(handle, ctx)
        plan = active_plan(driver, handle)
        assert prepare.call_args.args[1]["_msp_session_id"] == plan.sid
        assert plan.sid.encode() in driver.encode_turn("hello", ctx)
        assert driver.perform_turn_teardown(handle, ctx)
        assert "_msp_session_id" not in ctx
        if ephemeral:
            assert plan.leave_after_turn
            assert leave.call_args.args[1]["_msp_session_id"] == plan.sid
            assert driver.lifecycle.drain() == []
        else:
            leave.assert_not_called()
            assert driver.prepare_turn(handle, ctx)
            assert active_plan(driver, handle).sid == plan.sid
            assert not active_plan(driver, handle).start_new


def test_gc_handle_tokens_do_not_alias_and_generation_zero_retains() -> None:
    driver = MuseRetainingDriver()
    handle = Handle(0)
    old_token = driver._handle_id(handle)
    assert driver._handle_id(handle) == old_token
    reference = weakref.ref(handle)
    del handle
    gc.collect()
    assert reference() is None

    replacements = [Handle(0) for _ in range(256)]
    tokens = {driver._handle_id(item) for item in replacements}
    assert len(tokens) == len(replacements)
    assert old_token not in tokens

    store = MuseSessionLifecycleStore()
    valid = key(generation=0)
    plan = store.plan_turn(valid, ephemeral=False)
    assert store.commit_turn(valid, plan, ok=True) is None
    assert not store.plan_turn(valid, ephemeral=False).start_new

    invalid = key(generation=-1)
    first = store.plan_turn(invalid, ephemeral=False)
    store.commit_turn(invalid, first, ok=True)
    second = store.plan_turn(invalid, ephemeral=False, tracker_action="delta")
    assert second.start_new
    assert second.require_full_prompt
    assert second.sid != first.sid


def test_concurrent_plan_and_drain_never_returns_a_previously_drained_sid() -> None:
    store = MuseSessionLifecycleStore()
    workers = 4
    rounds = 100
    ready = threading.Barrier(workers + 1, timeout=10.0)
    drained = threading.Barrier(workers + 1, timeout=10.0)
    checked = threading.Barrier(workers + 1, timeout=10.0)
    retired: set[str] = set()

    def worker(index: int) -> None:
        session_key = key(f"handle-{index}")
        for _ in range(rounds):
            plan = store.plan_turn(session_key, ephemeral=False)
            store.commit_turn(session_key, plan, ok=True)
            ready.wait()
            drained.wait()
            after = store.plan_turn(session_key, ephemeral=False)
            assert after.start_new
            assert after.sid not in retired
            checked.wait()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(worker, index) for index in range(workers)]
        for _ in range(rounds):
            ready.wait()
            retired.update(store.drain())
            drained.wait()
            checked.wait()
        for future in futures:
            future.result(timeout=10.0)
    assert store.drain() == []


def test_protocol_registration_controls_resolved_driver() -> None:
    from adapters.stdio_drivers import resolve_pool_and_driver
    from core.stdio_resident.rpc_drivers import register_protocol_driver

    class CustomDriver(MuseRetainingDriver):
        pass

    try:
        register_protocol_driver("msp-v1", CustomDriver)
        resolved = resolve_pool_and_driver("msp-v1")
        assert any(
            value is CustomDriver or isinstance(value, CustomDriver)
            for value in resolved
        )
    finally:
        register_protocol_driver("msp-v1", MuseRetainingDriver)


def test_ephemeral_envelope_overrides_hostile_context_and_isolates_principals(
    monkeypatch,
) -> None:
    from adapters.stdio_resident_adapter import StdioResidentAdapter
    from core.stdio_resident.config import StdioPoolConfig
    captured: list[dict[str, object]] = []
    hostile = {
        "ephemeral": False,
        "zero_canon": False,
        "conversation_key": "shared",
        "principal_hash": "const",
    }

    def execute_turn(*args: object, **kwargs: object) -> MagicMock:
        candidates = [*args, *kwargs.values()]
        options = next(
            candidate
            for candidate in candidates
            if isinstance(getattr(candidate, "extra_turn_context", None), Mapping)
        )
        captured.append(dict(options.extra_turn_context))
        return MagicMock()

    adapter = object.__new__(StdioResidentAdapter)
    adapter.id = "muse"
    adapter._protocol = "msp-v1"
    adapter._hmac_secret = b"k"
    adapter._require_auth = False
    adapter._options = {}
    adapter._driver_config = {}
    adapter._config = StdioPoolConfig()
    adapter._driver = MuseRetainingDriver()
    adapter._session_manager = SimpleNamespace()
    adapter._runtime = SimpleNamespace(execute_turn=execute_turn)
    adapter._sync_protocol = lambda: "msp-v1"
    adapter._cli_argv = ["muse"]
    monkeypatch.setattr(
        "adapters.stdio_resident_adapter.stream_assembled_deltas",
        lambda *args, **kwargs: iter(()),
    )

    for principal in ("principal-a", "principal-b"):
        envelope = SimpleNamespace(
            identity=SimpleNamespace(
                ephemeral=True,
                principal_hash=principal,
                scoped_session_id="shared",
            ),
            review_profile="zero-canon",
            emulate_tools=False,
            messages=[],
        )
        monkeypatch.setattr(
            "adapters.stdio_resident_runtime.build_resident_envelope_from_chat",
            lambda *args, envelope=envelope, **kwargs: (envelope, "FULL"),
        )
        list(adapter.execute_chat({
            "model": "muse-ember-1.0",
            "messages": [{"role": "user", "content": "hi"}],
            "turn_context": dict(hostile),
        }))
        assert len(captured) == (1 if principal == "principal-a" else 2)
        assert captured[-1]["ephemeral"] is True
        assert captured[-1]["zero_canon"] is True
        assert captured[-1]["conversation_key"] == ""
        assert captured[-1]["principal_hash"] == principal

    driver = MuseRetainingDriver()
    handle = Handle()
    session_ids: list[str] = []
    with (
        patch.object(MuseMspDriver, "prepare_turn", return_value=True),
        patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True) as leave,
    ):
        for ctx in (captured[0], captured[0], captured[1]):
            assert driver.prepare_turn(handle, ctx)
            plan = active_plan(driver, handle)
            assert plan.start_new
            assert plan.leave_after_turn
            session_ids.append(plan.sid)
            assert driver.perform_turn_teardown(handle, ctx)
            assert leave.call_args.args[1]["_msp_session_id"] == plan.sid
            assert driver.lifecycle._sessions == {}
    assert len(set(session_ids)) == 3


def test_base_teardown_sends_session_leave_with_stop_true() -> None:
    """Exercise the real leave encoder while replacing transport I/O."""

    class FakeHandle:
        def __init__(self) -> None:
            self.written: list[bytes] = []

        def write(self, data: bytes) -> None:
            self.written.append(data)

        def read_line(self, timeout_s: float = 0.0) -> tuple[bool, str | None]:
            return False, None

        def is_alive(self) -> bool:
            return True

    driver = MuseMspDriver()
    handle = FakeHandle()
    sid = "00000000-0000-7000-8000-000000000001"
    driver.perform_turn_teardown(handle, {"_msp_session_id": sid}, timeout_s=0.01)

    messages = [
        json.loads(line)
        for line in b"".join(handle.written).decode("utf-8").splitlines()
        if line.strip()
    ]
    assert any(
        message.get("jsonrpc") == "2.0"
        and message.get("method") == "session/leave"
        and message.get("params", {}).get("sessionId") == sid
        and message.get("params", {}).get("stop") is True
        for message in messages
    )


def test_rw001_immutable_mapping_abort_and_cancel_leave_once() -> None:
    for cancel in (False, True):
        driver = MuseRetainingDriver()
        handle = Handle()
        ctx = MappingProxyType({"conversation_key": "conv-rw001"})
        with (
            patch.object(MuseMspDriver, "prepare_turn", return_value=True),
            patch.object(
                MuseMspDriver, "perform_turn_teardown", return_value=True
            ) as leave,
            patch.object(
                MuseMspDriver, "build_cancel_payload", return_value=b"cancel"
            ),
        ):
            assert driver.prepare_turn(handle, ctx)
            plan = active_plan(driver, handle)
            if cancel:
                assert driver.build_cancel_payload() == b"cancel"
            else:
                driver.abort_turn(ctx, handle)
            driver.perform_turn_teardown(handle, ctx)

            assert leave.call_count == 1
            assert leave.call_args.args[1]["_msp_session_id"] == plan.sid
            assert driver.lifecycle.drain() == []

            assert driver.prepare_turn(handle, ctx)
            next_plan = active_plan(driver, handle)
            assert next_plan.start_new
            assert next_plan.sid != plan.sid
            driver.abort_turn(ctx, handle)
            driver.perform_turn_teardown(handle, ctx)


def test_f011_adapter_early_close_and_midturn_error_do_not_retain(
    monkeypatch,
) -> None:
    from adapters.stdio_resident_adapter import StdioResidentAdapter
    from core.stdio_resident.config import StdioPoolConfig

    for midturn_error in (False, True):
        driver = MuseRetainingDriver()
        handle = Handle()
        started_sids: list[str] = []

        def execute_turn(*args, **kwargs):
            options = next(
                value
                for value in (*args, *kwargs.values())
                if hasattr(value, "extra_turn_context")
            )

            def raw_stream():
                try:
                    assert driver.prepare_turn(handle, options.extra_turn_context)
                    started_sids.append(active_plan(driver, handle).sid)
                    yield "chunk"
                    if midturn_error:
                        raise RuntimeError("midturn")
                finally:
                    driver.perform_turn_teardown(handle, options.extra_turn_context)

            return raw_stream()

        adapter = object.__new__(StdioResidentAdapter)
        adapter.id = "muse"
        adapter._protocol = "msp-v1"
        adapter._hmac_secret = b"k"
        adapter._require_auth = False
        adapter._options = {}
        adapter._driver_config = {}
        adapter._config = StdioPoolConfig()
        adapter._driver = driver
        adapter._session_manager = SimpleNamespace()
        adapter._runtime = SimpleNamespace(execute_turn=execute_turn)
        adapter._sync_protocol = lambda: "msp-v1"
        adapter._cli_argv = ["muse"]

        envelope = SimpleNamespace(
            identity=SimpleNamespace(
                ephemeral=False,
                principal_hash="p-f011",
                scoped_session_id="conv-f011",
            ),
            emulate_tools=False,
            messages=[],
        )
        monkeypatch.setattr(
            "adapters.stdio_resident_runtime.build_resident_envelope_from_chat",
            lambda *args, envelope=envelope, **kwargs: (envelope, "FULL"),
        )
        monkeypatch.setattr(
            "adapters.stdio_resident_adapter.stream_assembled_deltas",
            lambda raw_stream, *args, **kwargs: raw_stream,
        )

        with (
            patch.object(MuseMspDriver, "prepare_turn", return_value=True),
            patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True),
        ):
            gen = adapter.execute_chat({
                "model": "muse-ember-1.0",
                "messages": [{"role": "user", "content": "hi"}],
            })
            if midturn_error:
                with pytest.raises(RuntimeError, match="midturn"):
                    list(gen)
            else:
                next(gen)
                gen.close()

            assert len(started_sids) == 1
            assert driver.lifecycle.drain() == []
            next_ctx = context(
                conversation_key="conv-f011",
                principal_hash="p-f011",
                tracker_action="delta",
            )
            assert driver.prepare_turn(handle, next_ctx)
            next_plan = active_plan(driver, handle)
            assert next_plan.start_new
            assert next_plan.sid != started_sids[0]
            driver.abort_turn(next_ctx, handle)
            driver.perform_turn_teardown(handle, next_ctx)


def test_f013_fresh_sid_delta_always_requires_full_prompt() -> None:
    store = MuseSessionLifecycleStore()
    ephemeral_plan = store.plan_turn(
        key(), ephemeral=True, tracker_action="delta"
    )
    assert ephemeral_plan.start_new is True
    assert ephemeral_plan.require_full_prompt is True

    new_thread_plan = store.plan_turn(
        key(), ephemeral=False, new_thread=True, tracker_action="delta"
    )
    assert new_thread_plan.start_new is True
    assert new_thread_plan.require_full_prompt is True

    empty_key = SessionKey("handle", 0, "", "", "principal|", "")
    empty_plan = store.plan_turn(empty_key, ephemeral=False, tracker_action="delta")
    assert empty_plan.start_new is True
    assert empty_plan.require_full_prompt is True

    driver = MuseRetainingDriver()
    handle = Handle()
    with (
        patch.object(MuseMspDriver, "prepare_turn", return_value=True),
        patch.object(MuseMspDriver, "perform_turn_teardown", return_value=True),
    ):
        first_ctx = context()
        assert driver.prepare_turn(handle, first_ctx)
        first_sid = active_plan(driver, handle).sid
        assert driver.perform_turn_teardown(handle, first_ctx)

        delta_ctx = context(tracker_action="delta")
        assert driver.prepare_turn(handle, delta_ctx)
        retained_plan = active_plan(driver, handle)
        assert retained_plan.sid == first_sid
        assert retained_plan.start_new is False
        assert retained_plan.require_full_prompt is False
        assert driver.perform_turn_teardown(handle, delta_ctx)

        for flag in ("ephemeral", "new_thread"):
            fresh_ctx = context(
                **{
                    flag: True,
                    "tracker_action": "delta",
                    "_full_prompt_fallback": "FULL_PREFIX_PAYLOAD",
                }
            )
            assert driver.prepare_turn(handle, fresh_ctx)
            fresh_plan = active_plan(driver, handle)
            assert fresh_plan.start_new is True
            assert fresh_plan.require_full_prompt is True
            payload = driver.encode_turn("DELTA_ONLY", fresh_ctx)
            messages = [
                json.loads(line)
                for line in payload.decode("utf-8").splitlines()
                if line.strip()
            ]
            wire = json.dumps(messages)
            assert "FULL_PREFIX_PAYLOAD" in wire
            assert "DELTA_ONLY" not in wire
            assert driver.perform_turn_teardown(handle, fresh_ctx)
