from __future__ import annotations

import logging
import os
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from adapters.agy_adapter import AgyBackendAdapter
from adapters.agy_cid_binding import _safe_directory
from adapters.stdio_drivers.agy_pool_eligibility import log_pool_retire
from adapters.stdio_drivers.agy_pool_reasoning import (
    PoolReasoningLane,
    SlotReasoningState,
    resolve_conversations_dir,
    snapshot_preexisting_dbs,
)
from core.agy_reasoning_flags import SqliteReasoningFlagDecision
from core.log_redaction import redact_log_text

_ColdSlot = tuple[SlotReasoningState, PoolReasoningLane, Path]
_LOGGER = "adapters.stdio_drivers.agy_pool_eligibility"


@pytest.fixture
def cold_slot(tmp_path: Path) -> Iterator[_ColdSlot]:
    home = tmp_path.resolve()
    state = SlotReasoningState(home_dir=home)
    conv_dir = state.conv_dir()
    assert conv_dir is not None
    conv_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    policy = SqliteReasoningFlagDecision(
        enabled=True,
        reason="enabled",
        mode="active",
        json_enabled=True,
        env_permits=True,
    )
    lane = PoolReasoningLane(state, epoch=1, on_emit=lambda _t: True, policy_eval=lambda: policy)
    try:
        yield state, lane, conv_dir / "cid-1.db"
    finally:
        lane.drain_and_close(allow_final_drain=False)


def test_cold_turn_admits_db_created_after_spawn_snapshot(cold_slot: _ColdSlot) -> None:
    state, lane, db = cold_slot
    assert not db.exists()
    snapshot_preexisting_dbs(state)
    assert state.preexisting_dbs == frozenset()
    db.touch()
    lane.observe_control_line("", {"type": "init", "conversation_id": "cid-1"})
    assert lane.cid == "cid-1"
    assert lane.active is True
    assert not lane.retire_required
    assert not state.lane_poisoned


def test_cold_turn_rejects_db_preexisting_before_spawn_snapshot(cold_slot: _ColdSlot) -> None:
    state, lane, db = cold_slot
    db.touch()
    snapshot_preexisting_dbs(state)
    assert state.preexisting_dbs == frozenset({"cid-1.db"})
    lane.observe_control_line("", {"type": "init", "conversation_id": "cid-1"})
    assert lane.cid == ""
    assert lane.retire_required is True
    assert state.lane_poisoned is True


def test_cold_turn_without_snapshot_remains_fail_closed(cold_slot: _ColdSlot) -> None:
    state, lane, db = cold_slot
    db.touch()
    assert state.preexisting_dbs is None
    lane.observe_control_line("", {"type": "init", "conversation_id": "cid-1"})
    assert lane.cid == ""
    assert lane.retire_required is True
    assert state.lane_poisoned is True


def test_adapter_default_namespace_has_no_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    real_tmp = root / "private-tmp"
    real_tmp.mkdir(mode=0o700)
    alias = root / "tmp-alias"
    alias.symlink_to(real_tmp, target_is_directory=True)
    monkeypatch.setattr(tempfile, "tempdir", str(alias))
    adapter = AgyBackendAdapter()
    try:
        namespace = adapter._state.namespace_dir
        assert namespace == namespace.resolve()
        assert _safe_directory(namespace)
        conv_dir = resolve_conversations_dir({"HOME": str(namespace)}, is_zero_canon=False)
        assert conv_dir is not None
        conv_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        assert _safe_directory(conv_dir)
    finally:
        adapter.shutdown()


def test_pool_retire_log_rejects_non_allowlisted_tokens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        for reason in ("cid-1", "abc123", "session1"):
            log_pool_retire(reason, "lane")
        log_pool_retire("exception", "custom")
        log_pool_retire("lane", "exception")
    messages = [
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("agy_resident_pool_retire ")
    ]
    assert messages == [
        "agy_resident_pool_retire reason=invalid phase=lane",
        "agy_resident_pool_retire reason=invalid phase=lane",
        "agy_resident_pool_retire reason=invalid phase=lane",
        "agy_resident_pool_retire reason=exception phase=invalid",
        "agy_resident_pool_retire reason=invalid phase=invalid",
    ]


def test_pool_retire_log_redacts_unsafe_tokens_and_survives_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        log_pool_retire("cold_arm_failed", "lane")
        log_pool_retire("sk-secret-value\nboom", "12345678-1234-1234-1234-1234567890ab")
    messages = [record.getMessage() for record in caplog.records if record.name == _LOGGER]
    assert messages == [
        "agy_resident_pool_retire reason=cold_arm_failed phase=lane",
        "agy_resident_pool_retire reason=invalid phase=invalid",
    ]
    assert redact_log_text(messages[0], env={}) == messages[0]
    assert "***" not in redact_log_text(messages[0], env={})
    assert "sk-secret-value" not in messages[1]
    assert "12345678" not in messages[1]


def _fail_scandir(*_args: object, **_kwargs: object) -> None:
    raise OSError("boom")


def test_snapshot_failure_is_fail_closed_even_without_existing_db(cold_slot, monkeypatch: pytest.MonkeyPatch) -> None:
    state, lane, db = cold_slot
    monkeypatch.setattr(os, "scandir", _fail_scandir)
    snapshot_preexisting_dbs(state)
    assert state.snapshot_failed is True and state.preexisting_dbs is None
    assert not db.exists()
    lane.observe_control_line("", {"type": "init", "conversation_id": "cid-1"})
    assert lane.cid == "" and lane.retire_required is True and state.lane_poisoned is True


def test_snapshot_resets_stale_set_on_failure(cold_slot, monkeypatch: pytest.MonkeyPatch) -> None:
    state, _, db = cold_slot
    db.touch()
    snapshot_preexisting_dbs(state)
    assert state.preexisting_dbs == frozenset({"cid-1.db"}) and state.snapshot_failed is False
    monkeypatch.setattr(os, "scandir", _fail_scandir)
    snapshot_preexisting_dbs(state)
    assert state.preexisting_dbs is None and state.snapshot_failed is True


def _agy_module(symbol: str) -> ModuleType:
    return next(m for name, m in sys.modules.copy().items() if "agy" in name and symbol in vars(m))


def test_adapter_explicit_symlink_namespace_not_resolved(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    real_tmp = root / "real"
    real_tmp.mkdir(mode=0o700)
    alias = root / "alias"
    alias.symlink_to(real_tmp, target_is_directory=True)
    adapter = _agy_module("AgyBackendAdapter").AgyBackendAdapter(namespace_dir=alias)
    try:
        assert adapter._state.namespace_dir == alias
        assert not _agy_module("_safe_directory")._safe_directory(alias)
    finally:
        adapter.shutdown()


def test_pool_create_slot_snapshots_before_transport_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    source_home = root / "src"
    auth = source_home / _agy_module("AGY_ZC_AUTH_RELPATHS").AGY_ZC_AUTH_RELPATHS[0]
    auth.parent.mkdir(parents=True, exist_ok=True)
    auth.write_text("{}", encoding="utf-8")
    order: list[str] = []
    seen_states: list[SlotReasoningState] = []

    def snapshot(state: SlotReasoningState) -> None:
        order.append("snapshot")
        seen_states.append(state)
        snapshot_preexisting_dbs(state)

    class _FakeTransport:
        pid = pgid = 123
        def rss_mb(self) -> int: return 1
        def alive(self) -> bool: return True
        def write_frame(self, *args: object, **kwargs: object) -> None: pass
        def iter_chunks(self, *args: object, **kwargs: object) -> Iterator[bytes]:
            yield b'{"type":"init","conversation_id":"cid-1"}\n'
            yield b'{"type":"agent_response","text":"ok"}\n'
            yield b'{"type":"result","status":"ok"}\n'
        def terminate_group(self, *args: object, **kwargs: object) -> bool: return True
        def close(self) -> None: pass

    def factory(argv: object, env: Mapping[str, str], cwd: object) -> _FakeTransport:
        order.append("factory")
        db = Path(env["HOME"]) / ".gemini/antigravity-cli/conversations/cid-1.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.touch()
        return _FakeTransport()

    agy_stream_driver = sys.modules[_agy_module("AgyStreamJsonDriver").AgyStreamJsonDriver.__module__]
    api = sys.modules[_agy_module("ResidentAgyPool").ResidentAgyPool.__module__]
    monkeypatch.setattr(api, "snapshot_preexisting_dbs", snapshot)
    monkeypatch.setattr(agy_stream_driver.AgyStreamJsonDriver, "build_env", lambda _s, e: dict(e))
    homes = _agy_module("ResidentHomeStore").ResidentHomeStore(root / "homes")
    deps = api.PoolDeps(
        transport_factory=factory, source_home=source_home, free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536,
        reasoning_policy_eval=lambda: _agy_module("SqliteReasoningFlagDecision").SqliteReasoningFlagDecision(
            enabled=True, reason="enabled", mode="active", json_enabled=True, env_permits=True,
        ))
    pool = api.ResidentAgyPool(str(root / "agy"), homes, policy=api.PoolPolicy(), deps=deps)
    ctx = _agy_module("TurnContext").TurnContext(
        model="gemini-4-neon", effort="high", prompt="hi", owner_hash="owner",
        handler=SimpleNamespace(headers={"X-DSH-Chat-ID": "chat-1"}), conversation_ephemeral=True,
    )
    try:
        res = pool.execute_if_eligible(ctx, None)
    finally:
        pool.shutdown()
    assert order == ["snapshot", "factory"] and len(seen_states) == 1
    assert seen_states[0].preexisting_dbs == frozenset() and seen_states[0].snapshot_failed is False
    assert res is not None and res.rc == 0 and res.state == "done"
