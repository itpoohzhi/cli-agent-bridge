"""Тесты производительности, потокобезопасности и лимитов памяти ToolStreamBuffer."""

from __future__ import annotations

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from typing import cast

import pytest

from core.tool_emulation import NormalizerSinks, StreamNormalizer
from core.tool_mode import ToolMode, ToollessTagPolicy, build_mode_spec
from core.tool_stream_buffer import DEFAULT_CLOSE_TAG, DEFAULT_OPEN_TAG, ToolStreamBuffer


def _make_payload(target_bytes: int, marker: str = "x") -> str:
    """Создаёт JSON-полезную нагрузку заданного размера в байтах."""
    prefix = '{"name":"write_file","arguments":{"content":"'
    suffix = '"}}'
    fill_len = max(1, target_bytes - len(prefix) - len(suffix))
    body = (marker * ((fill_len // len(marker)) + 1))[:fill_len]
    return f"{prefix}{body}{suffix}"


def _slice_chunks(text: str, chunk_size: int) -> list[str]:
    """Разбивает строку на последовательные чанки фиксированной длины."""
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


def _feed_buffer(
    chunks: list[str], *, max_bytes: int = 512 * 1024
) -> tuple[str, str, int]:
    """Подаёт чанки в ToolStreamBuffer и возвращает (block, remainder, peak_bytes)."""
    buf = ToolStreamBuffer(max_bytes=max_bytes)
    seen_close = False
    for chunk in chunks:
        closed = buf.append(chunk)
        seen_close = seen_close or closed
    assert seen_close is True
    assert buf.has_close() is True
    peak = buf.peak_bytes()
    block, remainder = buf.seal()
    return block, remainder, peak


def _feed_normalizer(chunks: list[str]) -> tuple[str, int]:
    """Прогоняет чанки через StreamNormalizer и возвращает (content, calls_count)."""
    content: list[str] = []
    reasoning: list[str] = []
    calls: list[object] = []
    spec = build_mode_spec(ToolMode.EMULATE, ToollessTagPolicy.ERROR)
    sinks = NormalizerSinks(content.append, reasoning.append, calls.append)
    normalizer = StreamNormalizer.for_mode(spec, sinks, strict_live=True)
    for chunk in chunks:
        normalizer.feed_text(chunk)
    normalizer.finish()
    return "".join(content), len(calls)


def _measure_median_buffer(chunks: list[str], *, runs: int = 5, reps: int = 3) -> float:
    """Измеряет медианное время обработки чанков буфером ToolStreamBuffer."""
    _feed_buffer(chunks)
    samples: list[float] = []
    for _ in range(runs):
        start = time.perf_counter()
        for _ in range(reps):
            _feed_buffer(chunks)
        samples.append(time.perf_counter() - start)
    return statistics.median(samples)


def _measure_median_normalizer(chunks: list[str], *, runs: int = 5) -> float:
    """Измеряет медианное время обработки чанков нормализатором StreamNormalizer."""
    _feed_normalizer(chunks)
    samples: list[float] = []
    for _ in range(runs):
        start = time.perf_counter()
        _feed_normalizer(chunks)
        samples.append(time.perf_counter() - start)
    return statistics.median(samples)


def test_tool_stream_buffer_chunked_close_and_escaped_quotes() -> None:
    """Проверяет закрытие тега по чанкам и экранированные кавычки внутри JSON."""
    buf = ToolStreamBuffer(max_bytes=64 * 1024)
    inner_parts = [
        '{"name":"write_file","arguments":{"content":"prefix ',
        r'\"</tool_call>\" and ' + "\\",
        r'"</tool_call>\" done\\"}}',
    ]
    intermediate_chunks = ["<tool_", "call>", *inner_parts, "</tool_"]
    for chunk in intermediate_chunks:
        assert buf.append(chunk) is False
        assert buf.has_close() is False

    assert buf.append("call>after-tail") is True
    assert buf.has_close() is True
    block, remainder = buf.seal()
    inner_payload = "".join(inner_parts)
    assert block == f"{DEFAULT_OPEN_TAG}{inner_payload}{DEFAULT_CLOSE_TAG}"
    assert remainder == "after-tail"

    extracted = block.removeprefix(DEFAULT_OPEN_TAG).removesuffix(DEFAULT_CLOSE_TAG)
    parsed = cast(dict[str, object], json.loads(extracted))
    arguments = cast(dict[str, object], parsed["arguments"])
    assert arguments["content"] == 'prefix "</tool_call>" and "</tool_call>" done\\'


def test_tool_stream_buffer_bounded_memory_and_overflow() -> None:
    """Проверяет точный лимит max_bytes, переполнение (в т.ч. UTF-8) и reset()."""
    exact_stream = f'{DEFAULT_OPEN_TAG}{{"a":"1234"}}{DEFAULT_CLOSE_TAG}'
    exact_len = len(exact_stream.encode("utf-8"))
    buf_exact = ToolStreamBuffer(max_bytes=exact_len)
    assert buf_exact.append(exact_stream) is True
    assert buf_exact.has_close() is True
    assert buf_exact.peak_bytes() == exact_len
    assert buf_exact.seal() == (exact_stream, "")

    buf_reset = ToolStreamBuffer(max_bytes=128)
    assert buf_reset.append(f'{DEFAULT_OPEN_TAG}{{"a":"1234"') is False
    assert buf_reset.open_bytes() > 0
    buf_reset.reset()
    assert buf_reset.open_bytes() == 0
    assert buf_reset.has_close() is False

    buf_inc = ToolStreamBuffer(max_bytes=64)
    assert buf_inc.append(f'{DEFAULT_OPEN_TAG}{{"a":"' + "x" * 30) is False
    assert buf_inc.has_close() is False
    with pytest.raises(ValueError, match="max_bytes"):
        buf_inc.append("y" * 20)

    buf_utf8 = ToolStreamBuffer(max_bytes=20)
    assert buf_utf8.append(DEFAULT_OPEN_TAG) is False
    with pytest.raises(ValueError, match="max_bytes"):
        buf_utf8.append("ж" * 6)

    buf_single = ToolStreamBuffer(max_bytes=128)
    with pytest.raises(ValueError, match="max_bytes"):
        buf_single.append(f"{DEFAULT_OPEN_TAG}{_make_payload(256)}{DEFAULT_CLOSE_TAG}")


def test_tool_stream_buffer_linear_scaling_and_latency() -> None:
    """Проверяет линейность O(N), задержку и ограничение peak_bytes для буфера."""
    payload_16 = _make_payload(16 * 1024)
    payload_128 = _make_payload(128 * 1024)
    expected_16 = f"{DEFAULT_OPEN_TAG}{payload_16}{DEFAULT_CLOSE_TAG}"
    expected_128 = f"{DEFAULT_OPEN_TAG}{payload_128}{DEFAULT_CLOSE_TAG}"
    chunks_16 = _slice_chunks(expected_16 + "tail", 256)
    chunks_128 = _slice_chunks(expected_128 + "tail", 256)

    block_16, rem_16, peak_16 = _feed_buffer(chunks_16)
    assert block_16 == expected_16
    assert rem_16 == "tail"
    assert peak_16 <= 64 * 1024

    block_128, rem_128, peak_128 = _feed_buffer(chunks_128)
    assert block_128 == expected_128
    assert rem_128 == "tail"
    assert peak_128 <= 262144

    t_16 = _measure_median_buffer(chunks_16)
    t_128 = _measure_median_buffer(chunks_128)
    assert t_16 > 0.0
    assert t_128 > 0.0
    assert (t_128 / t_16) <= 12.0
    assert (t_128 / 3.0) < 1.0


def test_stream_normalizer_linear_scaling_7b_chunks() -> None:
    """Проверяет O(N)-масштабирование StreamNormalizer на 7-байтовых чанках."""
    payload_16 = _make_payload(16 * 1024)
    payload_128 = _make_payload(128 * 1024)
    stream_16 = f"{DEFAULT_OPEN_TAG}{payload_16}{DEFAULT_CLOSE_TAG}tail"
    stream_128 = f"{DEFAULT_OPEN_TAG}{payload_128}{DEFAULT_CLOSE_TAG}tail"
    chunks_16 = _slice_chunks(stream_16, 7)
    chunks_128 = _slice_chunks(stream_128, 7)

    rem_16, calls_16 = _feed_normalizer(chunks_16)
    assert rem_16 == ""
    assert calls_16 == 1

    rem_128, calls_128 = _feed_normalizer(chunks_128)
    assert rem_128 == ""
    assert calls_128 == 1

    t_16 = _measure_median_normalizer(chunks_16)
    t_128 = _measure_median_normalizer(chunks_128)
    assert t_16 > 0.0
    assert t_128 > 0.0
    assert (t_128 / t_16) <= 12.0


def test_tool_stream_buffer_20_concurrent_streams() -> None:
    """Проверяет независимую работу 20 конкурентных экземпляров ToolStreamBuffer."""

    def _run_worker(idx: int) -> tuple[int, str, str]:
        """Выполняет потоковый разбор одного блока в рабочем потоке."""
        obj = {
            "name": "note",
            "arguments": {
                "id": idx,
                "body": f'текст-{idx} "</tool_call>" ' + ("a" * 2048),
            },
        }
        inner_payload = json.dumps(obj, ensure_ascii=False)
        expected_block = f"{DEFAULT_OPEN_TAG}{inner_payload}{DEFAULT_CLOSE_TAG}"
        expected_rem = f"rem-{idx}"
        chunks = _slice_chunks(expected_block + expected_rem, 64)
        block, remainder, peak = _feed_buffer(chunks)
        assert block == expected_block
        assert remainder == expected_rem
        assert peak <= 64 * 1024
        return idx, block, remainder

    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [pool.submit(_run_worker, i) for i in range(20)]
        results = [fut.result(timeout=10.0) for fut in futures]

    assert len(results) == 20
    assert {item[0] for item in results} == set(range(20))
