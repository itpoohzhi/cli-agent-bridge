"""Классификация терминального исхода хода и liveness SSE-потока (W1, без тела reasoning)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, TypeAlias, cast

JsonObj: TypeAlias = Mapping[str, object]
JsonObjs: TypeAlias = Sequence[JsonObj]

_CONTENT_FILTER = "content_filter"
_RESPONSE_FILTER = "response_filter"
_TOOL_CALLS = "tool_calls"
_LENGTH = "length"

_OUTCOME_SUCCESS = "success"
_OUTCOME_SUCCESS_TOOL_ONLY = "success_tool_only"
_OUTCOME_PARTIAL_TOOL_ABORT = "partial_tool_abort"
_OUTCOME_PARTIAL_CONTENT_ABORT = "partial_content_abort"
_OUTCOME_REASONING_BUDGET_EXHAUSTED = "reasoning_budget_exhausted"
_OUTCOME_REASONING_ONLY_NO_ANSWER = "reasoning_only_no_answer"
_OUTCOME_NO_OUTPUT_NO_ANSWER = "no_output_no_answer"
_OUTCOME_UNKNOWN_ABORT = "unknown_abort"
_FINISH_REASON_RE = re.compile(
    rb'(?<!\\)"finish_reason"\s*:\s*"([A-Za-z0-9_.:-]{1,64})"'
)


@dataclass(frozen=True, slots=True)
class TurnTerminalFacts:
    """Факты терминального исхода одного хода SSE-потока (без тела reasoning)."""

    outcome: str
    useful_output_seen: bool
    replay_safe: bool
    slot_penalty: bool
    finish_reason: str | None
    reasoning_tokens: int | None
    completion_tokens: int | None
    tool_call_count: int


class LivenessEvent(Protocol):
    """Структурный контракт одного события шкалы liveness (без импорта тестов)."""

    at_s: float
    kind: str
    payload_bytes: int
    is_upstream_progress: bool


@dataclass(frozen=True, slots=True)
class StreamLivenessFacts:
    """Факты выживания стрима относительно скользящего окна активности."""

    survived: bool
    last_upstream_progress_s: float | None


@dataclass(frozen=True, slots=True)
class _ToolCall:
    """Накопитель частей одного tool_call по стабильному индексу дельты."""

    call_id: str | None = None
    name: str | None = None
    arguments: str = ""


@dataclass(slots=True)
class _Scan:
    """Мутируемый накопитель фактов одного линейного прохода по чанкам хода."""

    useful_content: bool = False
    reasoning_seen: bool = False
    tool_calls: dict[int, _ToolCall] = field(default_factory=dict)
    finish_reason: str | None = None
    usage: JsonObj | None = None
    tool_call_count: int = 0
    tool_calls_valid: bool = False
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None


def _as_mapping(value: object) -> JsonObj | None:
    """Безопасно сужает object к JsonObj без Any."""
    if isinstance(value, Mapping):
        return cast(JsonObj, value)
    return None


def _as_sequence(value: object) -> Sequence[object] | None:
    """Безопасно сужает object к Sequence[object], исключая str/bytes."""
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return value
    return None


def _first_choice(chunk: JsonObj) -> JsonObj | None:
    """Достаёт choices[0] одного SSE-чанка без падения на неполной форме."""
    choices = _as_sequence(chunk.get("choices"))
    if not choices:
        return None
    return _as_mapping(choices[0])


def _merge_tool_call_delta(acc: dict[int, _ToolCall], entry: JsonObj) -> None:
    """Сливает один фрагмент tool_calls-дельты в накопитель по индексу."""
    raw_idx = entry.get("index", 0)
    idx = raw_idx if isinstance(raw_idx, int) else 0
    prev = acc.get(idx, _ToolCall())
    call_id = entry.get("id")
    call_id = call_id if isinstance(call_id, str) and call_id else prev.call_id
    fn = _as_mapping(entry.get("function")) or {}
    name = fn.get("name")
    name = name if isinstance(name, str) and name else prev.name
    args = fn.get("arguments")
    arguments = prev.arguments + args if isinstance(args, str) else prev.arguments
    acc[idx] = _ToolCall(call_id=call_id, name=name, arguments=arguments)


def _is_valid_tool_call(call: _ToolCall) -> bool:
    """Валиден, если есть имя функции и аргументы — целостный JSON-объект."""
    if not call.name or not call.arguments:
        return False
    try:
        parsed = json.loads(call.arguments)
    except (json.JSONDecodeError, ValueError):
        return False
    return isinstance(parsed, dict)


def _apply_choice(state: _Scan, choice: JsonObj) -> None:
    """Применяет один choice к состоянию скана (без хранения reasoning-тела)."""
    fr = choice.get("finish_reason")
    if isinstance(fr, str):
        state.finish_reason = fr
    delta = _as_mapping(choice.get("delta", choice.get("message"))) or {}
    content = delta.get("content")
    if isinstance(content, str) and content:
        state.useful_content = True
    reasoning = delta.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        state.reasoning_seen = True
    legacy = _as_mapping(delta.get("function_call"))
    if legacy is not None:
        _merge_tool_call_delta(state.tool_calls, {"function": legacy})
    for entry in _as_sequence(delta.get("tool_calls")) or ():
        entry_map = _as_mapping(entry)
        if entry_map is not None:
            _merge_tool_call_delta(state.tool_calls, entry_map)


def _scan_chunks(chunks: JsonObjs) -> _Scan:
    """Один линейный проход по чанкам хода без хранения тела reasoning_content."""
    state = _Scan()
    for chunk in chunks:
        choice = _first_choice(chunk)
        if choice is not None:
            _apply_choice(state, choice)
        usage = _as_mapping(chunk.get("usage"))
        if usage is not None:
            state.usage = usage
    return state


def _extract_usage_tokens(usage: JsonObj | None) -> tuple[int | None, int | None]:
    """completion_tokens/reasoning_tokens без подстановки 0 при отсутствии usage."""
    if usage is None:
        return None, None
    completion = usage.get("completion_tokens")
    completion_tokens = completion if isinstance(completion, int) else None
    details = _as_mapping(usage.get("completion_tokens_details"))
    reasoning_tokens: int | None = None
    if details is not None:
        raw = details.get("reasoning_tokens")
        reasoning_tokens = raw if isinstance(raw, int) else None
    return completion_tokens, reasoning_tokens


def _reasoning_budget_exhausted(scan: _Scan) -> bool:
    """Весь выделенный output-бюджет поглощён reasoning без полезного ответа."""
    ct, rt = scan.completion_tokens, scan.reasoning_tokens
    if ct is None or rt is None:
        return False
    return ct > 0 and ct == rt


def _resolve_abrupt_end(scan: _Scan) -> tuple[str, bool, bool, bool]:
    """Классифицирует поток, оборвавшийся без терминального finish_reason."""
    if scan.tool_call_count > 0:
        return _OUTCOME_PARTIAL_TOOL_ABORT, False, False, False
    if scan.useful_content:
        return _OUTCOME_PARTIAL_CONTENT_ABORT, False, False, False
    if scan.reasoning_seen:
        return _OUTCOME_REASONING_ONLY_NO_ANSWER, False, True, False
    return _OUTCOME_UNKNOWN_ABORT, False, True, False


def _resolve_tool_calls_terminal(scan: _Scan) -> tuple[str, bool, bool, bool]:
    """Классифицирует терминальный finish_reason == "tool_calls"."""
    if scan.tool_call_count > 0 and scan.tool_calls_valid:
        return _OUTCOME_SUCCESS_TOOL_ONLY, True, False, False
    return _OUTCOME_PARTIAL_TOOL_ABORT, False, False, False


def _resolve_terminal_outcome(scan: _Scan) -> tuple[str, bool, bool, bool]:
    """Классифицирует исход хода по накопленному скану и токенам usage."""
    fr = scan.finish_reason
    if fr in (None, "stop", "function_call") and scan.tool_call_count:
        return _resolve_tool_calls_terminal(scan)
    if fr is None:
        return _resolve_abrupt_end(scan)
    if fr in (_CONTENT_FILTER, _RESPONSE_FILTER):
        return fr, False, False, False
    if fr == _TOOL_CALLS:
        return _resolve_tool_calls_terminal(scan)
    if scan.useful_content:
        return _OUTCOME_SUCCESS, True, False, False
    exhausted = _reasoning_budget_exhausted(scan)
    if fr == _LENGTH and scan.reasoning_seen and exhausted:
        return _OUTCOME_REASONING_BUDGET_EXHAUSTED, False, True, False
    if scan.reasoning_seen:
        return _OUTCOME_REASONING_ONLY_NO_ANSWER, False, True, False
    return _OUTCOME_NO_OUTPUT_NO_ANSWER, False, True, False


def classify_turn_terminal_outcome(chunks: JsonObjs) -> TurnTerminalFacts:
    """Классифицирует терминальный исход хода по накопленным SSE-чанкам."""
    scan = _scan_chunks(chunks)
    scan.tool_call_count = len(scan.tool_calls)
    scan.tool_calls_valid = scan.tool_call_count > 0 and all(
        _is_valid_tool_call(call) for call in scan.tool_calls.values()
    )
    scan.completion_tokens, scan.reasoning_tokens = _extract_usage_tokens(scan.usage)
    outcome, useful, replay, penalty = _resolve_terminal_outcome(scan)
    return TurnTerminalFacts(
        outcome=outcome,
        useful_output_seen=useful,
        replay_safe=replay,
        slot_penalty=penalty,
        finish_reason=scan.finish_reason,
        reasoning_tokens=scan.reasoning_tokens,
        completion_tokens=scan.completion_tokens,
        tool_call_count=scan.tool_call_count,
    )


def evaluate_stream_liveness(
    timeline: Sequence[LivenessEvent], *, idle_timeout_s: float
) -> StreamLivenessFacts:
    """Keepalive сдвигает дедлайн простоя, но не считается прогрессом (L-LIVE/v1)."""
    has_progress = any(ev.is_upstream_progress for ev in timeline)
    if not has_progress:
        return StreamLivenessFacts(survived=False, last_upstream_progress_s=None)
    prev_s = 0.0
    max_gap = 0.0
    last_progress_s: float | None = None
    for ev in timeline:
        max_gap = max(max_gap, ev.at_s - prev_s)
        prev_s = ev.at_s
        if ev.is_upstream_progress:
            last_progress_s = ev.at_s
    return StreamLivenessFacts(
        survived=max_gap <= idle_timeout_s, last_upstream_progress_s=last_progress_s
    )


def extract_finish_reason_tail(tail: bytes) -> str | None:
    """Извлекает последний валидный finish_reason из хвоста ответа."""
    if not tail or b'"finish_reason"' not in tail:
        return None
    last: re.Match[bytes] | None = None
    for last in _FINISH_REASON_RE.finditer(tail):
        pass
    return last.group(1).decode("ascii") if last is not None else None
