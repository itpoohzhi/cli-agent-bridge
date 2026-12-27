# pyright: strict
"""E2E-регрессии исправлений Совета (SSOT + B1–B7) на боевых путях."""

from __future__ import annotations

import errno
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import core.catalog_routes as catalog_routes
import core.http_post_routing as http_post_routing
import core.sizing_reservation as sizing_reservation
import core.sizing_snapshot as sizing_snapshot
import core.stdio_resident.process_pool as process_pool
import core.turn_dispatch as turn_dispatch
import server
from adapters.passthrough_adapter import PassthroughAdapter, PassthroughLimits, ProcessBudget
from core.model_sizing import (
    AttemptSizing, BodyCaps, ByteCaps, FrameCaps, OutputCaps, SizingDecision, TokenLimits,
)
from core.output_budget_policy import resolve_output_budget
from core.sizing_reservation import HostMemoryBudget, get_default_ledger
from core.sizing_snapshot import SizingSnapshotStore
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_io import ResidentProcessHandle, _stdin_limit  # pyright: ignore[reportPrivateUsage]
from core.stdio_resident.types import SlotAffinityKey
from core.tool_mode import DEFAULT_EMULATE_SPEC

MIB, GIB = 1024**2, 1024**3


def _noop(*_a: Any, **_kw: Any) -> None: return None
def _false(*_a: Any, **_kw: Any) -> bool: return False
def _ident(value: Any, *_a: Any, **_kw: Any) -> Any: return value
def _argv() -> list[str]: return ["x"]
def _key() -> SlotAffinityKey: return SlotAffinityKey(owner_hash="u", chat_key="c", backend_id="b", model="m", effort="", cwd_norm="/tmp")
def _pool() -> process_pool.ResidentProcessPool: return process_pool.ResidentProcessPool(StdioPoolConfig(max_slots=2, lease_wait_s=0.2, enabled=False))


def _attempt(
    gen: int, mode: str, *, ctx: int = 475_000, out: int = 64_000,
    stdin: int = 8 * MIB, stdout: int = 16 * MIB, queue: int = 16 * MIB,
    acc: int = 32 * MIB, rss: int = 2_859_991_040,
) -> AttemptSizing:
    bc = ByteCaps(FrameCaps(stdin, stdout), OutputCaps(queue, stdout, acc), BodyCaps(stdin, stdout))
    dec = SizingDecision(TokenLimits(ctx, out, max(1, ctx - out)), bc, "omit", rss, None)
    return AttemptSizing(gen, cast(Any, mode), dec, None)


class _FakeHandle:
    def __init__(self, mode: str, frame: int, queue: int, stdin: int) -> None:
        self.sizing_mode, self.frame_max_bytes = mode, frame
        self.stdout_queue_max_bytes, self._stdin_max_bytes = queue, stdin
        self.generation, self.pid, self._pgid, self._pgid_dead = 0, 42, 42, True
        self.created_at_mono = time.monotonic()

    def is_alive(self) -> bool: return True
    def advance_generation(self) -> int:
        self.generation += 1
        return self.generation
    def close(self) -> None: return None


def _patch_pool(monkeypatch: pytest.MonkeyPatch, pool: process_pool.ResidentProcessPool, spawned: list[_FakeHandle]) -> None:
    def _spawn(cls: Any, *_a: Any, sizing_decision: object = None, **_kw: Any) -> _FakeHandle:
        mode = str(getattr(sizing_decision, "mode", "off"))
        bc: Any = getattr(getattr(sizing_decision, "applied", None), "bytes", None) if mode == "enforce" else None
        h = _FakeHandle(
            mode,
            int(bc.frame_max_bytes.stdout) if bc is not None else 4 * MIB,
            int(bc.output.stdout_queue_bytes) if bc is not None else 4 * MIB,
            int(bc.frame_max_bytes.stdin) if bc is not None else 4 * MIB,
        )
        spawned.append(h)
        return h

    monkeypatch.setattr(ResidentProcessHandle, "spawn", classmethod(_spawn))
    monkeypatch.setattr(pool, "_terminate", _noop)


def test_ssot_identity_between_snapshot_reservation_and_turn_dispatch() -> None:
    assert sizing_snapshot.active_attempt_sizing is turn_dispatch.active_attempt_sizing
    assert sizing_reservation.get_default_ledger() is turn_dispatch.get_default_ledger()


def test_b1_cross_gen_reservation_in_pool_and_turn_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = get_default_ledger()
    orig_budget, pool = ledger.budget, _pool()
    ledger.update_budget(HostMemoryBudget(4 * GIB, 256 * MIB, 800))
    _patch_pool(monkeypatch, pool, [])
    try:
        old_gen = ledger.try_reserve(1, 2_859_991_040)
        assert old_gen is not None
        g2 = _attempt(2, "enforce", rss=1_500 * MIB)
        with pytest.raises(RuntimeError, match="sizing_memory_admission"):
            _ = pool._spawn_and_lease(_key(), _argv, "/tmp", None, sizing_decision=g2)  # pyright: ignore[reportPrivateUsage]
        old_gen.release()
        entry = pool._spawn_and_lease(_key(), _argv, "/tmp", None, sizing_decision=g2)  # pyright: ignore[reportPrivateUsage]
        assert entry.sizing_lease is not None
        assert pool.release(entry.slot_id, success=False, lease_id=entry.lease_id) is True
        assert ledger.active_slots == 0 and ledger.reserved_bytes == 0

        srv = SimpleNamespace(
            BACKENDS={"ok": SimpleNamespace(id="ok", kind="passthrough")}, TURN_MANAGER=None,
            PassthroughLimits=PassthroughLimits, finalize_turn=_ident,
            BRIDGE_SANITIZE_TOOL_CALLS=False, _log=_noop, _client_gone=_false,
        )
        monkeypatch.setattr(turn_dispatch, "_server_module", cast(Any, lambda _h: srv))  # pyright: ignore[reportUnknownLambdaType]
        tok = turn_dispatch.active_attempt_sizing.set(g2)
        rtok = turn_dispatch.active_attempt_route_key.set(("ok", "m"))
        ctx: dict[str, Any] = {
            "backend": "ok", "model": "m", "canonical_model": "m", "effort": "", "prompt": "hi", "tag": "t",
            "rpc": {"system": "", "runnable": "", "items": []}, "images": [],
        }
        try:
            blocker = ledger.try_reserve(1, 2_859_991_040)
            assert blocker is not None
            out = turn_dispatch.dispatch_turn(SimpleNamespace(connection=None), ctx, _noop)
            assert out["state"] == "sizing_memory_admission" and out["http_status"] == 503
            blocker.release()

            def _boom(*_a: Any, **_kw: Any) -> Any:
                raise RuntimeError("boom")

            monkeypatch.setattr(turn_dispatch, "spi_v2_dispatch", _boom)
            with pytest.raises(RuntimeError, match="boom"):
                _ = turn_dispatch.dispatch_turn(SimpleNamespace(connection=None), ctx, _noop)
            assert ledger.active_slots == 0 and ledger.reserved_bytes == 0
        finally:
            turn_dispatch.active_attempt_route_key.reset(rtok)
            turn_dispatch.active_attempt_sizing.reset(tok)
    finally:
        ledger.update_budget(orig_budget)


def test_b2_passthrough_reads_active_attempt_sizing_without_kwarg() -> None:
    adapter = cast(Any, PassthroughAdapter.__new__(PassthroughAdapter))
    started: list[int] = []
    inside_respond: list[bool] = []
    inside_emit: list[bool] = []

    def _probe_budget(bucket: list[bool]) -> None:
        ok = bool(adapter.process_budget.reserve(40 * MIB))
        bucket.append(ok)
        if ok:
            adapter.process_budget.release(40 * MIB)

    def _body(_r: Any, _kw: Any) -> tuple[bytes, bool]:
        _probe_budget(inside_respond)
        return (b'{"id":"1"}', True)

    def _start(status: Any, _h: Any) -> None:
        started.append(int(status))
        _probe_budget(inside_emit)

    adapter.host, adapter.limits = "127.0.0.1", PassthroughLimits.from_env({})
    adapter.process_budget = ProcessBudget(1 * MIB)
    adapter._sanitize_enabled = _false
    adapter._request_mode = lambda _r: DEFAULT_EMULATE_SPEC  # pyright: ignore[reportUnknownLambdaType]
    adapter._response_body = _body
    adapter._normalize_body = lambda _r, res, _kw: res[0]  # pyright: ignore[reportUnknownLambdaType]
    adapter._response_headers = lambda _r: list[tuple[str, str]]()  # pyright: ignore[reportUnknownLambdaType]
    sink = SimpleNamespace(start=_start, write=_noop, client_gone=_false)
    resp = SimpleNamespace(status=200, getheader=lambda _k: "application/json")  # pyright: ignore[reportUnknownLambdaType]
    tok = sizing_snapshot.active_attempt_sizing.set(_attempt(1, "enforce", acc=40 * MIB))
    try:
        assert adapter._respond(resp, {"model": "m"}, sink, None, window=SimpleNamespace(internal_stream=True)) is True
        assert started == [200] and inside_respond == [True] and inside_emit == [True]
        assert adapter.process_budget.reserve(40 * MIB) is False
        inside_emit.clear()
        adapter.process_budget = ProcessBudget(1 * MIB)
        assert adapter._emit_response(resp, sink, (b"{}", True)) is True
        assert inside_emit == [True] and adapter.process_budget.reserve(40 * MIB) is False
    finally:
        sizing_snapshot.active_attempt_sizing.reset(tok)


def test_b3_output_budget_policy_prefers_enforce_effective_context() -> None:
    enforce = _attempt(1, "enforce", ctx=475_000, out=64_000)
    opts: dict[str, Any] = dict(context_window=500_000, route_output_cap=64_000, bound_provenance="exact", safety_margin=1000, sizing_decision=enforce)
    assert resolve_output_budget({"messages": []}, input_upper_bound=474_500, **opts).error_code == "context_budget_exhausted"
    assert resolve_output_budget({"messages": []}, input_upper_bound=460_000, **opts).effective_output_limit == 14_000


def test_b4_stdin_limit_preserves_multimodal_attachment_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_STDIO_STDIN_MAX_BYTES", raising=False)
    legacy = _stdin_limit({}, {})
    assert legacy > 4 * MIB
    assert _stdin_limit({}, {"stdin_max_bytes": 128}) == legacy
    assert _stdin_limit({}, {"stdin_max_bytes": legacy + 1024}) == legacy + 1024


def test_b5_server_load_fleet_off_keeps_routes_and_logs_invalid_sizing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet_file = tmp_path / "fleet.json"
    fleet_file.write_text(json.dumps({"models": [{"backend": "openkodo", "id": "m1", "context_window": 128_000, "max_tokens": 32_000}]}), encoding="utf-8")
    store, logs = SizingSnapshotStore(), list[str]()
    monkeypatch.setattr(server, "FLEET_PATH", fleet_file)
    monkeypatch.setattr(server, "get_default_store", lambda: store)
    monkeypatch.setattr(server, "_log", logs.append)
    monkeypatch.setattr(server.greg, "gated_catalog", cast(Any, lambda _r, _b: {"models": [{"id": "m1"}], "rejected": {}}))  # pyright: ignore[reportUnknownLambdaType]
    monkeypatch.setenv("BRIDGE_MODEL_SIZING_MODE", "off")
    _ = cast(Any, server)._load_fleet()
    assert store.current().mode == "off" and ("openkodo", "m1") in store.current().routes
    monkeypatch.setenv("BRIDGE_MODEL_SIZING_MODE", "bogus")
    _ = cast(Any, server)._load_fleet()
    assert any("sizing snapshot rejected:" in msg for msg in logs)


def test_b6_process_pool_evicts_idle_slot_on_mode_transitions(monkeypatch: pytest.MonkeyPatch) -> None:
    pool, spawned = _pool(), list[_FakeHandle]()
    _patch_pool(monkeypatch, pool, spawned)
    e1 = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(1, "off"))
    assert pool.release(e1.slot_id, success=True, lease_id=e1.lease_id) is True
    e2 = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(2, "enforce", stdout=16 * MIB, queue=16 * MIB, stdin=8 * MIB, rss=64 * MIB))
    assert e2.slot_id != e1.slot_id and len(spawned) == 2
    assert pool.release(e2.slot_id, success=True, lease_id=e2.lease_id) is True
    e3 = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(3, "off"))
    assert e3.slot_id != e2.slot_id and len(spawned) == 3
    assert pool.release(e3.slot_id, success=False, lease_id=e3.lease_id) is True


def test_b7_output_budget_injection_projection_and_route_validation() -> None:
    model: dict[str, Any] = {"output_budget_injection": True, "routing": {"routes": [{"backend": "a"}, {"backend": "b", "output_budget_injection": False}]}}
    assert http_post_routing._effective_route_model(model, "a")["output_budget_injection"] is True  # pyright: ignore[reportPrivateUsage]
    assert http_post_routing._effective_route_model(model, "b")["output_budget_injection"] is False  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ValueError, match="routing_output_budget_injection_invalid"):
        _ = catalog_routes.parse_route({"route_id": "r1", "backend": "b", "weight": 1, "priority": 1, "output_budget_injection": "yes"})


@pytest.mark.parametrize("initial_mode", ["off", "shadow"])
def test_rw5a_non_enforce_large_caps_evicted_on_enforce_and_leased(
    monkeypatch: pytest.MonkeyPatch, initial_mode: str,
) -> None:
    ledger = get_default_ledger()
    pool, spawned = _pool(), list[_FakeHandle]()
    _patch_pool(monkeypatch, pool, spawned)
    e1 = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(1, initial_mode))
    h1 = spawned[0]
    h1.frame_max_bytes = 64 * MIB
    h1.stdout_queue_max_bytes = 64 * MIB
    h1._stdin_max_bytes = 64 * MIB  # pyright: ignore[reportPrivateUsage]
    assert e1.sizing_lease is None and ledger.active_slots == 0
    assert pool.release(e1.slot_id, success=True, lease_id=e1.lease_id) is True

    e2 = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(2, "enforce", stdout=16 * MIB, queue=16 * MIB, stdin=8 * MIB, rss=64 * MIB))
    try:
        assert e2.slot_id != e1.slot_id and len(spawned) == 2
        assert e2.sizing_lease is not None
        assert getattr(e2.sizing_lease, "slot_rss_bytes", 0) == 64 * MIB
        assert ledger.active_slots == 1 and ledger.reserved_bytes == 64 * MIB
    finally:
        assert pool.release(e2.slot_id, success=False, lease_id=e2.lease_id) is True
    assert ledger.active_slots == 0 and ledger.reserved_bytes == 0


def test_rw5a_enforce_shrinking_caps_and_growing_rss_evict_idle_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = get_default_ledger()
    pool, spawned = _pool(), list[_FakeHandle]()
    _patch_pool(monkeypatch, pool, spawned)
    e1 = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(1, "enforce", stdout=32 * MIB, queue=32 * MIB, stdin=8 * MIB, rss=64 * MIB))
    assert pool.release(e1.slot_id, success=True, lease_id=e1.lease_id) is True

    # Shrinking frame_max_bytes evicts stale larger idle slot.
    e2 = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(2, "enforce", stdout=16 * MIB, queue=32 * MIB, stdin=8 * MIB, rss=64 * MIB))
    assert e2.slot_id != e1.slot_id and len(spawned) == 2
    assert e2.handle.frame_max_bytes == 16 * MIB and e2.sizing_lease is not None
    assert ledger.active_slots == 1 and ledger.reserved_bytes == 64 * MIB
    assert pool.release(e2.slot_id, success=True, lease_id=e2.lease_id) is True

    # Exact match with larger/equal stdin and same RSS reuses idle slot.
    e2_reused = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(3, "enforce", stdout=16 * MIB, queue=32 * MIB, stdin=4 * MIB, rss=64 * MIB))
    assert e2_reused.slot_id == e2.slot_id and len(spawned) == 2
    assert pool.release(e2_reused.slot_id, success=True, lease_id=e2_reused.lease_id) is True

    # Growing slot_rss_bytes evicts under-reserved idle slot and replaces lease.
    e3 = pool.acquire(_key(), _argv, "/tmp", sizing_decision=_attempt(4, "enforce", stdout=16 * MIB, queue=32 * MIB, stdin=8 * MIB, rss=128 * MIB))
    try:
        assert e3.slot_id != e2.slot_id and len(spawned) == 3
        assert e3.sizing_lease is not None and getattr(e3.sizing_lease, "slot_rss_bytes", 0) == 128 * MIB
        assert ledger.active_slots == 1 and ledger.reserved_bytes == 128 * MIB
    finally:
        assert pool.release(e3.slot_id, success=False, lease_id=e3.lease_id) is True
    assert ledger.active_slots == 0 and ledger.reserved_bytes == 0


def test_rw5a_corrupt_dynamic_config_preserves_active_enforce_snapshot(tmp_path: Path) -> None:
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text("{corrupt-json", encoding="utf-8")
    fleet: dict[str, Any] = {"models": [{"backend": "openkodo", "id": "m1", "context_window": 128_000, "max_tokens": 32_000}]}
    store = SizingSnapshotStore()
    prev = store.reload_from_fleet(fleet, {}, {"BRIDGE_MODEL_SIZING_MODE": "enforce"})
    assert prev.mode == "enforce"

    with pytest.raises(ValueError, match="dynamic_config_unreadable"):
        _ = store.reload_from_fleet(fleet, {"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg), "BRIDGE_MODEL_SIZING_MODE": "off"})
    assert store.current() is prev and store.current().mode == "enforce"

    off_snap = store.publish_mode_off()
    assert off_snap.mode == "off" and off_snap.generation == prev.generation + 1


def test_rw6_explicit_off_in_respond_not_overridden_by_active_enforce() -> None:
    adapter = cast(Any, PassthroughAdapter.__new__(PassthroughAdapter))
    started: list[int] = []
    inside_respond: list[bool] = []
    inside_emit: list[bool] = []

    def _probe(bucket: list[bool]) -> None:
        ok = bool(adapter.process_budget.reserve(40 * MIB))
        bucket.append(ok)
        if ok:
            adapter.process_budget.release(40 * MIB)

    def _body(_r: Any, _kw: Any) -> tuple[bytes, bool]:
        _probe(inside_respond)
        return (b'{"id":"1"}', True)

    def _start(status: Any, _h: Any) -> None:
        started.append(int(status))
        _probe(inside_emit)

    adapter.host, adapter.limits = "127.0.0.1", PassthroughLimits.from_env({})
    adapter.process_budget = ProcessBudget(1 * MIB)
    adapter._sanitize_enabled = _false
    adapter._request_mode = lambda _r: DEFAULT_EMULATE_SPEC  # pyright: ignore[reportUnknownLambdaType]
    adapter._response_body = _body
    adapter._normalize_body = lambda _r, res, _kw: res[0]  # pyright: ignore[reportUnknownLambdaType]
    adapter._response_headers = lambda _r: list[tuple[str, str]]()  # pyright: ignore[reportUnknownLambdaType]
    sink = SimpleNamespace(start=_start, write=_noop, client_gone=_false)
    resp = SimpleNamespace(status=200, getheader=lambda _k: "application/json")  # pyright: ignore[reportUnknownLambdaType]
    tok = sizing_snapshot.active_attempt_sizing.set(_attempt(1, "enforce", acc=40 * MIB))
    try:
        assert adapter._respond(
            resp, {"model": "m"}, sink, None,
            window=SimpleNamespace(internal_stream=True),
            sizing_decision=_attempt(2, "off", acc=40 * MIB),
        ) is True
        assert started == [200] and inside_respond == [False] and inside_emit == [False]
        inside_emit.clear()
        assert adapter._emit_response(resp, sink, (b"{}", True)) is True
        assert inside_emit == [True]
    finally:
        sizing_snapshot.active_attempt_sizing.reset(tok)


def test_rw6_effective_route_model_normalizes_backend_case_and_whitespace() -> None:
    model: dict[str, Any] = {
        "output_budget_injection": True,
        "routing": {"routes": [{"backend": " OPENKODO ", "output_budget_injection": False}]},
    }
    assert http_post_routing._effective_route_model(model, "openkodo")["output_budget_injection"] is False  # pyright: ignore[reportPrivateUsage]
    assert http_post_routing._effective_route_model(model, " OpenKodo ")["output_budget_injection"] is False  # pyright: ignore[reportPrivateUsage]


def test_rw6_unreadable_and_broken_symlink_dynamic_config_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet: dict[str, Any] = {"models": [{"backend": "openkodo", "id": "m1", "context_window": 128_000, "max_tokens": 32_000}]}
    store = SizingSnapshotStore()
    assert store.reload_from_fleet(fleet, {"BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "missing.json")}).mode == "off"

    broken = tmp_path / "broken.json"
    broken.symlink_to(tmp_path / "nonexistent-target.json")
    with pytest.raises(ValueError, match="dynamic_config_unreadable"):
        _ = store.reload_from_fleet(fleet, {"BRIDGE_DYNAMIC_CONFIG_PATH": str(broken), "BRIDGE_MODEL_SIZING_MODE": "off"})

    def _raise_eacces(_p: object) -> os.stat_result:
        raise PermissionError(errno.EACCES, "denied")

    def _raise_snap(_p: str) -> dict[str, object] | None:
        raise sizing_snapshot.ConfigSnapshotError("unreadable")

    cfg = tmp_path / "eacces.json"
    monkeypatch.setattr(os, "lstat", _raise_eacces)
    monkeypatch.setattr(sizing_snapshot, "read_config_snapshot", _raise_snap)
    with pytest.raises(ValueError, match="dynamic_config_unreadable"):
        _ = store.reload_from_fleet(fleet, {"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg), "BRIDGE_MODEL_SIZING_MODE": "off"})

    def _none_snap(_p: str) -> dict[str, object] | None:
        return None

    monkeypatch.setattr(sizing_snapshot, "read_config_snapshot", _none_snap)
    with pytest.raises(ValueError, match="dynamic_config_unreadable"):
        _ = store.reload_from_fleet(fleet, {"BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg), "BRIDGE_MODEL_SIZING_MODE": "off"})
