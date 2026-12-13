"""Граничные тесты семи выживших ветвлений cap_usage_recovery (W3-2-mut-kill, T-ISO-I1)."""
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

def _write(p: Path, text: str) -> None:
    """Записывает текст транскрипта в файл."""
    p.write_text(text, encoding="utf-8")

def _rec(idx: int) -> str:
    """Валидная PLANNER_RESPONSE-строка с данным step_index."""
    return json.dumps({"type": "PLANNER_RESPONSE", "step_index": idx, "input_tokens": idx, "output_tokens": idx})

def test_preserve_source_cid_empty_ctx_returns_empty_string():
    """ctx=None при пустых out/run возвращает пустую строку."""
    assert cap_mod.preserve_source_cid({}, object()) == ""

def test_preserve_source_cid_invalid_out_filled_from_ctx():
    """Невалидный conversation_id из out заменяется валидным из ctx."""
    out = {"conversation_id": "BAD!!"}
    cid = "12345678"
    assert cap_mod.preserve_source_cid(out, object(), {"conversation_id": cid}) == cid
    assert out["conversation_id"] == cid

def test_recover_snapshot_directory_path_returns_original_snap(tmp_path, monkeypatch):
    """Каталог (S_ISREG False) -> пустой хвост -> исходный snap."""
    monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: None)
    snap = cap_mod.RecoveredUsageSnapshot()
    assert cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path) is snap

def test_recover_snapshot_tail_truncation_drops_first_line(tmp_path, monkeypatch):
    """offset>0 отбрасывает первую строку хвоста и берёт валидный последний шаг."""
    monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: None)
    pad = "P" * 100
    text = pad + "\n" + _rec(99) + "\n" + _rec(7) + "\n"
    _write(tmp_path / "t.jsonl", text)
    snap = cap_mod.RecoveredUsageSnapshot()
    max_tail = len(text) - (len(pad) + 1)
    res = cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path / "t.jsonl", max_tail_bytes=max_tail)
    assert res.last_step_usage is not None and res.last_step_usage[0] == 7

def test_recover_snapshot_fail_closed_returns_original_snap():
    """Нечисый max_tail_bytes, None-путь и OSError селектора возвращают исходный snap."""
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
    """Строка [1, 2, 3] пропускается, берётся валидный PLANNER_RESPONSE."""
    monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: None)
    _write(tmp_path / "t.jsonl", "[1, 2, 3]\n" + _rec(5))
    snap = cap_mod.RecoveredUsageSnapshot()
    res = cap_mod.recover_step_usage_snapshot("12345678", snap, select_transcript_fn=lambda _c: tmp_path / "t.jsonl")
    assert res.last_step_usage is not None and res.last_step_usage[0] == 5

def test_record_usage_negative_cache_is_rejected(monkeypatch):
    """Отрицательный cache_read_tokens отбрасывается: _record_usage возвращает None."""
    monkeypatch.setattr(cap_mod, "extract_cache_read_tokens", lambda _r: -1)
    rec = {"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 2, "output_tokens": 3}
    assert cap_mod._record_usage(rec) is None

def test_prepare_snapshot_already_populated_skips_file_read():
    """Если last_step_usage уже не None, исходный snap возвращается без чтения файла."""
    snap = cap_mod.RecoveredUsageSnapshot(last_step_usage=(3, 1, None, 2))
    def must_not_read(cid: str):
        raise AssertionError("must not read")
    deps = (cap_mod.RecoveredUsageSnapshot(), cap_mod._DEFAULT_CID_RE, must_not_read, cap_mod.RecoveredUsageSnapshot)
    res = cap_mod.prepare_step_usage_snapshot({"conversation_id": "12345678"}, object(), snap, deps)
    assert res is snap and res.last_step_usage[0] == 3


def test_record_usage_rejects_non_dict_directly():
    """Прямой вызов _record_usage с не-dict значением: мутация isinstance-фильтра на строке 92 должна падать."""
    assert cap_mod._record_usage([1, 2, 3]) is None


def test_record_usage_rejects_mixed_invalid_fields():
    """Смешанные валидные и невалидные поля: and->or мутация на строке 99 должна отбрасываться (None)."""
    assert cap_mod._record_usage({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": -1, "output_tokens": 3}) is None
    assert cap_mod._record_usage({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 2, "output_tokens": "bad"}) is None


def test_recover_snapshot_short_circuit_never_reads_transcript():
    """or->and мутация на строке 137: ранний return при cid='' или заполненном snap не должен читать файл."""
    def must_not_read(cid: str):
        raise AssertionError("must not read")

    empty_snap = cap_mod.RecoveredUsageSnapshot()
    res_empty = cap_mod.recover_step_usage_snapshot(snap=empty_snap, cid="", select_transcript_fn=must_not_read)
    assert res_empty is empty_snap

    filled_snap = cap_mod.RecoveredUsageSnapshot(last_step_usage=(3, 1, None, 2))
    res_filled = cap_mod.recover_step_usage_snapshot(snap=filled_snap, cid="12345678", select_transcript_fn=must_not_read)
    assert res_filled is filled_snap
    assert res_filled.last_step_usage[0] == 3


def test_recover_snapshot_finally_closes_real_fd(tmp_path, monkeypatch):
    """Мутация >= -> < в finally (строка 83) должна ловиться: реальный прогон обязан закрыть fd ровно один раз."""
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
