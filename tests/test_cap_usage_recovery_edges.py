"""Граничные тесты cap_usage_recovery (W4-2: RW-001..006, FU-001, T-ISO-I1)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGY_BRIDGE = ROOT / "bridges" / "agy-bridge"
for _p in (str(ROOT), str(AGY_BRIDGE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agy_runtime import cap_usage_recovery as cap_mod  # noqa: E402
from core.turn_usage_fsm import StepUsageSnapshot  # noqa: E402


def _write(p: Path, text: str) -> None:
    p.write_text(text, encoding="utf-8")


def _rec(idx: int) -> str:
    return json.dumps({"type": "PLANNER_RESPONSE", "step_index": idx, "input_tokens": idx, "output_tokens": idx})


def _enc_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _run(path: Path, max_tail_bytes: int | None = None, monkeypatch=None) -> StepUsageSnapshot:
    if monkeypatch is not None:
        monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: None)
    snap = cap_mod.RecoveredUsageSnapshot()
    return cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: path, max_tail_bytes=max_tail_bytes)


def test_preserve_source_cid_empty_ctx_returns_empty_string():
    assert cap_mod.preserve_source_cid({}, object()) == ""


def test_preserve_source_cid_invalid_out_filled_from_ctx():
    out = {"conversation_id": "BAD!!"}
    cid = "12345678"
    assert cap_mod.preserve_source_cid(out, object(), {"conversation_id": cid}) == cid
    assert out["conversation_id"] == cid


def test_recover_snapshot_directory_path_returns_original_snap(tmp_path, monkeypatch):
    monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: None)
    snap = cap_mod.RecoveredUsageSnapshot()
    assert cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path) is snap


def test_recover_snapshot_tail_truncation_drops_first_line(tmp_path, monkeypatch):
    """RW-001: offset в середине _rec(99) -> обрезанная первая строка отброшена -> 7 (не 99!)."""
    pad = "P" * 100
    text = pad + "\n" + _rec(99) + "\n" + _rec(7) + "\n"
    _write(tmp_path / "t.jsonl", text)
    snap = cap_mod.RecoveredUsageSnapshot()
    max_tail = _enc_len(text) - (len(pad) + 5)  # середина строки _rec(99)
    res = cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path / "t.jsonl", max_tail_bytes=max_tail)
    assert res.last_step_usage is not None and res.last_step_usage[0] == 7


def test_recover_snapshot_offset_after_newline_keeps_first_line(tmp_path, monkeypatch):
    """RW-001: offset ровно ПОСЛЕ b"\\n" -> первая строка полная, НЕ отбрасывается -> 99."""
    pad = "P" * 100
    text = pad + "\n" + _rec(99) + "\n" + _rec(7) + "\n"
    _write(tmp_path / "t.jsonl", text)
    snap = cap_mod.RecoveredUsageSnapshot()
    max_tail = _enc_len(text) - (len(pad) + 1)  # offset ровно после "\n"
    res = cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path / "t.jsonl", max_tail_bytes=max_tail)
    assert res.last_step_usage is not None and res.last_step_usage[0] == 99


def test_recover_snapshot_offset_before_newline_drops_partial_line(tmp_path, monkeypatch):
    """RW-001: offset ровно ПЕРЕД b"\\n" (байт перед offset = '}') -> отбрасывание -> 7."""
    pad = "P" * 100
    text = pad + "\n" + _rec(99) + "\n" + _rec(7) + "\n"
    _write(tmp_path / "t.jsonl", text)
    snap = cap_mod.RecoveredUsageSnapshot()
    max_tail = _enc_len(text) - (len(pad) + 1 + len(_rec(99)))
    res = cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path / "t.jsonl", max_tail_bytes=max_tail)
    assert res.last_step_usage is not None and res.last_step_usage[0] == 7


def test_recover_snapshot_offset_inside_crlf_drops_partial_line(tmp_path, monkeypatch):
    """RW-001: offset внутри "\\r\\n" (байт перед offset = b"\\r") -> отбрасывание пустой первой строки -> 99."""
    pad = "P" * 100
    text = pad + "\r\n" + _rec(99) + "\n" + _rec(7) + "\n"
    _write(tmp_path / "t.jsonl", text)
    snap = cap_mod.RecoveredUsageSnapshot()
    max_tail = _enc_len(text) - (len(pad) + 1)
    res = cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path / "t.jsonl", max_tail_bytes=max_tail)
    assert res.last_step_usage is not None and res.last_step_usage[0] == 99


def test_recover_snapshot_offset_inside_multibyte_utf8(tmp_path, monkeypatch):
    """RW-001: offset внутри многобайтового UTF-8 символа не роняет чтение; обрезок отброшен -> 99."""
    emoji = "\U0001F9E0" * 30  # 120 байт
    text = emoji + "\n" + _rec(1) + "\n" + _rec(99) + "\n"
    _write(tmp_path / "t.jsonl", text)
    snap = cap_mod.RecoveredUsageSnapshot()
    max_tail = _enc_len(text) - (_enc_len(emoji) - 1)  # середина последнего emoji
    res = cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path / "t.jsonl", max_tail_bytes=max_tail)
    assert res.last_step_usage is not None and res.last_step_usage[0] == 99


def test_recover_snapshot_adaptive_window_grows_to_fit_long_line(tmp_path, monkeypatch):
    """RW-006: строка длиннее DEFAULT_TAIL_BYTES -> окно удваивается до MAX_ADAPTIVE_TAIL_BYTES."""
    monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: None)
    monkeypatch.setattr(cap_mod, "DEFAULT_TAIL_BYTES", 64)
    monkeypatch.setattr(cap_mod, "MAX_ADAPTIVE_TAIL_BYTES", 256)
    line = json.dumps({"type": "PLANNER_RESPONSE", "step_index": 42, "input_tokens": 42, "output_tokens": 42})
    line = line + " " * (200 - len(line))  # длиннее 64 и 128, влезает в 256
    _write(tmp_path / "t.jsonl", line + "\n")
    res = _run(tmp_path / "t.jsonl", monkeypatch=monkeypatch)
    assert res.last_step_usage is not None and res.last_step_usage[0] == 42
    # явное окно НЕ расширяется: обрезанная единственная строка отброшена -> None
    snap2 = cap_mod.RecoveredUsageSnapshot()
    res2 = cap_mod.recover_step_usage_snapshot("12345678", snap2, select_transcript_fn=lambda _c: tmp_path / "t.jsonl", max_tail_bytes=64)
    assert res2 is snap2 and res2.last_step_usage is None


def test_planner_response_record_dto_contract():
    """RW-002: from_raw принимает только Mapping, валидирует типы/счётчики, extra-поля игнорирует."""
    ok = {"type": "PLANNER_RESPONSE", "step_index": 5, "input_tokens": 10, "cache_read_tokens": 3, "output_tokens": 7, "extra_field": "ignored"}
    parsed = cap_mod.PlannerResponseRecord.from_raw(ok)
    assert parsed is not None and parsed.as_tuple() == (5, 10, 3, 7)
    assert cap_mod.PlannerResponseRecord.from_raw({"type": "PLANNER_RESPONSE", "step_index": 5, "input_tokens": 10, "output_tokens": 7}) is not None
    assert cap_mod.PlannerResponseRecord.from_raw([1, 2, 3]) is None
    assert cap_mod.PlannerResponseRecord.from_raw({"type": "OTHER", "step_index": 1, "input_tokens": 1, "output_tokens": 1}) is None
    assert cap_mod.PlannerResponseRecord.from_raw({"type": "PLANNER_RESPONSE", "step_index": "5", "input_tokens": 1, "output_tokens": 1}) is None
    assert cap_mod.PlannerResponseRecord.from_raw({"type": "PLANNER_RESPONSE", "step_index": -1, "input_tokens": 1, "output_tokens": 1}) is None
    assert cap_mod.PlannerResponseRecord.from_raw({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 1, "output_tokens": -2}) is None
    assert cap_mod.PlannerResponseRecord.from_raw({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": -5}) is None
    assert cap_mod.PlannerResponseRecord.from_raw({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 1, "output_tokens": 1, "cached_tokens": 4, "cache_read_input_tokens": 9}) is None
    alias = {"type": "PLANNER_RESPONSE", "step_index": 2, "input_tokens": 5, "output_tokens": 6, "cache_read_tokens": 4, "cache_creation_tokens": 99}
    parsed_alias = cap_mod.PlannerResponseRecord.from_raw(alias)
    assert parsed_alias is not None and parsed_alias.cache_read_tokens is not None


def test_recover_snapshot_fail_closed_returns_original_snap():
    snap = cap_mod.RecoveredUsageSnapshot()

    def _none_sel(_c: str) -> Path | None:
        return None

    def _boom(_c: str) -> Path | None:
        return (_ for _ in ()).throw(OSError("boom"))

    for bad in (0, False):
        assert cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=_none_sel, max_tail_bytes=bad) is snap
    assert cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=_none_sel) is snap
    assert cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=_boom) is snap


def test_record_usage_non_dict_json_line_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: None)
    _write(tmp_path / "t.jsonl", "[1, 2, 3]\n" + _rec(5))
    assert _run(tmp_path / "t.jsonl", monkeypatch=monkeypatch).last_step_usage[0] == 5


def test_record_usage_negative_cache_is_rejected(monkeypatch):
    monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: -1)
    rec = {"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 2, "output_tokens": 3}
    assert cap_mod._record_usage(rec) is None


def test_prepare_snapshot_already_populated_skips_file_read():
    snap = cap_mod.RecoveredUsageSnapshot(last_step_usage=(3, 1, None, 2))

    def must_not_read(cid: str):
        raise AssertionError("must not read")

    deps = (cap_mod.RecoveredUsageSnapshot(), cap_mod._DEFAULT_CID_RE, must_not_read, cap_mod.RecoveredUsageSnapshot)
    res = cap_mod.prepare_step_usage_snapshot({"conversation_id": "12345678"}, object(), snap, deps)
    assert res is snap and res.last_step_usage[0] == 3


def test_record_usage_rejects_non_dict_directly():
    assert cap_mod._record_usage([1, 2, 3]) is None


def test_record_usage_rejects_mixed_invalid_fields():
    assert cap_mod._record_usage({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": -1, "output_tokens": 3}) is None
    assert cap_mod._record_usage({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 2, "output_tokens": "bad"}) is None


def test_recover_snapshot_short_circuit_never_reads_transcript():
    def must_not_read(cid: str):
        raise AssertionError("must not read")

    empty_snap = cap_mod.RecoveredUsageSnapshot()
    res_empty = cap_mod.recover_step_usage_snapshot(snap=empty_snap, cid="", select_transcript_fn=must_not_read)
    assert res_empty is empty_snap

    filled_snap = cap_mod.RecoveredUsageSnapshot(last_step_usage=(3, 1, None, 2))
    res_filled = cap_mod.recover_step_usage_snapshot(snap=filled_snap, cid="12345678", select_transcript_fn=must_not_read)
    assert res_filled is filled_snap
    assert res_filled.last_step_usage[0] == 3
    assert cap_mod.recover_step_usage_snapshot("12345678", empty_snap, select_transcript_fn=must_not_read, max_tail_bytes=0) is empty_snap


def test_recover_snapshot_finally_closes_real_fd(tmp_path, monkeypatch):
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text('{"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 2, "output_tokens": 3}\n', encoding="utf-8")

    closed: list[int] = []
    real_close = cap_mod.os.close

    def wrapped_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(cap_mod.os, "close", wrapped_close)

    snap = cap_mod.RecoveredUsageSnapshot()

    def select_transcript_fn(cid: str):
        return str(transcript)

    cap_mod.recover_step_usage_snapshot(snap=snap, cid="12345678", select_transcript_fn=select_transcript_fn)
    assert len(closed) == 1


def test_sse_timeout_emitted_text_and_close_partial() -> None:
    """Проверяет _timeout_emitted_text и _close_partial для SseStreamSession."""
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from tests import test_agy_progressive_commit as fixtures

    bridge_dir = str(Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge")
    if bridge_dir not in sys.path:
        sys.path.insert(0, bridge_dir)

    from agy_runtime.sse_stream_helpers import SseStreamSession

    def _flag(_name: str, default: bool = True) -> bool:
        return default

    def _noop(_msg: object) -> None:
        return None

    def _stop_reason() -> str:
        return "stop"

    def _finish() -> None:
        return None

    wire: list[str] = []
    session = SseStreamSession(
        fixtures._handler(wire, None),
        {"model": "m", "conversation_id": "cid-1"},
        (_flag, _noop, _stop_reason),
    )
    session.tool_turn = SimpleNamespace(calls=[], _cap_cutoff=False, finish=_finish)
    session.emitted_stream_text = "s"
    session.fed_raw_text = ""
    assert session._timeout_emitted_text(False) == "s"
    out: dict[str, object] = {"conversation_id": "cid-1"}
    decision = SimpleNamespace(
        target_channel="content",
        notice_text="n",
        finish_reason="",
    )
    session._close_partial(out, decision)
    assert out["graceful_done"] is True
    assert "data: [DONE]\n\n" in wire
