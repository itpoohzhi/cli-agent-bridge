"""Контрактные тесты устойчивости парсинга tool-вызовов и I2-инвариантности."""

from __future__ import annotations

import codecs
import json
import random
from collections.abc import Mapping
from typing import cast

import pytest

from core.tool_block_parsing import loads_tolerant_json
from core.tool_emulation import LiveParserError, NormalizerSinks, StreamNormalizer
from core.tool_mode import ToolMode, ToollessTagPolicy, build_mode_spec
from core.tool_schema_rescue import rescue_unquoted_arg_kv
from core.tool_stream_buffer import DEFAULT_CLOSE_TAG, DEFAULT_OPEN_TAG, ToolStreamBuffer
from core.tool_tail_contract import is_allowed_tail_suffix

_KV_ENVELOPE = '{"name":"read","arguments":{"file_path":"/a.py",offset=0,limit=50}}'
_KV_ALLOWED = frozenset({"file_path", "offset", "limit"})
_KV_EXPECTED: dict[str, object] = {
    "name": "read",
    "arguments": {"file_path": "/a.py", "offset": 0, "limit": 50},
}


def _chunk_utf8(text: str, mode: str) -> list[str]:
    """Разбивает UTF-8 строку на чанки в заданном режиме (whole/1b/7b/random)."""
    if mode == "whole":
        return [text]
    raw = text.encode("utf-8")
    dec = codecs.getincrementaldecoder("utf-8")()
    rng = random.Random(42)
    chunks: list[str] = []
    pos = 0
    while pos < len(raw):
        step = 1 if mode == "1b_utf8" else (7 if mode == "7b_utf8" else rng.randint(1, 13))
        piece = dec.decode(raw[pos : pos + step], final=False)
        if piece:
            chunks.append(piece)
        pos += step
    tail = dec.decode(b"", final=True)
    if tail:
        chunks.append(tail)
    return chunks


def _run_stream(chunks: list[str]) -> tuple[str, str]:
    """Подаёт чанки в ToolStreamBuffer и возвращает запечатанный блок и хвост."""
    buf = ToolStreamBuffer(max_bytes=64 * 1024)
    seen_close = False
    for chunk in chunks:
        closed = buf.append(chunk)
        seen_close = seen_close or closed
    assert seen_close is True
    assert buf.has_close() is True
    return buf.seal()


def _run_normalizer(chunks: list[str]) -> tuple[list[str], list[str], list[object]]:
    """Прогоняет чанки через StreamNormalizer в режиме EMULATE (strict_live=True)."""
    content: list[str] = []
    reasoning: list[str] = []
    calls: list[object] = []
    spec = build_mode_spec(ToolMode.EMULATE, ToollessTagPolicy.ERROR)
    sinks = NormalizerSinks(content.append, reasoning.append, calls.append)
    normalizer = StreamNormalizer.for_mode(spec, sinks, strict_live=True)
    for chunk in chunks:
        normalizer.feed_text(chunk)
    normalizer.finish()
    return content, reasoning, calls


@pytest.mark.parametrize("suffix", [">", "}>", "}}>", "}}>;", ";", '"'])
def test_tail_suffix_ssot_accepts_allowed_patterns(suffix: str) -> None:
    """Проверяет допуск разрешённых хвостовых суффиксов в SSOT-контракте."""
    ok, kind = is_allowed_tail_suffix(suffix)
    assert ok is True
    assert kind


@pytest.mark.parametrize(
    "suffix",
    ['}";', ',{"b":2}', '{"b":2}', "abc", ";;", '"quote"', ";extra"],
)
def test_tail_suffix_ssot_rejects_disallowed_patterns(suffix: str) -> None:
    """Проверяет отклонение запрещённых хвостовых суффиксов в SSOT-контракте."""
    ok, kind = is_allowed_tail_suffix(suffix)
    assert ok is False
    assert isinstance(kind, str)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"items":[{"id":1}]}}>', {"items": [{"id": 1}]}),
        ('{"a":1,}}>', {"a": 1}),
        ('{"a":1}}>;', {"a": 1}),
        ('{"a":1}}>', {"a": 1}),
    ],
)
def test_loads_tolerant_json_accepts_allowed_tail_suffixes(
    raw: str, expected: dict[str, object]
) -> None:
    """Проверяет толерантный разбор JSON с допустимыми хвостовыми суффиксами."""
    assert loads_tolerant_json(raw, json_repair_enabled=True) == expected


def test_loads_tolerant_json_preserves_xml_inside_json_strings() -> None:
    """Проверяет сохранение XML и тегов tool_call внутри JSON-строк."""
    plain_expected: dict[str, object] = {
        "html": '<div class="x">ok</div>',
        "marker": '<tool_call>{"k":1}</tool_call>',
    }
    raw_plain = json.dumps(plain_expected)
    assert loads_tolerant_json(raw_plain, json_repair_enabled=True) == plain_expected
    tail_expected: dict[str, object] = {
        "xml": "<root><item>1</item></root>",
        "end": "</tool_call>",
    }
    raw_tail = json.dumps(tail_expected) + "}}>" + ";"
    assert loads_tolerant_json(raw_tail, json_repair_enabled=True) == tail_expected


@pytest.mark.parametrize(
    "raw",
    [
        "", "   ", '{"a":1}{"b":2}', '{"a":1},{"b":2}', '{"a":1}";',
        '{"a":1};;', '{"a":1}}>;extra', '{"a":[1,2', "not valid json or kv",
    ],
)
def test_loads_tolerant_json_fails_closed_on_malformed_inputs(raw: str) -> None:
    """Проверяет fail-closed отклонение повреждённого JSON-ввода."""
    with pytest.raises(ValueError):
        loads_tolerant_json(raw, json_repair_enabled=True)


def test_loads_tolerant_json_repair_false_and_semicolon_combos() -> None:
    """Проверяет поведение json_repair_enabled=False и комбинаций с точкой с запятой."""
    assert loads_tolerant_json('{"a":1}', json_repair_enabled=False) == {"a": 1}
    with pytest.raises(ValueError):
        loads_tolerant_json('{"a":1};', json_repair_enabled=False)
    with pytest.raises(ValueError):
        loads_tolerant_json('{"a":1}}>;', json_repair_enabled=False)
    assert loads_tolerant_json('{"a":1};', json_repair_enabled=True) == {"a": 1}
    with pytest.raises(ValueError):
        loads_tolerant_json('{"a":1};;', json_repair_enabled=True)
    with pytest.raises(ValueError):
        loads_tolerant_json('{"a":1}";', json_repair_enabled=True)


def test_resilience_kill_switch_off_and_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет отключение и восстановление устойчивости через BRIDGE_TOOL_RESILIENCE_MODE."""
    monkeypatch.setenv("BRIDGE_TOOL_RESILIENCE_MODE", "off")
    assert loads_tolerant_json('{"a":1}', json_repair_enabled=True) == {"a": 1}
    assert loads_tolerant_json('{"a":1};', json_repair_enabled=True) == {"a": 1}
    with pytest.raises(ValueError):
        loads_tolerant_json('{"a":1}}>', json_repair_enabled=True)
    with pytest.raises(ValueError):
        loads_tolerant_json('{"a":1}}>;', json_repair_enabled=True)
    with pytest.raises(ValueError):
        loads_tolerant_json(
            _KV_ENVELOPE, json_repair_enabled=True, allowed_arg_keys=_KV_ALLOWED
        )

    monkeypatch.delenv("BRIDGE_TOOL_RESILIENCE_MODE", raising=False)
    assert loads_tolerant_json('{"a":1}}>', json_repair_enabled=True) == {"a": 1}
    assert loads_tolerant_json('{"a":1}}>;', json_repair_enabled=True) == {"a": 1}
    rescued = loads_tolerant_json(
        _KV_ENVELOPE, json_repair_enabled=True, allowed_arg_keys=_KV_ALLOWED
    )
    assert rescued == _KV_EXPECTED


def test_rescue_unquoted_arg_kv_valid_and_invalid() -> None:
    """Проверяет спасение некавыченных KV-аргументов по схеме и отказ для неизвестных ключей."""
    res = rescue_unquoted_arg_kv(_KV_ENVELOPE, allowed_arg_keys=_KV_ALLOWED)
    assert res.rescued is True
    assert res.text is not None
    assert res.rescued_keys == ("offset", "limit")
    assert res.reason == "rescued"
    assert json.loads(res.text) == _KV_EXPECTED
    assert (
        loads_tolerant_json(_KV_ENVELOPE, json_repair_enabled=True, allowed_arg_keys=_KV_ALLOWED)
        == _KV_EXPECTED
    )

    unknown_raw = '{"name":"read","arguments":{"file_path":"/a.py",bogus=1}}'
    res_unknown = rescue_unquoted_arg_kv(unknown_raw, allowed_arg_keys=_KV_ALLOWED)
    assert res_unknown.rescued is False
    assert res_unknown.text is None
    assert res_unknown.rescued_keys == ()
    with pytest.raises(ValueError):
        loads_tolerant_json(unknown_raw, json_repair_enabled=True, allowed_arg_keys=_KV_ALLOWED)
    mixed_rogue = '{"name":"read","arguments":{"rogue":1,offset=0}}'
    res_mixed = rescue_unquoted_arg_kv(mixed_rogue, allowed_arg_keys=_KV_ALLOWED)
    assert res_mixed.rescued is False and res_mixed.text is None and res_mixed.rescued_keys == ()

    for invalid_raw in ("", "plain prose without equals", '{"a": 1}'):
        res_bad = rescue_unquoted_arg_kv(invalid_raw, allowed_arg_keys=_KV_ALLOWED)
        assert res_bad.rescued is False
        assert res_bad.text is None
        assert res_bad.rescued_keys == ()

    res_no_schema = rescue_unquoted_arg_kv(_KV_ENVELOPE, allowed_arg_keys=None)
    assert res_no_schema.rescued is False
    assert res_no_schema.text is None


def test_stream_normalizer_strict_live_raises_on_unclosed_and_invalid() -> None:
    """Проверяет выброс LiveParserError при незакрытом или битом теге tool_call."""
    with pytest.raises(LiveParserError):
        _run_normalizer(['<tool_call>{"name":"read","arguments":{"file_path":"/a.py"}}'])
    with pytest.raises(LiveParserError):
        _run_normalizer(["<tool_", 'call>{"name":"read"'])
    with pytest.raises(LiveParserError):
        _run_normalizer(['<tool_call>{"name":"read", broken}</tool_call>'])


def _assert_normalizer_invariance(norm_stream: str) -> None:
    """Сверяет I2-инвариантность StreamNormalizer по режимам разбиения чанков."""
    base_c, base_r, base_calls = _run_normalizer(_chunk_utf8(norm_stream, "whole"))
    assert "".join(base_c) == ""
    assert len(base_calls) == 1
    first_call = base_calls[0]
    assert isinstance(first_call, Mapping)
    assert cast(Mapping[str, object], first_call)["name"] == "edit_file"

    for mode in ("1b_utf8", "7b_utf8", "seeded_random"):
        n_chunks = _chunk_utf8(norm_stream, mode)
        assert "".join(n_chunks) == norm_stream
        content, reasoning, calls = _run_normalizer(n_chunks)
        assert ("".join(content), "".join(reasoning), calls) == (
            "".join(base_c),
            "".join(base_r),
            base_calls,
        )


def test_fsm_i2_chunk_invariance() -> None:
    """Проверяет I2-инвариантность к разбиению чанков в буфере и нормализаторе."""
    expected_obj: dict[str, object] = {
        "name": "edit_file",
        "arguments": {
            "note": 'привет 🚀 "</tool_call>" <tag>ok</tag>',
            "items": [{"id": 1}],
        },
    }
    clean_json = json.dumps(expected_obj, ensure_ascii=False)
    payload_json = clean_json + "}}>" + ";"
    expected_block = f"{DEFAULT_OPEN_TAG}{payload_json}{DEFAULT_CLOSE_TAG}"
    stream = f"{expected_block}after-stream"

    base_block, base_rem = _run_stream(_chunk_utf8(stream, "whole"))
    assert base_block == expected_block
    assert base_rem == "after-stream"
    base_inner = base_block.removeprefix(DEFAULT_OPEN_TAG).removesuffix(DEFAULT_CLOSE_TAG)
    assert loads_tolerant_json(base_inner, json_repair_enabled=True) == expected_obj

    for mode in ("1b_utf8", "7b_utf8", "seeded_random"):
        chunks = _chunk_utf8(stream, mode)
        assert "".join(chunks) == stream
        block, rem = _run_stream(chunks)
        assert block == base_block
        assert rem == base_rem
        inner = block.removeprefix(DEFAULT_OPEN_TAG).removesuffix(DEFAULT_CLOSE_TAG)
        assert loads_tolerant_json(inner, json_repair_enabled=True) == expected_obj

    norm_payload = clean_json + "}}>"
    _assert_normalizer_invariance(
        f"{DEFAULT_OPEN_TAG}{norm_payload}{DEFAULT_CLOSE_TAG}after-stream"
    )
