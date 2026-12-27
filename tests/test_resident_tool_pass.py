"""Тесты инкрементального фрейминга и леджера проходов tool_call."""

from __future__ import annotations

import time
import tracemalloc
from collections.abc import Sized

import pytest

from core.stdio_resident.tool_pass import (
    BridgeTurnConfig,
    ItemXmlFramer,
    ParsedToolCall,
    ToolPassError,
    ToolPassLedger,
    make_turn_call_id,
)

def _make_call(name: str, arg_value: str, item_id: str = "item-1") -> ParsedToolCall:
    return ParsedToolCall(name=name, arguments_json=f'{{"v": "{arg_value}"}}', item_id=item_id)

def _ledger_collection_size(ledger: ToolPassLedger, attr: str) -> int:
    collection: object = getattr(ledger, attr)
    assert isinstance(collection, Sized)
    return len(collection)

def _build_framed_payload(target_bytes: int) -> str:
    prefix = '<tool_call><name>write_file</name><arguments>{"data":"'
    suffix = '"}</arguments></tool_call>'
    return prefix + "x" * (target_bytes - len(prefix) - len(suffix)) + suffix

def _measure_feed_time(payload: str, chunk_size: int = 256) -> float:
    framer = ItemXmlFramer(max_item_bytes=len(payload) + 1024)
    start = time.perf_counter()
    parsed_count = 0
    for offset in range(0, len(payload), chunk_size):
        parsed_count += len(framer.feed("perf-item", payload[offset : offset + chunk_size]))
    elapsed = time.perf_counter() - start
    framer.close_item("perf-item")
    assert parsed_count == 1
    return elapsed

def test_config_from_env_and_mode_pinning(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = BridgeTurnConfig.from_env({})
    assert defaults == BridgeTurnConfig(
        mode="active", max_item_bytes=131072, max_ledger_entries=1024, strict_epoch=True, max_open_items=128,
    )
    assert defaults.max_open_items == 128
    fallback = BridgeTurnConfig.from_env({
        "BRIDGE_TURN_LEDGER_MODE": "unknown-mode",
        "BRIDGE_ITEM_MAX_BYTES": "-5",
        "BRIDGE_LEDGER_MAX_ENTRIES": "nan",
        "BRIDGE_FSM_STRICT_EPOCH": "maybe",
        "BRIDGE_MAX_OPEN_ITEMS": "0",
    })
    assert fallback == defaults
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "  SHADOW ")
    monkeypatch.setenv("BRIDGE_ITEM_MAX_BYTES", "4096")
    monkeypatch.setenv("BRIDGE_LEDGER_MAX_ENTRIES", "32")
    monkeypatch.setenv("BRIDGE_FSM_STRICT_EPOCH", "false")
    monkeypatch.setenv("BRIDGE_MAX_OPEN_ITEMS", "7")
    pinned = BridgeTurnConfig.from_env()
    assert pinned == BridgeTurnConfig(
        mode="shadow", max_item_bytes=4096, max_ledger_entries=32, strict_epoch=False, max_open_items=7,
    )
    ledger = ToolPassLedger(pinned)
    ledger.start(1)
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "legacy")
    assert ledger.commit_snapshot("pin").mode == "shadow"

def test_matrix_preserves_legitimate_calls() -> None:
    call_a = _make_call("read", "a", "item-1")
    call_a2 = _make_call("read", "a", "item-2")
    call_b = _make_call("edit", "b", "item-1")
    call_c = _make_call("lint", "c", "item-1")
    matrix = ((call_a, call_a), (call_a, call_a2), (call_a, call_b), (call_a, call_c),
              (call_a, call_b, call_a, call_b))
    for calls in matrix:
        ledger = ToolPassLedger()
        ledger.start(1)
        for seq, call in enumerate(calls, start=1):
            assert ledger.record_call(1, call.item_id, seq, call) is True
        snap = ledger.commit_snapshot("matrix")
        assert [(c.name, c.arguments) for c in snap.calls] == [c.signature for c in calls]
        assert snap.suppressed_boundary_seen is False
    native = ToolPassLedger()
    native.start(1)
    assert native.record_call(1, "item-1", 1, call_a) is True
    assert native.record_call(1, "item-1", 2, call_b) is True
    native.mark_pass_boundary(suppressed=False)
    assert native.record_call(1, "item-2", 3, call_a2) is True
    assert native.record_call(1, "item-2", 4, _make_call("edit", "b", "item-2")) is True
    snap = native.commit_snapshot("native")
    assert len(snap.calls) == 4
    assert snap.suppressed_boundary_seen is False
    assert snap.calls[0].id == make_turn_call_id("native:1", 0)
    assert snap.openai_tool_calls()[0]["type"] == "function"

def test_suppressed_pass_boundary_reconciles() -> None:
    a, b, c = _make_call("read", "a"), _make_call("edit", "b"), _make_call("test", "c")
    cases = (
        (((a, b), (a,)), True, ("read", "edit"), 1),
        (((a, b), (a, b)), True, ("read", "edit"), 2),
        (((a, b), (c,)), True, ("read", "edit", "test"), 0),
        (((a,), (a, a)), True, ("read", "read"), 1),
        (((a,), (c,), (c,)), True, ("read", "test"), 1),
        (((a, b), (a, a)), True, ("read", "edit", "read"), 1),
        (((a,), (a,)), False, ("read", "read"), 0),
    )
    for passes, suppressed, expected_names, expected_drops in cases:
        ledger = ToolPassLedger()
        ledger.start(1)
        seq = 0
        for index, calls in enumerate(passes):
            item_id = f"item-{index + 1}"
            if index:
                ledger.mark_pass_boundary(suppressed=suppressed)
            for call in calls:
                seq += 1
                parsed = ParsedToolCall(name=call.name, arguments_json=call.arguments_json, item_id=item_id)
                assert ledger.record_call(1, item_id, seq, parsed) is True
        snap = ledger.commit_snapshot("reconcile")
        assert snap.suppressed_boundary_seen is suppressed
        assert tuple(call.name for call in snap.calls) == expected_names
        assert ledger.reconciled_drop_count == expected_drops

def test_split_xml_isolated_across_items() -> None:
    framer = ItemXmlFramer(max_item_bytes=128)
    assert framer.feed("item-1", "<tool") == []
    assert framer.feed("item-1", "_call>") == []
    assert framer.saw_open_tag is True
    assert framer.feed("item-1", "<name>read</name>") == []
    assert framer.active_item_count() == 1
    framer.close_item("item-1")
    assert framer.active_item_count() == 0
    assert framer.feed("item-2", '<arguments>{"p": 1}</arguments></tool_call>') == []
    framer.close_item("item-2")
    assert framer.feed("a", "<tool_ca") == []
    assert framer.feed("b", "<tool_call><name>bad</name><arguments>{broken</arguments></tool_call>") == []
    assert framer.feed("a", 'll><name>ok</name><arguments>{"b":2,"a":1}</arguments></to') == []
    emitted = framer.feed("a", "ol_call>")
    assert emitted == [ParsedToolCall(name="ok", arguments_json='{"a": 1, "b": 2}', item_id="a")]
    framer.close_item("a")
    framer.close_item("b")
    assert framer.active_item_count() == 0
    with pytest.raises(ToolPassError) as exc_info:
        framer.feed("oversized", "x" * 129)
    assert exc_info.value.code == "E_BUDGET"

@pytest.mark.parametrize(("body", "expected"), (
    ('<name>read_file</name><arguments>{"path":"a.py"}</arguments>',
     ParsedToolCall(name="read_file", arguments_json='{"path": "a.py"}', item_id="item-1")),
    ('{"name":"read_file","arguments":{"path":"a.py"}}',
     ParsedToolCall(name="read_file", arguments_json='{"path": "a.py"}', item_id="item-1")),
    ('junk <tool_call>{"name":"read_file","arguments":{"path":"a.py"}}',
     ParsedToolCall(name="read_file", arguments_json='{"path": "a.py"}', item_id="item-1")),
    ('{"name":"terminal","arguments":{"cmd":"echo <tool_call>"}}',
     ParsedToolCall(name="terminal", arguments_json='{"cmd": "echo <tool_call>"}', item_id="item-1")),
), ids=("xml", "json", "nested-open-tag", "tag-in-json-string"))
def test_literal_tool_call_tags_accept_xml_and_json(body: str, expected: ParsedToolCall) -> None:
    framer = ItemXmlFramer(max_item_bytes=128)
    assert framer.feed("item-1", f"<tool_call>{body}</tool_call>") == [expected]

def test_malformed_tool_call_sets_saw_open_tag() -> None:
    framer = ItemXmlFramer(max_item_bytes=128)
    assert framer.feed("bad-item", "<tool_call>bad</tool_call>") == []
    assert framer.saw_open_tag is True

def test_framer_releases_open_item_budget_on_close() -> None:
    framer = ItemXmlFramer(max_item_bytes=128, max_open_items=2)
    assert framer.feed("item-1", "<tool_ca") == []
    assert framer.feed("item-2", "<tool_ca") == []
    with pytest.raises(ToolPassError) as exc_info:
        framer.feed("item-3", "<tool_ca")
    assert exc_info.value.code == "E_BUDGET"
    assert framer.active_item_count() == 2
    framer.close_item("item-1")
    assert framer.feed("item-3", "<tool_ca") == []
    assert framer.active_item_count() == 2

def test_empty_suppressed_boundaries_do_not_accumulate() -> None:
    ledger = ToolPassLedger()
    ledger.start(1)
    assert ledger.record_call(1, "item-1", 1, _make_call("read", "a")) is True
    ledger.mark_pass_boundary(suppressed=True)
    for _ in range(10):
        ledger.mark_pass_boundary(suppressed=True)
    assert _ledger_collection_size(ledger, "_passes") <= 2
    assert [call.name for call in ledger.commit_snapshot("empty-boundaries").calls] == ["read"]

def test_inactive_calls_are_stale_without_recording_their_event_keys() -> None:
    ledger = ToolPassLedger()
    call = _make_call("read", "a")
    assert ledger.record_call(1, "item-1", 1, call) is False
    assert ledger.stale_drop_count == 1
    assert _ledger_collection_size(ledger, "_seen_events") == 0
    assert ledger.start(1) == "SEND_START"
    assert ledger.record_call(1, "item-1", 1, call) is True
    assert ledger.cancel(1) == "SEND_CANCEL"
    seen_after_cancel = _ledger_collection_size(ledger, "_seen_events")
    stale_after_cancel = ledger.stale_drop_count
    assert ledger.record_call(1, "item-1", 2, call) is False
    assert ledger.stale_drop_count == stale_after_cancel + 1
    assert _ledger_collection_size(ledger, "_seen_events") == seen_after_cancel

def test_fsm_invariants_and_replay_conflicts() -> None:
    ledger = ToolPassLedger(BridgeTurnConfig(max_ledger_entries=2))
    assert ledger.start(1) == "SEND_START"
    assert ledger.start(1) == "IDEMPOTENT_NOOP"
    assert ledger.start(0) == "STALE_DROP"
    assert ledger.send_start_count == 1
    with pytest.raises(ToolPassError) as conflict_exc:
        ledger.start(2)
    assert conflict_exc.value.code == "F_FSM_I2_CONFLICT"
    assert ledger.cancel(0) == "STALE_DROP"
    assert ledger.cancel(1) == "SEND_CANCEL"
    assert ledger.cancel(1) == "IDEMPOTENT_NOOP"
    assert ledger.send_cancel_count == 1
    assert ledger.start(1) == "STALE_DROP"
    assert ledger.start(2) == "SEND_START"
    call_a, call_b = _make_call("read", "a"), _make_call("edit", "b")
    assert ledger.record_call(1, "item-1", 1, call_a) is False
    assert ledger.record_call(2, "item-1", 1, call_a) is True
    assert ledger.record_call(2, "item-1", 1, call_a) is False
    assert ledger.record_call(2, "item-1", 2, call_b) is True
    with pytest.raises(ToolPassError) as budget_exc:
        ledger.record_call(2, "item-1", 3, _make_call("run", "c"))
    assert budget_exc.value.code == "E_BUDGET"
    assert ledger.record_call(2, "item-1", 1, call_a) is False
    with pytest.raises(ToolPassError) as id_exc:
        ledger.record_call(2, "item-1", 1, call_b)
    assert id_exc.value.code == "E_IDENTITY_CONFLICT"
    assert ledger.identity_conflict_count == 1
    snap_first = ledger.commit_snapshot("fsm")
    assert ledger.commit_snapshot("fsm") is snap_first
    assert ledger.terminal_publications == 1
    assert ledger.record_call(2, "item-1", 4, call_a) is False

def test_usage_ordering_ignores_stale_zero_and_lower_seq() -> None:
    ledger = ToolPassLedger()
    ledger.start(1)
    ledger.cancel(1)
    ledger.start(2)
    assert ledger.record_usage(2, 5, {"prompt_tokens": 10, "completion_tokens": 5}) is True
    assert ledger.record_usage(1, 99, {"prompt_tokens": 999, "completion_tokens": 1}) is False
    assert ledger.record_usage(2, 6, {"prompt_tokens": 0, "completion_tokens": 0}) is False
    assert ledger.record_usage(2, 6, None) is False
    assert ledger.record_usage(2, 4, {"prompt_tokens": 500, "completion_tokens": 500}) is False
    assert ledger.record_usage(2, 7, {"prompt_tokens": 20, "completion_tokens": 12}) is True
    snapshot = ledger.commit_snapshot("usage")
    assert snapshot.usage == {"prompt_tokens": 20, "completion_tokens": 12}
    assert ledger.record_usage(2, 8, {"prompt_tokens": 99, "completion_tokens": 99}) is False

def test_framer_cursor_linear_scaling_and_marginal_memory() -> None:
    payload_1x, payload_2x = _build_framed_payload(98_304), _build_framed_payload(196_608)
    _measure_feed_time(payload_1x)
    _measure_feed_time(payload_2x)
    ratios = sorted(_measure_feed_time(payload_2x) / _measure_feed_time(payload_1x) for _ in range(7))
    assert ratios[len(ratios) // 2] <= 2.20
    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        framer, ledger = ItemXmlFramer(), ToolPassLedger()
        ledger.start(1)
        for idx in range(20):
            item_id = f"item-{idx}"
            raw = f'<tool_call><name>op_{idx}</name><arguments>{{"idx": {idx}, "ok": true}}</arguments></tool_call>'
            for call in framer.feed(item_id, raw):
                assert ledger.record_call(1, item_id, idx + 1, call) is True
            framer.close_item(item_id)
        ledger.record_usage(1, 21, {"prompt_tokens": 120, "completion_tokens": 45})
        snapshot = ledger.commit_snapshot("mem")
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    tool_filter = (tracemalloc.Filter(True, "*tool_pass.py"),)
    diffs = after.filter_traces(tool_filter).compare_to(before.filter_traces(tool_filter), "filename")
    assert len(snapshot.calls) == 20
    assert sum(stat.size_diff for stat in diffs if stat.size_diff > 0) <= 150 * 1024
