"""EYE-35048 / ADR-0020: RepetitionGuard — детект зацикливания и защита от FP."""

from __future__ import annotations

import io
import json
import os
import sys
from types import SimpleNamespace
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
from adapters.passthrough_adapter import (  # noqa: E402
    PassthroughAdapter,
    PassthroughLimits,
    relay_sse,
)
from core.backend_adapter import TurnResult  # noqa: E402
from core.tool_emulation import (  # noqa: E402
    LiveParserError,
    RepetitionGuard,
    RepetitionLoopDetected,
    ToolCallParser,
    _strip_code_for_guard,
)


class Collector:
    def __init__(self):
        self.content = []
        self.calls = []

    def on_content(self, text):
        self.content.append(text)

    def on_call(self, call):
        self.calls.append(call)


def _frame(payload) -> bytes:
    return b"data: " + json.dumps(payload).encode("utf-8") + b"\n\n"


def _content_chunk(text: str) -> bytes:
    return _frame(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m",
            "choices": [
                {"index": 0, "delta": {"content": text}, "finish_reason": None}
            ],
        }
    )


DONE = b"data: [DONE]\n\n"


class TestRepetitionGuard(unittest.TestCase):
    def test_repetition_guard_detects_placeholder_loop(self):
        guard = RepetitionGuard()
        _, detected = guard.feed("\n\n_placeholder" * 25)
        self.assertTrue(detected)
        self.assertTrue(guard.detected)

    def test_repetition_guard_detects_placeholder_across_chunks(self):
        guard = RepetitionGuard(max_repeats=20)
        detected = False
        for _ in range(25):
            _, detected = guard.feed("\n\n_placeholder")
        self.assertTrue(detected)

    def test_repetition_guard_threshold_boundary(self):
        guard = RepetitionGuard(max_repeats=5)
        _, detected = guard.feed("_placeholder " * 4)
        self.assertFalse(detected)
        _, detected = guard.feed("_placeholder ")
        self.assertTrue(detected)

    def test_repetition_guard_natural_text_not_blocked(self):
        guard = RepetitionGuard()
        text = (
            "the quick brown fox jumps over the lazy dog. "
            "the dog was not amused, and the fox ran away. "
        ) * 4
        _, detected = guard.feed(text)
        self.assertFalse(detected)
        self.assertFalse(guard.detect(text))

    def test_repetition_guard_disabled_never_detects(self):
        guard = RepetitionGuard(enabled=False)
        _, detected = guard.feed("\n\n_placeholder" * 100)
        self.assertFalse(detected)

    def test_repetition_guard_repeated_markdown_table_not_detected(self):
        table = "| Status | Count | Result |\n| --- | --- | --- |\n"
        table += "| OK | 0 | PASS |\n" * 40
        guard = RepetitionGuard()
        self.assertFalse(guard.feed(table)[1])
        self.assertFalse(guard.detect(table))
        self.assertTrue(guard.feed("_placeholder " * 25)[1])

    def test_repetition_guard_numeric_vectors_not_detected(self):
        for vector in (", ".join(["0"] * 40), " ".join(["0.0"] * 40)):
            with self.subTest(vector=vector):
                guard = RepetitionGuard()
                self.assertFalse(guard.feed(vector)[1])
                self.assertFalse(guard.detect(vector))
        for loop in ("_placeholder ", "hello, ", "repeat this phrase ", "@tag "):
            with self.subTest(loop=loop):
                self.assertTrue(RepetitionGuard().feed(loop * 25)[1])

    def test_repetition_guard_false_positive_protections(self):
        guard = RepetitionGuard()
        code_block = "```python\n" + "_placeholder\n" * 40 + "```\n"
        _, detected = guard.feed(code_block)
        self.assertFalse(detected, "повторы внутри fenced-кода не детектятся")

        guard = RepetitionGuard()
        _, detected = guard.feed("\n" * 60 + " " * 40 + "\t" * 30)
        self.assertFalse(detected, "чистый whitespace не детектится")

        guard = RepetitionGuard()
        _, detected = guard.feed(("---\n" * 30) + ("===\n" * 30) + ("***\n" * 30))
        self.assertFalse(detected, "markdown-разделители не детектятся")

        # Списки инлайн-кода через запятую (сессия 73c65940, шаг 95)
        guard = RepetitionGuard()
        tags = ", ".join(f"`@user_{i}`" for i in range(30))
        _, detected = guard.feed(tags)
        self.assertFalse(detected, "список инлайн-кода через запятую не должен триггерить FP")

        # Списки обычных тегов через запятую без кодовых кавычек
        guard = RepetitionGuard()
        plain_tags = ", ".join(f"@user_{i}" for i in range(30))
        _, detected = guard.feed(plain_tags)
        self.assertFalse(detected, "список обычных тегов через запятую не должен триггерить FP")

    def test_repetition_guard_markdown_table_across_arbitrary_chunk_sizes(self):
        table = "| ColA | ColB |\n| --- | --- |\n" + ("| val | 0 |\n" * 40)
        prose = "The expression a || b is true.\n" * 100
        for chunk_size in (1, 7, 11, 13, 17, 19, 23, 31):
            with self.subTest(chunk_size=chunk_size):
                guard = RepetitionGuard()
                detected = False
                for idx in range(0, len(table), chunk_size):
                    _, hit = guard.feed(table[idx : idx + chunk_size])
                    detected = detected or hit
                self.assertFalse(detected)

                prose_detected = False
                for idx in range(0, len(prose), chunk_size):
                    _, hit = guard.feed(prose[idx : idx + chunk_size])
                    prose_detected = prose_detected or hit
                self.assertTrue(prose_detected)

    def test_repetition_guard_pipe_prose_and_non_table_pipes_detected(self):
        samples = (
            ("double_pipe_prose", "The expression a || b is true.\n" * 100),
            ("single_pipe_loop", "| repeated loop line\n" * 30),
        )
        for name, text in samples:
            with self.subTest(case=name):
                self.assertTrue(RepetitionGuard().detect(text))
                self.assertTrue(RepetitionGuard().feed(text)[1])
                chunked = RepetitionGuard()
                detected = False
                for idx in range(0, len(text), 17):
                    _, hit = chunked.feed(text[idx : idx + 17])
                    detected = detected or hit
                self.assertTrue(detected)

        table = "| ColA | ColB |\n| --- | --- |\n" + ("| val | 0 |\n" * 40)
        chunked_table = RepetitionGuard()
        table_detected = False
        for line in table.splitlines(keepends=True):
            _, hit = chunked_table.feed(line)
            table_detected = table_detected or hit
        self.assertFalse(table_detected)
        self.assertFalse(RepetitionGuard().detect(table))
        self.assertTrue(
            chunked_table.feed("The expression a || b is true.\n" * 100)[1]
        )

        zeros = ", ".join(["0"] * 40)
        self.assertFalse(RepetitionGuard().feed(zeros)[1])
        self.assertFalse(RepetitionGuard().detect(zeros))

    def test_repetition_guard_chunk_invariance_numeric_tails_and_prose_pipes(self):
        from core.tool_emulation import (
            _strip_code_for_guard as strip_code_for_guard,
        )

        ids_text = "".join(f"id {i}\n" for i in range(1, 41))
        prose_pipes = "Total | --- | --- |\n" + ("| same line\n" * 100)
        cases = (
            ("ids_text", ids_text, False),
            ("prose_pipes", prose_pipes, True),
        )
        chunk_sizes = (1, 7, 11, 13, 17, 19, 23, 31)
        for name, text, expected_detected in cases:
            expected_cleaned, expected_state = strip_code_for_guard(
                text, None, final=True
            )
            self.assertIsNone(expected_state)
            self.assertEqual(RepetitionGuard().detect(text), expected_detected)
            for chunk_size in chunk_sizes:
                with self.subTest(case=name, chunk_size=chunk_size):
                    state = None
                    parts: list[str] = []
                    guard = RepetitionGuard()
                    detected = False
                    for idx in range(0, len(text), chunk_size):
                        chunk = text[idx : idx + chunk_size]
                        cleaned_chunk, state = strip_code_for_guard(chunk, state)
                        parts.append(cleaned_chunk)
                        _, hit = guard.feed(chunk)
                        detected = detected or hit
                    tail_cleaned, tail_state = strip_code_for_guard(
                        "", state, final=True
                    )
                    parts.append(tail_cleaned)
                    self.assertIsNone(tail_state)
                    self.assertEqual("".join(parts), expected_cleaned)
                    self.assertEqual(detected, expected_detected)

    def test_repetition_guard_unicode_line_separators_after_table(self):
        table = "| ColA | ColB |\n| --- | --- |\n" + ("| val | 0 |\n" * 40)
        for sep in ("\v", "\f", "\u0085", "\u2028", "\u2029"):
            with self.subTest(sep=repr(sep)):
                guard = RepetitionGuard()
                _, table_hit = guard.feed(table)
                self.assertFalse(table_hit)
                _, detected = guard.feed(
                    sep + ("The expression a || b is true.\n" * 100)
                )
                self.assertTrue(detected)

    def _assert_guard_chunk_invariance(
        self,
        text: str,
        chunk_sizes: tuple[int, ...],
        expected_detected: bool,
        *,
        expect_in_table: bool = False,
        followup: str = "",
        followup_detected: bool = False,
    ) -> None:
        from core.tool_emulation import _strip_code_for_guard as strip_code_for_guard

        expected_cleaned, expected_state = strip_code_for_guard(text, None, final=True)
        if expect_in_table:
            self.assertIsNotNone(expected_state)
            assert expected_state is not None
            self.assertTrue(expected_state[3])
        else:
            self.assertIsNone(expected_state)
        self.assertEqual(RepetitionGuard().detect(text), expected_detected)
        for chunk_size in chunk_sizes:
            with self.subTest(chunk_size=chunk_size):
                state, parts, guard, detected = None, [], RepetitionGuard(), False
                for idx in range(0, len(text), chunk_size):
                    chunk = text[idx : idx + chunk_size]
                    cleaned, state = strip_code_for_guard(chunk, state)
                    parts.append(cleaned)
                    _, hit = guard.feed(chunk)
                    detected = detected or hit
                tail, tail_state = strip_code_for_guard("", state, final=True)
                parts.append(tail)
                self.assertEqual("".join(parts), expected_cleaned)
                self.assertEqual(tail_state, expected_state)
                self.assertEqual(detected, expected_detected)
                if followup:
                    self.assertEqual(guard.feed(followup)[1], followup_detected)

    def test_repetition_guard_chunk_invariance_long_numeric_and_fence(self):
        from core.tool_emulation import _strip_code_for_guard as strip_code_for_guard

        numeric = ("1 " * 640) + "\n"
        self._assert_guard_chunk_invariance(numeric, (1279, 1280, 1281), False)
        out1, state = strip_code_for_guard("1 " * 640, None)
        out2, state = strip_code_for_guard("\n", state)
        out3, state = strip_code_for_guard("", state, final=True)
        self.assertEqual(out1 + out2 + out3, "")
        self.assertIsNone(state)

        fence_text = "```\n" + ("```" + " " * 1277) + "\nhello\n"
        self._assert_guard_chunk_invariance(fence_text, (1279, 1280, 1281), False)
        state, parts = None, []
        for chunk in ("```\n", "```" + " " * 1277, "\n", "hello\n"):
            cleaned, state = strip_code_for_guard(chunk, state)
            parts.append(cleaned)
        tail, state = strip_code_for_guard("", state, final=True)
        self.assertEqual("".join(parts) + tail, "hello\n")
        self.assertIsNone(state)

    def test_repetition_guard_chunk_invariance_long_table_row(self):
        long_row = "| " + ("1 | " * 400) + "\n"
        table = "| ColA | ColB |\n| --- | --- |\n" + (long_row * 40)
        self._assert_guard_chunk_invariance(
            table, (1, 7, 64, 127), False, expect_in_table=True
        )

    def test_repetition_guard_chunk_invariance_empty_table_cells(self):
        table = "| A | B | C |\n| --- | --- | --- |\n" + ("| a || b |\n" * 100)
        self._assert_guard_chunk_invariance(
            table,
            (1, 3, 5, 11),
            False,
            expect_in_table=True,
            followup="The expression a || b is true.\n" * 100,
            followup_detected=True,
        )

    def test_repetition_guard_chunk_invariance_crlf_table(self):
        table = "| ColA | ColB |\r\n| --- | --- |\r\n" + ("| val | 0 |\r\n" * 40)
        self._assert_guard_chunk_invariance(
            table,
            (1, 7, 13),
            False,
            expect_in_table=True,
            followup="The expression a || b is true.\r\n" * 100,
            followup_detected=True,
        )

    def test_repetition_guard_cr_emitted_then_skipped_table_separator(self) -> None:
        text = "hello\r| --- | --- |\r\n"
        expected_text, expected_state = _strip_code_for_guard(text, final=True)
        self.assertEqual(expected_text, "hello\r")

        state, parts = None, []
        for chunk in ("hello\r| --- | --- |\r", "\n"):
            cleaned, state = _strip_code_for_guard(chunk, state)
            parts.append(cleaned)
        self.assertEqual("".join(parts), expected_text)
        self.assertEqual(state, expected_state)
        tail, state = _strip_code_for_guard("", state, final=True)
        self.assertEqual("".join(parts) + tail, expected_text)
        self.assertEqual(state, expected_state)

        seq = "alpha\r\n| --- | --- |\r\nbeta\r\n| --- | --- |\r\n"
        seq_expected_text, seq_expected_state = _strip_code_for_guard(seq, final=True)
        self.assertEqual(seq_expected_text, "alpha\r\nbeta\r\n")
        seq_state, seq_parts = None, []
        seq_chunks = (
            "alpha\r",
            "\n| --- | --- |\r",
            "\nbeta\r",
            "\n| --- | --- |\r",
            "\n",
        )
        for chunk in seq_chunks:
            cleaned, seq_state = _strip_code_for_guard(chunk, seq_state)
            seq_parts.append(cleaned)
        seq_tail, seq_state = _strip_code_for_guard("", seq_state, final=True)
        self.assertEqual("".join(seq_parts) + seq_tail, seq_expected_text)
        self.assertEqual(seq_state, seq_expected_state)

    def test_repetition_guard_trailing_pipe_table_row_chunk_invariance(self) -> None:
        sep = "| --- | --- |\n"
        body = "a || b " * 300
        text = sep + body + "|\n"
        expected_text, expected_state = _strip_code_for_guard(text, final=True)
        self.assertEqual(expected_text, "")
        self.assertIsNotNone(expected_state)
        if expected_state is not None:
            self.assertTrue(expected_state[3])

        state, parts = None, []
        for chunk in (sep, body, "|\n"):
            cleaned, state = _strip_code_for_guard(chunk, state)
            parts.append(cleaned)
        self.assertEqual("".join(parts), expected_text)
        self.assertEqual(state, expected_state)
        tail, state = _strip_code_for_guard("", state, final=True)
        self.assertEqual("".join(parts) + tail, expected_text)
        self.assertEqual(state, expected_state)

    def test_repetition_guard_exact_session_73c65940_step_95_reproduction(self):
        # Дословный фрагмент шага 95 из сессии session-73c65940
        verbatim_step_95 = (
            "Аккаунты для мониторинга: "
            "`@AIatMeta`, `@Alibaba_Qwen`, `@DrJimFan`, `@karpathy`, `@ylecun`, "
            "`@sama`, `@gdb`, `@ilyasut`, `@AnthropicAI`, `@GoogleDeepMind`, "
            "`@OpenAI`, `@MistralAI`, `@Cohere`, `@hwchase17`, `@swyx`, "
            "`@bindureddy`, `@emostaque`, `@rasbt`, `@hardmaru`, `@shaboris`, "
            "`@alexandr_wang`, `@natfriedman`"
        )
        guard = RepetitionGuard()
        _, detected = guard.feed(verbatim_step_95)
        self.assertFalse(detected, "Дословный шаг 95 не должен приводить к FP")

        # Проверка через ToolCallParser (сквозной путь, вызывавший LiveParserError -> 502 malformed tool call)
        c = Collector()
        p = ToolCallParser(c.on_content, c.on_call, strict_live=True)
        p.feed(verbatim_step_95)
        p.finish()
        self.assertEqual("".join(c.content), verbatim_step_95)

        # Таблицы Markdown с вертикальными чертами
        guard = RepetitionGuard()
        table_row = "| " + " | ".join(f"col_{i}" for i in range(25)) + " |\n"
        _, detected = guard.feed(table_row * 3)
        self.assertFalse(detected, "вертикальные черты Markdown не должны триггерить FP")

    def test_repetition_guard_detects_emoji_loop(self):
        guard = RepetitionGuard(max_repeats=10)
        _, detected = guard.feed("🚀 " * 9)
        self.assertFalse(detected)
        _, detected = guard.feed("🚀 ")
        self.assertTrue(detected)

    def test_repetition_guard_detects_repeated_words_with_punctuation(self):
        guard = RepetitionGuard(max_repeats=10)
        _, detected = guard.feed("hello, " * 9)
        self.assertFalse(detected)
        _, detected = guard.feed("hello, ")
        self.assertTrue(detected)

    def test_repetition_guard_detects_repeated_words_with_standalone_separators(self):
        # Проверяем, что когда разделитель идёт отдельным токеном, счётчик не сбрасывается и цикл ловится
        guard = RepetitionGuard(max_repeats=10)
        _, detected = guard.feed("word , " * 9)
        self.assertFalse(detected)
        _, detected = guard.feed("word , ")
        self.assertTrue(detected)

        # Разделитель точка с запятой
        guard = RepetitionGuard(max_repeats=10)
        _, detected = guard.feed("item ; " * 9)
        self.assertFalse(detected)
        _, detected = guard.feed("item ; ")
        self.assertTrue(detected)

        # Разделитель дефис
        guard = RepetitionGuard(max_repeats=10)
        _, detected = guard.feed("token - " * 9)
        self.assertFalse(detected)
        _, detected = guard.feed("token - ")
        self.assertTrue(detected)

    def test_repetition_guard_punctuation_edge_cases(self):
        # Естественные цепочки многоточий и разделителей не должны вызывать ложных срабатываний
        guard = RepetitionGuard()
        text = "... ... ... ... ... ... ... ... ... ... ... ... ... ... ... ... ... ... ... ..."
        _, detected = guard.feed(text)
        self.assertFalse(detected, "цепочки многоточий не должны триггерить FP")

        # Комбинации знаков препинания (?! , ; -) в естественном тексте
        guard = RepetitionGuard()
        mixed_punct = "!? ... ,,, ;;; --- ___ " * 10
        _, detected = guard.feed(mixed_punct)
        self.assertFalse(detected, "смешанная пунктуация не должна триггерить FP")

    def test_repetition_guard_loop_outside_code_still_detected(self):
        guard = RepetitionGuard()
        text = "```\nsome code\n```\n" + "\n\n_placeholder" * 25
        _, detected = guard.feed(text)
        self.assertTrue(detected)

    def test_repetition_guard_reset(self):
        guard = RepetitionGuard()
        guard.feed("\n\n_placeholder" * 25)
        self.assertTrue(guard.detected)
        guard.reset()
        self.assertFalse(guard.detected)
        _, detected = guard.feed("normal text")
        self.assertFalse(detected)

    def test_strict_live_parser_raises_on_repetition_loop(self):
        c = Collector()
        p = ToolCallParser(c.on_content, c.on_call, strict_live=True)
        with self.assertRaises((RepetitionLoopDetected, LiveParserError)):
            p.feed("\n\n_placeholder" * 25)
            p.finish()

    def test_core_does_not_read_environ(self):
        source = (
            Path(__file__).resolve().parent.parent / "core" / "tool_emulation.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("os.environ", source)
        self.assertNotIn("environ", source)

    def test_repetition_guard_dynamic_capacity_detects_1000_repeats_of_64char_token(self):
        guard = RepetitionGuard(max_repeats=1000, max_token_len=64)
        expected_max = max(32768, (1000 + 10) * (64 + 4))
        self.assertEqual(expected_max, 68680)
        self.assertEqual(guard._max_buffer, expected_max)
        self.assertEqual(guard._keep_buffer, expected_max // 2)

        token_64 = "a" * 64
        _, detected = guard.feed((token_64 + " ") * 999)
        self.assertFalse(detected)
        _, detected = guard.feed(token_64 + " ")
        self.assertTrue(detected)
        self.assertTrue(guard.detected)

        guard_stream = RepetitionGuard(max_repeats=1000, max_token_len=64)
        detected_stream = False
        for _ in range(100):
            _, detected_stream = guard_stream.feed((token_64 + "\n") * 10)
        self.assertTrue(detected_stream)

    def test_strip_code_for_guard_tracks_unmatched_inline_backticks_across_chunks_and_lines(self):
        c1, state = _strip_code_for_guard("prefix `_placeholder _placeholder\n", None)
        self.assertIsNotNone(state)
        self.assertNotIn("_placeholder", c1)
        c2, state = _strip_code_for_guard("_placeholder _placeholder` suffix\n", state)
        self.assertIsNone(state)
        self.assertNotIn("_placeholder", c2)
        self.assertIn("suffix", c2)

        # Multi-line and cross-chunk inline backticks in RepetitionGuard must not false-trigger
        guard = RepetitionGuard(max_repeats=5)
        _, detected = guard.feed("text before `_placeholder _placeholder _placeholder\n")
        self.assertFalse(detected)
        _, detected = guard.feed("_placeholder _placeholder _placeholder\n")
        self.assertFalse(detected)
        _, detected = guard.feed("_placeholder _placeholder` after\n")
        self.assertFalse(detected)

        # Real loop after closing inline backtick still triggers
        _, detected = guard.feed(" _placeholder" * 5)
        self.assertTrue(detected)


class TestPassthroughRepetitionGuard(unittest.TestCase):
    def test_relay_sse_repetition_loop_error_frame_no_done(self):
        events = (
            _content_chunk("start")
            + _content_chunk("\n\n_placeholder" * 10)
            + _content_chunk("\n\n_placeholder" * 15)
            + _content_chunk("never reached")
            + DONE
        )
        out: list = []
        outcome = relay_sse(
            io.BytesIO(events).readline,
            out.append,
            tool_schemas=None,
            limits=PassthroughLimits(repetition_guard_enabled=True),
        )
        body = b"".join(out)
        self.assertTrue(outcome.repetition_loop)
        self.assertFalse(outcome.done)
        self.assertIn(b"[DONE]", body)
        self.assertIn(b"upstream_repetition_loop", body)

    def test_relay_sse_normal_content_unchanged(self):
        events = (
            _content_chunk("hello ")
            + _content_chunk("world")
            + _frame(
                {
                    "id": "chatcmpl-1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "m",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            )
            + DONE
        )
        out: list = []
        outcome = relay_sse(
            io.BytesIO(events).readline,
            out.append,
            tool_schemas=None,
            limits=PassthroughLimits(),
        )
        self.assertTrue(outcome.done)
        self.assertEqual(b"".join(out), events)

    def test_passthrough_limits_from_env(self):
        limits = PassthroughLimits.from_env(
            {
                "BRIDGE_REPETITION_MAX_REPEATS": "7",
                "BRIDGE_REPETITION_MAX_TOKEN_LEN": "32",
                "BRIDGE_REPETITION_GUARD_ENABLED": "true",
                "BRIDGE_INVOKE_NORMALIZATION_ENABLED": "1",
            }
        )
        self.assertEqual(limits.repetition_max_repeats, 7)
        self.assertEqual(limits.repetition_max_token_len, 32)
        self.assertTrue(limits.repetition_guard_enabled)
        self.assertTrue(limits.invoke_normalization_enabled)

    def test_passthrough_limits_defaults(self):
        limits = PassthroughLimits.from_env({})
        self.assertEqual(limits.repetition_max_repeats, 20)
        self.assertEqual(limits.repetition_max_token_len, 64)
        self.assertFalse(limits.repetition_guard_enabled)
        self.assertFalse(limits.invoke_normalization_enabled)
        default_instance = PassthroughLimits()
        self.assertFalse(default_instance.repetition_guard_enabled)
        self.assertFalse(default_instance.invoke_normalization_enabled)

    def test_dynamic_env_flags_per_request_and_server_routes(self):
        invoke_xml = '<invoke name="bash"><parameter name="command">ls</parameter></invoke>'
        raw_turn = TurnResult(state="done", rc=0, text=invoke_xml)
        ctx = {
            "backend": "droid",
            "model": "m",
            "effort": "high",
            "prompt": "p",
            "rpc": {"system": "", "runnable": "", "items": []},
            "images": [],
            "emulate_tools": True,
            "tool_schemas": None,
            "stream": False,
            "managed_turn": None,
        }
        cli_adapter = SimpleNamespace(kind="droid", execute_turn=lambda turn, writer: raw_turn)

        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BRIDGE_REPETITION_GUARD_ENABLED", None)
            os.environ.pop("BRIDGE_INVOKE_NORMALIZATION_ENABLED", None)

            # 1. Default disabled in PassthroughAdapter and server._dispatch
            pt_adapter = PassthroughAdapter(
                "test",
                {"base_url": "http://127.0.0.1:9999/v1"},
                dict,
            )
            self.assertFalse(pt_adapter.limits.repetition_guard_enabled)
            self.assertFalse(pt_adapter.limits.invoke_normalization_enabled)

            with unittest.mock.patch.object(server.BACKENDS, "get", return_value=cli_adapter):
                out_disabled = server.Handler._dispatch(SimpleNamespace(connection=None), dict(ctx), None)
            self.assertEqual(out_disabled["tool_calls"], [])
            self.assertIn("<invoke", out_disabled["text"])

            # 2. Flip env flags to enabled within process (without restart)
            os.environ["BRIDGE_REPETITION_GUARD_ENABLED"] = "true"
            os.environ["BRIDGE_INVOKE_NORMALIZATION_ENABLED"] = "true"
            self.assertTrue(pt_adapter.limits.repetition_guard_enabled)
            self.assertTrue(pt_adapter.limits.invoke_normalization_enabled)

            with unittest.mock.patch.object(server.BACKENDS, "get", return_value=cli_adapter):
                out_enabled = server.Handler._dispatch(SimpleNamespace(connection=None), dict(ctx), None)
            self.assertEqual(len(out_enabled["tool_calls"]), 1)
            self.assertEqual(out_enabled["tool_calls"][0]["function"]["name"], "bash")
            self.assertEqual(out_enabled["text"], "")

            # 3. Flip env flags back to disabled (kill switch)
            os.environ["BRIDGE_REPETITION_GUARD_ENABLED"] = "0"
            os.environ["BRIDGE_INVOKE_NORMALIZATION_ENABLED"] = "false"
            self.assertFalse(pt_adapter.limits.repetition_guard_enabled)
            self.assertFalse(pt_adapter.limits.invoke_normalization_enabled)

            with unittest.mock.patch.object(server.BACKENDS, "get", return_value=cli_adapter):
                out_killed = server.Handler._dispatch(SimpleNamespace(connection=None), dict(ctx), None)
            self.assertEqual(out_killed["tool_calls"], [])
            self.assertIn("<invoke", out_killed["text"])


if __name__ == "__main__":
    unittest.main()
