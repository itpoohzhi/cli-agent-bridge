"""Утечка контента в холодном AGY-лейне (инцидент DSH: dsh-agy-content-leak).

DSH + Antigravity (Gemini AGY) через хаб: финальный ответ появлялся в
content-лейне четырежды — progressive-дельты, повторная выдача terminal
`result`-кадра целиком и повторная выдача накопленного `TurnResult.text`
на стадии доставки. Сервисные степы (todo/skill/…) с текстом уходили в
content вместо reasoning.

Регрессии (живой пайп, не записанный stdout):
1. Terminal-кадр CLI повторяет progressive-дельты: дубль снимается
   реконсиляцией (core/stdio_resident/terminal_reconcile.py), `TurnResult.text`
   остаётся единственным каноническим ответом.
2. Сервисные степы (не agent_response) с text_delta идут в reasoning-лейн;
   преамбулы tool-шагов — тоже (раунд Совета R1), текст незнакомого step_type
   журналируется предупреждением как возможный дрейф протокола.
"""

# Private seams `_consume`/`_lines` покрыты через публичный `execute_turn`
# с инъекцией spawn_fn (прецедент tests/unit/test_agy_cold_lossless_delivery.py).
# pyright: reportAny=false, reportPrivateUsage=false

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, cast

from adapters.agy_config import AgyConfigResolver
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.backend_adapter import StreamSink, TurnContext
from core.stdio_resident.terminal_reconcile import DEFAULT_MAX_ACCUM_BYTES, TerminalTextReconciler


class _RecordingStdin:
    """Одноразовый stdin-писец: кадры сохраняются без потерь."""

    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.closed: bool = False

    def write(self, data: bytes) -> int:
        self.frames.append(data)
        return len(data)

    def flush(self) -> None:
        """Ничего не делает: писец не буферизует (контракт BufferedWriter)."""

    def close(self) -> None:
        self.closed = True


class _StreamingPopen:
    """Живой CLI-двойник: NDJSON-кадры пишутся в реальный pipe постепенно."""

    def __init__(self, response_lines: Sequence[str], delay_s: float = 0.01) -> None:
        self.stdin: _RecordingStdin = _RecordingStdin()
        read_fd, write_fd = os.pipe()
        self.stdout: IO[bytes] | None = os.fdopen(read_fd, "rb", buffering=0)
        self.stderr: None = None
        # Несуществующая группа процессов: killpg даёт OSError и подавляется.
        self.pid: int = 2**31 - 1
        self._write_fd: int = write_fd
        self._emitter: threading.Thread = threading.Thread(
            target=self._emit, args=(list(response_lines), delay_s), daemon=True
        )
        self._emitter.start()

    def _emit(self, lines: list[str], delay_s: float) -> None:
        try:
            for line in lines:
                time.sleep(delay_s)
                _ = os.write(self._write_fd, (line + "\n").encode("utf-8"))
        except OSError:
            return
        finally:
            try:
                os.close(self._write_fd)
            except OSError:
                pass

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0


def _result_line(text: str) -> str:
    return json.dumps({"type": "result", "event": "result", "result": text})


def _agent_delta(text: str) -> str:
    return json.dumps(
        {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": text}}
    )


def _service_step(kind: str, text: str) -> str:
    return json.dumps(
        {"event": "step_update", "step_update": {"step_type": kind, "text_delta": text}}
    )


def _tool_step(tool: str, text: str = "") -> str:
    frame: dict[str, object] = {
        "step_type": "tool",
        "step_index": 2,
        "state": "ACTIVE",
        "tool_name": tool,
        "tool_info": {"name": tool, "parameters": {"Path": "/etc/hostname"}},
    }
    if text:
        frame["text_delta"] = text
    return json.dumps({"event": "step_update", "step_update": frame})


def _ctx(prompt: str) -> TurnContext:
    return TurnContext(model="gemini-x", effort="high", prompt=prompt)


def _sink(events: list[tuple[str, str]]) -> StreamSink:
    def write(kind: str, value: str) -> bool:
        events.append((kind, value))
        return True

    return write


def _make_runtime(
    tmp_path: Path, response_lines: Sequence[str], *, delay_s: float = 0.01
) -> tuple[AgyRuntime, _StreamingPopen]:
    state = AgyAdapterState("cold-content-leak-test", tmp_path / "ns")
    resolver = AgyConfigResolver(tmp_path, env={})
    proc = _StreamingPopen(response_lines, delay_s=delay_s)

    def spawn_fn(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        del args, kwargs
        return cast("subprocess.Popen[bytes]", cast("object", proc))

    runtime = AgyRuntime(state, resolver, spawn_fn=cast("Callable[..., subprocess.Popen[bytes]]", spawn_fn))
    return runtime, proc


ANSWER = "Привет, рад помочь — напиши, что нужно сделать."


def test_progressive_deltas_and_result_deliver_single_answer(tmp_path: Path) -> None:
    """Дельты ответа + terminal-кадр с тем же текстом: ответ ровно один раз."""
    lines = [_agent_delta(ANSWER[:11]), _agent_delta(ANSWER[11:]), _result_line(ANSWER)]
    runtime, _proc = _make_runtime(tmp_path, lines)
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx("привет"), _sink(events))
    content = "".join(v for k, v in events if k == "content")
    assert content == ANSWER, f"content={content!r}"
    assert result.text == ANSWER, f"result.text={result.text!r}"
    # Terminal-кадр не переизлучает накопленный ответ отдельной дельтой.
    assert [v for k, v in events if k == "content"] == [ANSWER[:11], ANSWER[11:]]


def test_result_tail_beyond_deltas_is_delivered_once(tmp_path: Path) -> None:
    """Terminal-кадр с продолжением накопленного: доставляется только хвост."""
    head, tail = "Ответ готов.", " Постскриптум."
    lines = [_agent_delta(head), _result_line(head + tail)]
    runtime, _proc = _make_runtime(tmp_path, lines)
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx("вопрос"), _sink(events))
    assert [v for k, v in events if k == "content"] == [head, tail]
    assert result.text == head + tail


def test_service_steps_isolated_to_reasoning_not_content(tmp_path: Path) -> None:
    """Сервисные степы (todo/skill) и tool-степы не попадают в content-лейн."""
    lines = [
        _service_step("todo", "Обновить список дел"),
        _service_step("skill", "Навык cel"),
        _tool_step("read_file"),
        _agent_delta(ANSWER[:11]),
        _agent_delta(ANSWER[11:]),
        _result_line(ANSWER),
    ]
    runtime, _proc = _make_runtime(tmp_path, lines)
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx("сделай дело"), _sink(events))
    content = "".join(v for k, v in events if k == "content")
    assert content == ANSWER, f"service leak into content: {content!r}"
    assert "Обновить список дел" not in content
    assert "Навык cel" not in content
    assert "read_file" not in content
    # Сервисные тексты доходят до клиента в reasoning-лейне (аккордеон мышления).
    reasoning = "".join(v for k, v in events if k == "reasoning_content")
    assert "Обновить список дел" in reasoning
    assert "Навык cel" in reasoning
    assert result.text == ANSWER


def test_reconciler_budget_is_configurable_at_boundary() -> None:
    """Конфигурируемость бюджета реконсилятора проверена на границе (Совет R2).

    Малый бюджет: progressive-текст превышает лимит — реконсилятор уходит в
    fail-open passthrough (terminal не съедается молча). Достаточный бюджет:
    terminal, повторяющий накопленное, теряет text (дубль снят). Дефолт
    остаётся значением core-модуля, лейн его не зашивает.
    """
    driver = AgyStreamJsonDriver()
    delta = driver.decode_line(_agent_delta("0123456789"))
    terminal = driver.decode_line(_result_line("0123456789"))
    assert delta is not None and terminal is not None
    small = TerminalTextReconciler(enabled=True, max_accum_bytes=8)
    assert small.apply(delta).text == "0123456789"
    assert small.apply(terminal).text == "0123456789", "fail-open: budget exceeded, terminal passes as is"
    large = TerminalTextReconciler(enabled=True, max_accum_bytes=1024)
    assert large.apply(delta).text == "0123456789"
    assert large.apply(terminal).text == "", "dedup: повторяющий terminal теряет text"
    assert DEFAULT_MAX_ACCUM_BYTES >= 1024


def test_tool_step_preamble_goes_to_reasoning_not_content(tmp_path: Path) -> None:
    """Совет R1: преамбула tool-шага (text_delta при tool-степе) — сервисный текст.

    Уходит в reasoning-лейн, а не пропадает и не попадает в content
    (инвариант L2: при tool_calls преамбулы шагов — только мышление).
    """
    preamble = "Читаю /etc/hostname перед ответом."
    lines = [
        _tool_step("read_file", text=preamble),
        _agent_delta(ANSWER[:11]),
        _agent_delta(ANSWER[11:]),
        _result_line(ANSWER),
    ]
    runtime, _proc = _make_runtime(tmp_path, lines)
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx("прочитай файл"), _sink(events))
    content = "".join(v for k, v in events if k == "content")
    assert content == ANSWER, f"tool preamble leaked into content: {content!r}"
    reasoning = "".join(v for k, v in events if k == "reasoning_content")
    assert preamble in reasoning, f"tool preamble lost, reasoning={reasoning!r}"
    assert result.text == ANSWER


def test_tool_step_result_like_fields_stay_out_of_both_lanes() -> None:
    """Совет R2: у tool-шагов извлекается только text_delta (преамбула).

    Ключи text/content у tool-шага несут сырые payload результатов инструмента:
    они не попадают ни в content, ни в reasoning (иначе аккордеон мышления
    забивается содержимым файлов/выводом команд). Проверяются оба кадра:
    с преамбулой (text_delta) и чистый result-payload без text_delta.
    """
    driver = AgyStreamJsonDriver()
    preamble = json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "text_delta": "Читаю файл.",
                "tool_name": "read_file",
            },
        }
    )
    chunk = driver.decode_line(preamble)
    assert chunk is not None
    assert chunk.text == "", "tool payload leaked into content"
    assert chunk.reasoning == "Читаю файл.", "tool preamble lost"
    payload = json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "text": "raw file contents\nsecond line",
                "content": '{"stdout": "..."}',
                "tool_name": "read_file",
            },
        }
    )
    chunk = driver.decode_line(payload)
    assert chunk is not None
    assert chunk.text == "", "tool result payload leaked into content"
    assert chunk.reasoning == "", "tool result payload leaked into reasoning"


def test_step_fields_matrix_routes_service_text_to_reasoning() -> None:
    """Матрица dispatch (Совет R1): каждый step_update идёт через _step_fields.

    Все не-agent_response kind — сервисные: текст в reasoning, content пуст.
    Кадр вне step_update (message-подобный) разбирается _generic_parts — его
    content остаётся user-facing. Доказывает, что сервисные степы не обходят
    _step_fields через generic-путь.
    """
    driver = AgyStreamJsonDriver()
    for kind in ("todo", "skill", "plan", "progress", "final_response", "anything_else"):
        chunk = driver.decode_line(_service_step(kind, "текст шага"))
        assert chunk is not None, kind
        assert chunk.text == "", f"{kind}: service text leaked into content"
        assert chunk.reasoning == "текст шага", f"{kind}: service text lost"
    generic = driver.decode_line(json.dumps({"type": "message", "content": "видимый ответ"}))
    assert generic is not None
    assert generic.text == "видимый ответ"


def test_unfamiliar_step_text_is_logged_as_protocol_drift(caplog) -> None:  # noqa: ANN001
    """Текст незнакомого step_type — fail-closed в reasoning + предупреждение в журнале.

    Советы R1/R2: предупреждение обязано срабатывать ПОСЛЕ окончательного
    извлечения reasoning (включая fallback-поля reasoning/thinking/reasoning_content)
    и не спамить на progressive-дельтах — один WARNING на уникальный kind,
    повторы считаются в реестре дрейфа.
    """
    driver = AgyStreamJsonDriver()
    known_log = "adapters.stdio_drivers.agy_driver"
    with caplog.at_level(logging.WARNING, logger=known_log):
        for kind in ("todo", "skill", "plan", "tool", "reasoning"):
            chunk = driver.decode_line(_service_step(kind, "штатный сервисный текст"))
            assert chunk is not None and chunk.text == ""
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=known_log):
        for _ in range(3):
            chunk = driver.decode_line(_service_step("brand_new_kind", "возможно, ответ"))
            assert chunk is not None
            assert chunk.text == ""
            assert chunk.reasoning == "возможно, ответ"
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1, f"dedup violated: {len(warnings)} warnings"
        assert "brand_new_kind" in warnings[0].getMessage()
        assert driver._step_text_drift["brand_new_kind"] == 3  # noqa: SLF001 - реестр дрейфа
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=known_log):
        # Текст только в fallback-поле reasoning у незнакомого kind: предупреждение
        # обязано сработать и здесь (дефект раунда R2 — проверка до fallback).
        line = json.dumps(
            {"event": "step_update", "step_update": {"step_type": "another_new_kind", "reasoning": "скрытый текст"}}
        )
        chunk = driver.decode_line(line)
        assert chunk is not None
        assert chunk.text == ""
        assert chunk.reasoning == "скрытый текст"
        assert [r for r in caplog.records if r.levelno >= logging.WARNING], "fallback-only drift must be logged"


def test_divergent_terminal_is_fail_open_delivered_as_is(tmp_path: Path) -> None:
    """Контракт реконсилятора: расходящийся terminal-кадр проходит целиком (fail-open).

    Явное ожидание (Совет R1): progressive-дельта и расходящийся terminal оба
    уходят клиенту — 2x, дубль не «молча» съедается при несовпадении текста.
    """
    head = "Накопленный ответ."
    divergent = "Совершенно другой финальный текст."
    lines = [_agent_delta(head), _result_line(divergent)]
    runtime, _proc = _make_runtime(tmp_path, lines)
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx("вопрос"), _sink(events))
    assert [v for k, v in events if k == "content"] == [head, divergent]
    assert result.text == head + divergent


def test_multi_step_response_around_tool_calls_is_reconciled(tmp_path: Path) -> None:
    """Советы R2/R3: многошаговый ответ вокруг tool-вызовов, преамбула — сервисный степ.

    Сервисная преамбула приходит не-agent_response step_type и маршрутизируется
    в reasoning ДО живой отправки (инвариант L2): в content её нет. Terminal,
    повторяющий конкатенацию всех content-дельт, снимается реконсилятором:
    content — ровно дельты, TurnResult.text — канонический ответ 1x.
    """
    preamble = "Сначала прочитаю файл."
    head, tail = "Файл прочитан.", " Итог: готово."
    lines = [
        _service_step("todo", preamble),
        _tool_step("read_file"),
        _agent_delta(head),
        _agent_delta(tail),
        _result_line(head + tail),
    ]
    runtime, _proc = _make_runtime(tmp_path, lines)
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx("прочитай и ответь"), _sink(events))
    assert [v for k, v in events if k == "content"] == [head, tail]
    reasoning = "".join(v for k, v in events if k == "reasoning_content")
    assert preamble in reasoning, "service preamble lost from reasoning lane"
    assert preamble not in (head + tail), "test data overlap"
    assert result.text == head + tail
    assert preamble not in result.text


def test_multi_step_divergent_terminal_around_tool_calls_is_fail_open(tmp_path: Path) -> None:
    """Многошаговый ход с terminal-склейкой, отличной от дельт: fail-open 2x.

    Terminal, содержащий только финальный шаг (расхождение с накопленным),
    проходит целиком — дубли не съедаются молча (Совет R2).
    """
    head, tail = "Файл прочитан.", " Готово."
    lines = [
        _tool_step("read_file"),
        _agent_delta(head),
        _agent_delta(tail),
        _result_line(tail),
    ]
    runtime, _proc = _make_runtime(tmp_path, lines)
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx("прочитай и ответь"), _sink(events))
    assert [v for k, v in events if k == "content"] == [head, tail, tail]
    assert result.text == head + tail + tail


def test_agent_response_keeps_reasoning_field_extraction() -> None:
    """Совет R3 (ДЕФЕКТ): agent_response с полем reasoning не теряет мышление.

    Перенос fallback _REASONING_KEYS внутрь не-agent_response ветки терял
    think у agent_response-шага с полем reasoning/thinking/thought/
    reasoning_content. Fallback восстановлен на общем уровне.
    """
    driver = AgyStreamJsonDriver()
    for field in ("reasoning", "thinking", "thought", "reasoning_content"):
        line = json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "text_delta": "Видимый ответ.",
                    field: f"мышление в поле {field}",
                },
            }
        )
        chunk = driver.decode_line(line)
        assert chunk is not None, field
        assert chunk.text == "Видимый ответ.", field
        assert chunk.reasoning == f"мышление в поле {field}", f"reasoning lost via {field}"


def test_tool_step_fallback_reasoning_keys_are_disabled() -> None:
    """Совет R3 (ДЕФЕКТ): fallback _REASONING_KEYS для tool-шагов отключён.

    Поля reasoning/thinking/thought/reasoning_content tool-шага несут сырые
    данные результата, а не сервисную преамбулу: они не попадают в reasoning-лейн.
    """
    driver = AgyStreamJsonDriver()
    for field in ("reasoning", "thinking", "thought", "reasoning_content"):
        # Кадр с преамбулой: fallback-поле не затеняет text_delta.
        line = json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "text_delta": "Читаю файл.",
                    field: f"сырые данные {field}",
                },
            }
        )
        chunk = driver.decode_line(line)
        assert chunk is not None, field
        assert chunk.text == "", field
        assert chunk.reasoning == "Читаю файл.", f"fallback leaked via {field}"
        # Кадр без text_delta: fallback-поле вообще не извлекается.
        bare = json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    field: f"сырые данные {field}",
                },
            }
        )
        chunk = driver.decode_line(bare)
        assert chunk is not None, field
        assert chunk.text == "", field
        assert chunk.reasoning == "", f"fallback leaked via {field} without text_delta"


def test_interleaved_content_reasoning_content_deltas(tmp_path: Path) -> None:
    """Совет R2: interleaved-поток content/reasoning/content + terminal.

    Живые дельты content чередуются с сервисным reasoning; terminal повторяет
    конкатенацию content-дельт — дубль снят, reasoning не дублируется.
    """
    head, tail, thought = "Шаг первый.", " Шаг второй.", "Размышляю над планом."
    lines = [
        _agent_delta(head),
        _service_step("reasoning", thought),
        _agent_delta(tail),
        _result_line(head + tail),
    ]
    runtime, _proc = _make_runtime(tmp_path, lines)
    events: list[tuple[str, str]] = []
    result = runtime.execute_turn(_ctx("сделай"), _sink(events))
    assert [v for k, v in events if k == "content"] == [head, tail]
    assert [v for k, v in events if k == "reasoning_content"] == [thought]
    assert result.text == head + tail
    assert result.reasoning == thought
