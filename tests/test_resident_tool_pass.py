"""Модульные тесты ядра инкрементального фрейминга и леджера проходов tool_call."""

from __future__ import annotations

import time
import tracemalloc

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
    """Создаёт тестовый ParsedToolCall с канонизированным JSON."""
    return ParsedToolCall(name=name, arguments_json=f'{{"v": "{arg_value}"}}', item_id=item_id)


def _build_framed_payload(target_bytes: int) -> str:
    """Собирает валидный XML-кадр tool_call точного размера в байтах."""
    prefix = '<tool_call><name>write_file</name><arguments>{"data":"'
    suffix = '"}</arguments></tool_call>'
    fill_len = target_bytes - len(prefix) - len(suffix)
    return f"{prefix}{'x' * fill_len}{suffix}"


def _measure_feed_time(payload: str, chunk_size: int = 256) -> float:
    """Замеряет время инкрементальной подачи кадра фиксированными чанками."""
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
    """Проверяет загрузку конфигурации из env, fail-closed откат и фиксацию режима."""
    defaults = BridgeTurnConfig.from_env({})
    assert defaults == BridgeTurnConfig(
        mode="active",
        max_item_bytes=131072,
        max_ledger_entries=1024,
        strict_epoch=True,
    )
    fallback = BridgeTurnConfig.from_env(
        {
            "BRIDGE_TURN_LEDGER_MODE": "unknown-mode",
            "BRIDGE_ITEM_MAX_BYTES": "-5",
            "BRIDGE_LEDGER_MAX_ENTRIES": "nan",
            "BRIDGE_FSM_STRICT_EPOCH": "maybe",
        }
    )
    assert fallback == defaults

    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "  SHADOW ")
    monkeypatch.setenv("BRIDGE_ITEM_MAX_BYTES", "4096")
    monkeypatch.setenv("BRIDGE_LEDGER_MAX_ENTRIES", "32")
    monkeypatch.setenv("BRIDGE_FSM_STRICT_EPOCH", "false")
    pinned = BridgeTurnConfig.from_env()
    assert pinned == BridgeTurnConfig("shadow", 4096, 32, False)

    ledger = ToolPassLedger(pinned)
    ledger.start(1)
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "legacy")
    snapshot = ledger.commit_snapshot("pin")
    assert snapshot.mode == "shadow"


def test_matrix_preserves_legitimate_calls() -> None:
    """Проверяет сохранение легитимных вызовов: AA, AB, AC, ABAB и AB+AB без подавления."""
    call_a = _make_call("read", "a", "item-1")
    call_a2 = _make_call("read", "a", "item-2")
    call_b = _make_call("edit", "b", "item-1")
    call_c = _make_call("lint", "c", "item-1")
    matrix: list[tuple[list[ParsedToolCall], list[tuple[str, str]]]] = [
        ([call_a, call_a], [call_a.signature, call_a.signature]),
        ([call_a, call_a2], [call_a.signature, call_a2.signature]),
        ([call_a, call_b], [call_a.signature, call_b.signature]),
        ([call_a, call_c], [call_a.signature, call_c.signature]),
        ([call_a, call_b, call_a, call_b], [call_a.signature, call_b.signature] * 2),
    ]
    for calls, expected in matrix:
        ledger = ToolPassLedger()
        ledger.start(1)
        for seq, call in enumerate(calls, start=1):
            assert ledger.record_call(1, call.item_id, seq, call) is True
        snap = ledger.commit_snapshot("matrix")
        assert [(c.name, c.arguments) for c in snap.calls] == expected
        assert snap.suppressed_boundary_seen is False

    native = ToolPassLedger()
    native.start(1)
    native.record_call(1, "item-1", 1, call_a)
    native.record_call(1, "item-1", 2, call_b)
    native.mark_pass_boundary(suppressed=False)
    native.record_call(1, "item-2", 3, call_a2)
    native.record_call(1, "item-2", 4, call_b)
    snap = native.commit_snapshot("native")
    assert len(snap.calls) == 4
    assert snap.suppressed_boundary_seen is False
    assert snap.calls[0].id == make_turn_call_id("native:1", 0)
    assert snap.openai_tool_calls()[0]["type"] == "function"


def test_suppressed_pass_boundary_reconciles() -> None:
    """Проверяет реконсиляцию после подавленной границы для AB->A, AB->AB, AB->C и A->AA."""
    call_a = _make_call("read", "a")
    call_b = _make_call("edit", "b")
    call_c = _make_call("test", "c")
    cases: list[tuple[list[ParsedToolCall], list[ParsedToolCall], list[str], int]] = [
        ([call_a, call_b], [call_a], ["read", "edit"], 1),
        ([call_a, call_b], [call_a, call_b], ["read", "edit"], 2),
        ([call_a, call_b], [call_c], ["read", "edit", "test"], 0),
        ([call_a], [call_a, call_a], ["read", "read", "read"], 0),
    ]
    for first_pass, second_pass, expected_names, expected_drops in cases:
        ledger = ToolPassLedger()
        ledger.start(1)
        seq = 0
        for call in first_pass:
            seq += 1
            ledger.record_call(1, "item-1", seq, call)
        ledger.mark_pass_boundary(suppressed=True)
        for call in second_pass:
            seq += 1
            ledger.record_call(1, "item-2", seq, call)
        snap = ledger.commit_snapshot("reconcile")
        assert snap.suppressed_boundary_seen is True
        assert [c.name for c in snap.calls] == expected_names
        assert ledger.reconciled_drop_count == expected_drops


def test_split_xml_isolated_across_items() -> None:
    """Проверяет изоляцию split-XML по item_id (F-R212), очистку, кривой JSON и E_BUDGET."""
    framer = ItemXmlFramer(max_item_bytes=128)
    assert framer.feed("item-1", "<tool_call><name>read</name>") == []
    assert framer.active_item_count() == 1
    framer.close_item("item-1")
    assert framer.active_item_count() == 0
    assert framer.feed("item-2", '<arguments>{"p": 1}</arguments></tool_call>') == []
    framer.close_item("item-2")

    assert framer.feed("a", "<tool_ca") == []
    assert framer.feed("b", '<tool_call><name>bad</name><arguments>{broken</arguments></tool_call>') == []
    assert framer.feed("a", 'll><name>ok</name><arguments>{"b":2,"a":1}</arguments></to') == []
    emitted = framer.feed("a", "ol_call>")
    assert emitted == [ParsedToolCall(name="ok", arguments_json='{"a": 1, "b": 2}', item_id="a")]
    framer.close_item("a")
    framer.close_item("b")
    assert framer.active_item_count() == 0

    with pytest.raises(ToolPassError) as exc_info:
        framer.feed("oversized", "x" * 129)
    assert exc_info.value.code == "E_BUDGET"


def test_fsm_invariants_and_replay_conflicts() -> None:
    """Проверяет FSM-инварианты F-FSM-I1..I4, E_IDENTITY_CONFLICT и E_BUDGET без eviction."""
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

    call_a = _make_call("read", "a")
    call_b = _make_call("edit", "b")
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
    snap_second = ledger.commit_snapshot("fsm")
    assert snap_first is snap_second
    assert ledger.terminal_publications == 1
    assert ledger.record_call(2, "item-1", 4, call_a) is False


def test_usage_ordering_ignores_stale_zero_and_lower_seq() -> None:
    """Проверяет защиту usage от stale epoch, нулевых метрик и уменьшения seq."""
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
    """Проверяет линейность O(bytes) на 98,304 B кадрах и память <= 150 KiB/turn."""
    payload_1x = _build_framed_payload(98_304)
    payload_2x = _build_framed_payload(196_608)
    _measure_feed_time(payload_1x)
    _measure_feed_time(payload_2x)
    ratios = [_measure_feed_time(payload_2x) / _measure_feed_time(payload_1x) for _ in range(7)]
    ratios.sort()
    assert ratios[len(ratios) // 2] <= 2.20

    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        framer = ItemXmlFramer()
        ledger = ToolPassLedger()
        ledger.start(1)
        for idx in range(20):
            item_id = f"item-{idx}"
            raw = (
                f"<tool_call><name>op_{idx}</name>"
                f'<arguments>{{"idx": {idx}, "ok": true}}</arguments></tool_call>'
            )
            for call in framer.feed(item_id, raw):
                ledger.record_call(1, item_id, idx + 1, call)
            framer.close_item(item_id)
        ledger.record_usage(1, 21, {"prompt_tokens": 120, "completion_tokens": 45})
        snapshot = ledger.commit_snapshot("mem")
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()

    tool_filter = (tracemalloc.Filter(True, "*tool_pass.py"),)
    diffs = after.filter_traces(tool_filter).compare_to(
        before.filter_traces(tool_filter),
        "filename",
    )
    marginal_bytes = sum(stat.size_diff for stat in diffs if stat.size_diff > 0)
    assert len(snapshot.calls) == 20
    assert marginal_bytes <= 150 * 1024
