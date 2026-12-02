"""Тесты политики ошибок потока: extract_stream_chunk_error и сквозной SSE-контракт."""

from __future__ import annotations

import ast
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from adapters.passthrough_adapter import (
    PassthroughAdapter,
    PassthroughLimits,
    StreamOutcome,
    relay_sse,
)
from core.passthrough_error_policy import extract_stream_chunk_error
from core.stream_framing import format_sse_event, format_stream_error_sse


def _relay(stream: str) -> tuple[Any, list[bytes]]:
    """Прогоняет сырой SSE через реальный консьюмер relay_sse; возвращает итог и кадры."""
    frames: list[bytes] = []
    outcome = relay_sse(
        io.BytesIO(stream.encode("utf-8")).readline,
        frames.append,
        tool_schemas=None,
        limits=PassthroughLimits(),
    )
    return outcome, frames


def _data_payloads(frames: list[bytes]) -> list[dict[str, Any]]:
    """Извлекает JSON-чанки из записанных SSE-кадров, игнорируя служебные строки."""
    chunks: list[dict[str, Any]] = []
    for line in b"".join(frames).decode("utf-8").splitlines():
        if not line.startswith("data: "):
            continue
        raw = line[len("data: ") :]
        if raw.strip() == "[DONE]":
            continue
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            chunks.append(parsed)
    return chunks


class ExtractStreamChunkErrorTests(unittest.TestCase):
    """Unit-тесты чистой функции извлечения ошибки из чанка."""

    def test_no_error_returns_none(self) -> None:
        """Чанк без ключа error не считается ошибочным."""
        self.assertIsNone(extract_stream_chunk_error({"choices": []}))
        self.assertIsNone(extract_stream_chunk_error({"error": None}))

    def test_mapping_with_code_and_message(self) -> None:
        """Явные code/message возвращаются как есть."""
        chunk = {"error": {"code": "boom", "message": "детали"}}
        self.assertEqual(extract_stream_chunk_error(chunk), ("boom", "детали"))

    def test_mapping_type_fallback(self) -> None:
        """При отсутствии code используется type."""
        chunk = {"error": {"type": "rate_limit", "message": "slow down"}}
        self.assertEqual(
            extract_stream_chunk_error(chunk), ("rate_limit", "slow down")
        )

    def test_mapping_defaults(self) -> None:
        """Пустой mapping даёт дефолтный код и строковое сообщение."""
        result = extract_stream_chunk_error({"error": {}})
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result[0], "upstream_stream_error")
        self.assertTrue(result[1])

    def test_scalar_error(self) -> None:
        """Скалярная ошибка нормализуется в дефолтный код и строку."""
        self.assertEqual(
            extract_stream_chunk_error({"error": "claude exited rc=1"}),
            ("upstream_stream_error", "claude exited rc=1"),
        )

    def test_error_with_choices_still_detected(self) -> None:
        """Ошибка извлекается даже при наличии choices/finish_reason."""
        chunk = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "error": {"code": "stream_error", "message": "fail"},
        }
        self.assertEqual(extract_stream_chunk_error(chunk), ("stream_error", "fail"))


class StreamErrorContractTests(unittest.TestCase):
    """Сквозной контракт: реальный фрейм ошибки против реального SSE-консьюмера."""

    @staticmethod
    def _stream_success(outcome: StreamOutcome) -> bool:
        """Вызывает реальный критерий успеха без инициализации HTTP-адаптера."""
        adapter = SimpleNamespace(_log=lambda _message: None)
        outcome.reader_stopped = True
        return PassthroughAdapter._stream_success(adapter, outcome)

    def test_error_frame_is_not_success(self) -> None:
        """Терминальный error-фрейм фиксируется как ошибка потока, а не 200 OK."""
        stream = format_stream_error_sse("claude exited rc=1", finish_reason="stop")
        outcome, frames = _relay(stream)
        self.assertTrue(outcome.error_emitted)
        self.assertFalse(self._stream_success(outcome))
        payloads = _data_payloads(frames)
        errors = [p["error"] for p in payloads if p.get("error")]
        self.assertTrue(errors, "ошибка должна быть проброшена клиенту")
        self.assertIn("claude exited rc=1", json.dumps(errors, ensure_ascii=False))

    def test_valid_stream_completes_cleanly(self) -> None:
        """Валидный стрим с finish_reason=stop и [DONE] завершается штатно."""
        base = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "m"}
        stream = (
            format_sse_event(
                {**base, "choices": [{"index": 0, "delta": {"content": "ok"}}]}
            )
            + format_sse_event(
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            )
            + format_sse_event("[DONE]")
        )
        outcome, frames = _relay(stream)
        self.assertTrue(outcome.done)
        self.assertFalse(outcome.incomplete)
        self.assertFalse(outcome.error_emitted)
        self.assertTrue(self._stream_success(outcome))
        payloads = _data_payloads(frames)
        self.assertFalse(any(p.get("error") for p in payloads))
        self.assertIn("ok", b"".join(frames).decode("utf-8"))

    def test_error_frame_after_pending_tool_call_closes_cleanly_and_marks_error(
        self,
    ) -> None:
        """Ошибка после pending tool_call закрывает choices, но запрещает успех."""
        pending = {
            "id": "chatcmpl-tool",
            "object": "chat.completion.chunk",
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": None,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": "{}"},
                            }
                        ]
                    },
                }
            ],
        }
        stream = format_sse_event(pending) + format_stream_error_sse(
            "claude exited rc=1", finish_reason="error"
        )
        outcome, frames = _relay(stream)
        self.assertTrue(outcome.error_emitted)
        self.assertTrue(outcome.done)
        self.assertFalse(outcome.incomplete)
        self.assertFalse(self._stream_success(outcome))
        payloads = _data_payloads(frames)
        errors = [p["error"] for p in payloads if p.get("error")]
        self.assertIn("claude exited rc=1", json.dumps(errors, ensure_ascii=False))
        self.assertNotIn(
            "upstream stream ended before finish_reason",
            b"".join(frames).decode("utf-8"),
        )


class PolicyPurityAstTests(unittest.TestCase):
    """AST-контроль: модуль политики не содержит I/O-импортов."""

    def test_no_io_imports(self) -> None:
        """Все импорты core/passthrough_error_policy.py — только чистые модули."""
        path = Path(__file__).resolve().parents[1] / "core" / "passthrough_error_policy.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        forbidden = {
            "os",
            "io",
            "socket",
            "http",
            "pathlib",
            "subprocess",
            "requests",
            "httpx",
            "urllib",
            "asyncio",
            "logging",
            "threading",
            "time",
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [(node.module or "").split(".")[0]]
            else:
                continue
            for name in names:
                self.assertNotIn(name, forbidden, f"I/O-импорт {name} в политике")


if __name__ == "__main__":
    unittest.main()
