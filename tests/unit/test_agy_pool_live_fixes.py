from __future__ import annotations

import logging
import tempfile
from collections.abc import Iterator
from pathlib import Path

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
