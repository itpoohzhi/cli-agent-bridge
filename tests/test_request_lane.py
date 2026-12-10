"""Auxiliary requests preserve the tool-bearing resident session."""
from __future__ import annotations

# pyright: reportPrivateUsage=false
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import cast

import pytest

from core.resident_canonical import compute_tool_contract_fingerprint
from core.resident_history import CommittedSessionState, HistoryPlan
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.stdio_resident import resident_runtime
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_pool import ResidentProcessPool
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.request_lane import (
    committed_has_tools,
    is_toolless_request,
    route_request_lane,
)
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import ResidentTurnOptions, _TurnState
from core.stdio_resident.types import SlotAffinityKey, SlotBinding
from core.stdio_resident.zero_canon_router import ZeroCanonIsolation

TOOLS: dict[str, object] = {"read": {"name": "read"}}


@dataclass(frozen=True)
class _Identity:
    scoped_session_id: str = "main"
    ephemeral: bool = False
    principal_hash: str = "principal"


@dataclass(frozen=True)
class _Envelope:
    tool_schemas: dict[str, object] | None = field(default_factory=dict)
    identity: _Identity = field(default_factory=_Identity)
    review_profile: str = "default"
    images: tuple[object, ...] = ()
    exec_plan: None = None
    rpc: object = field(default_factory=lambda: SimpleNamespace(runnable=True))

    def with_ephemeral_identity(self, reason: str, /) -> _Envelope:
        return replace(self, identity=_Identity(reason, True))

    def affinity_key(self) -> SlotAffinityKey:
        return cast(SlotAffinityKey, cast(object, self.identity.scoped_session_id))


def _committed(tools: bool) -> CommittedSessionState:
    return CommittedSessionState(
        slot_id="main-slot", generation=0, principal_hash="principal",
        backend_id="backend", env_digest="env", system_digest="system",
        tool_fingerprint=compute_tool_contract_fingerprint(
            tools, TOOLS if tools else {}, None,
        ),
        model="model", effort="medium", cwd_norm="/work",
        review_profile="default", item_digests=(),
    )


def test_toolless_interleaves_receive_distinct_auxiliary_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    committed = _committed(True)
    envelope = _Envelope()
    nonces = iter(("a" * 32, "b" * 32))
    monkeypatch.setattr(
        "core.stdio_resident.request_lane.secrets.token_hex",
        lambda _size: next(nonces),
    )

    first = route_request_lane(envelope, "main", committed)
    second = route_request_lane(envelope, "main", committed)

    assert committed_has_tools(committed)
    assert is_toolless_request(envelope)
    for decision in (first, second):
        assert decision.lane == "auxiliary"
        assert decision.lane_nonce
        assert decision.envelope.identity.ephemeral is True
        assert decision.session_key != "main"
        assert decision.session_key == decision.envelope.identity.scoped_session_id
    assert first.lane_nonce != second.lane_nonce
    assert first.session_key != second.session_key
    assert envelope.identity.ephemeral is False


@pytest.mark.parametrize(
    ("tools", "schemas", "ephemeral"),
    [(False, {}, False), (True, {**TOOLS, "write": {}}, False),
     (True, {}, True)],
)
def test_main_lane_preserves_text_schema_changes_and_ephemeral_requests(
    tools: bool, schemas: dict[str, object], ephemeral: bool,
) -> None:
    envelope = _Envelope(schemas, _Identity(ephemeral=ephemeral))
    committed = _committed(tools)

    decision = route_request_lane(envelope, "main", committed)

    assert decision.lane == "main"
    assert decision.session_key == "main"
    assert decision.envelope is envelope
    assert decision.lane_nonce == ""
    assert committed_has_tools(committed) is tools


@pytest.mark.parametrize("schemas", [None, {}])
def test_missing_committed_session_keeps_toolless_request_main(
    schemas: dict[str, object] | None,
) -> None:
    envelope = _Envelope(schemas)

    decision = route_request_lane(envelope, "main", None)

    assert is_toolless_request(envelope)
    assert not committed_has_tools(None)
    assert decision.lane == "main"


@dataclass
class _Handle:
    generation: int = 0

    def is_alive(self) -> bool:
        return True


@dataclass
class _Slot:
    slot_id: str
    ephemeral: bool
    handle: _Handle = field(default_factory=_Handle)
    lease_id: str = "lease"


class _Pool:
    def __init__(self) -> None:
        self.slots: dict[str, _Slot] = {}
        self.closed: list[str] = []

    def idle_binding(self, key: SlotAffinityKey) -> SlotBinding | None:
        slot = self.slots.get(str(key))
        return SlotBinding(slot.slot_id, slot.handle.generation) if slot else None

    def acquire(
        self, key: SlotAffinityKey, _argv: Callable[[], list[str]],
        _cwd: str, _env: dict[str, str] | None, *, is_ephemeral: bool,
    ) -> _Slot:
        return self.slots.setdefault(str(key), _Slot(str(key), is_ephemeral))

    def release(
        self, slot_id: str, *, success: bool = False,
        cancel: bool = False, lease_id: str,
    ) -> bool:
        assert lease_id == "lease"
        slot = self.slots[slot_id]
        if success:
            slot.handle.generation += 1
        if slot.ephemeral or cancel:
            del self.slots[slot_id]
        return True

    def close_if_idle(self, slot_id: str, generation: int) -> bool:
        self.closed.append(slot_id)
        slot = self.slots.get(slot_id)
        if slot is not None and slot.handle.generation == generation:
            del self.slots[slot_id]
            return True
        return False


def _history_plan(
    committed: CommittedSessionState | None,
    envelope: ResidentTurnEnvelope, _binding: SlotBinding | None,
) -> HistoryPlan:
    """Isolate unrelated transcript parsing, retaining header reset behavior."""
    current = cast(_Envelope, cast(object, envelope))
    fingerprint = compute_tool_contract_fingerprint(
        bool(current.tool_schemas), current.tool_schemas, None,
    )
    changed = committed is not None and committed.tool_fingerprint != fingerprint
    state = replace(_committed(bool(current.tool_schemas)), tool_fingerprint=fingerprint)
    return HistoryPlan(
        action="full", prompt_to_send="prompt", requires_slot_reset=changed,
        next_state=state, ephemeral_slot=current.identity.ephemeral,
        reason="header_changed" if changed else "test_history",
    )


def _chunks(
    _runtime: ResidentBridgeRuntime, _state: _TurnState,
    _last_ka_ref: list[float] | None = None,
) -> Iterator[DecodedChunk]:
    yield cast(DecodedChunk, cast(object, SimpleNamespace(
        text="answer", is_terminal=True, error=None, dispatched=True,
    )))


def _patch_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resident_runtime, "plan_history_transition", _history_plan)
    monkeypatch.setattr(ResidentBridgeRuntime, "_driver_chunks", _chunks)
    monkeypatch.setattr(resident_runtime, "prepare_runtime_spec",
                        lambda *_args: (["fake"], "/work", None))
    monkeypatch.setattr(resident_runtime, "maybe_run_codex_standby_hook",
                        lambda *_args: None)
    monkeypatch.setattr(resident_runtime, "bind_resident_slot_pgid",
                        lambda *_args: None)
    monkeypatch.setattr(resident_runtime, "teardown_driver_turn",
                        lambda *_args: None)
    monkeypatch.setattr(resident_runtime.tempfile, "mkdtemp",
                        lambda **_kwargs: "/virtual/turn")
    monkeypatch.setattr(resident_runtime.os, "chmod", lambda *_args: None)
    monkeypatch.setattr(resident_runtime.shutil, "rmtree", lambda *a, **k: None)


def test_runtime_auxiliary_interleave_preserves_tracker_and_warm_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_runtime(monkeypatch)
    pool = _Pool()
    runtime = ResidentBridgeRuntime(
        cast(ResidentProcessPool, cast(object, pool)), object(),
        StdioPoolConfig(enabled=True),
    )
    options = ResidentTurnOptions(argv_builder=lambda: ["fake"])
    iso = cast(
        ZeroCanonIsolation,
        cast(object, SimpleNamespace(persist=False, active=False, root=None)),
    )
    tools = cast(ResidentTurnEnvelope, cast(object, _Envelope(TOOLS)))
    empty = cast(ResidentTurnEnvelope, cast(object, _Envelope()))

    assert list(runtime._run_isolated_turn(tools, "main", iso, options))
    committed = runtime._tracker.get("main")
    warm = pool.slots["main"]
    assert committed is not None
    assert list(runtime._run_isolated_turn(empty, "main", iso, options))

    assert runtime._tracker.get("main") is committed
    assert pool.slots["main"] is warm
    assert "main" not in pool.closed
    assert list(runtime._run_isolated_turn(tools, "main", iso, options))
    latest = runtime._tracker.get("main")
    assert latest is not None
    assert latest.slot_id == committed.slot_id
    assert latest.generation > committed.generation
    assert pool.slots["main"] is warm
    assert "main" not in pool.closed
