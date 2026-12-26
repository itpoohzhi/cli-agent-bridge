"""План возобновления agy и проверка эха: ходы 1..N-1 защищены SHA-256 _prefix_digest (prompt_rewritten), ход N входит на N+1."""
from __future__ import annotations
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast
from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS
from core.agy_conversation_store import PromptCheckpoint
from core.agy_echo_projection import (
    AssistantSegment, EchoCall, EchoPolicy, ProjectionResult, dump_canonical_dict, dump_tool_call,
    loads_strict_dict, parse_assistant_segment, project_late_duplicates,
)
from core.agy_resume_json import safe_canonical_digest, safe_dumps_json
from core.prompt_rendering import escape_role_delimiters

MAX_ECHO_CHARS = DEFAULT_RAW_MAX_CHARS

@dataclass(frozen=True, slots=True)
class TurnShape:
    """Параметры хода, влияющие на совместимость сессии при возобновлении."""
    model: str
    effort: str
    cwd: str
    emulate_tools: bool
    tools: object
@dataclass(frozen=True, slots=True)
class DeltaDecision:
    """Результат проверки префикса и извлечения дельты промпта."""
    delta: str
    reason: str
    dropped: int = 0
    dedup_candidate: bool = False
    exact_result_mismatch: bool = False

def shape_fingerprint(shape: TurnShape) -> str:
    """Вычисляет детерминированный отпечаток конфигурации хода."""
    payload: dict[str, object] = {"model": shape.model, "effort": shape.effort, "cwd": shape.cwd, "emulate_tools": shape.emulate_tools, "tools": shape.tools}
    serialized = safe_dumps_json(payload, default_str=True)
    return "" if serialized is None else (safe_canonical_digest([], scope=serialized) or "")

def _prefix_digest(prefix: str, fingerprint: str) -> str | None:
    return safe_canonical_digest([{"role": "prompt", "content": prefix}], scope=fingerprint)

def _parse_args(raw: object) -> dict[str, object] | None:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return cast("dict[str, object]", raw)
    return loads_strict_dict(raw) if isinstance(raw, str) else None

def _encode_tool_call(tc: object) -> str | None:
    if isinstance(tc, dict):
        d = cast("dict[str, object]", tc)
        fn = cast("dict[str, object]", d["function"]) if isinstance(d.get("function"), dict) else d
        raw_id, raw_name, raw_args = d.get("id"), fn.get("name"), fn.get("arguments")
    else:
        fn_obj: object = getattr(tc, "function", None)
        if fn_obj is None:
            return None
        raw_id, raw_name, raw_args = cast("object", getattr(tc, "id", "")), cast("object", getattr(fn_obj, "name", "")), cast("object", getattr(fn_obj, "arguments", None))
    name, args = str(raw_name or "").strip(), _parse_args(raw_args)
    if not name or args is None:
        return None
    dumped = dump_tool_call(str(raw_id or ""), name, args)
    return None if dumped is None else "tc:" + dumped

def _encode_calls(tool_calls: Sequence[object], tool_names: Sequence[str]) -> list[str] | None:
    if not tool_calls:
        return ["name:" + n.strip() for n in tool_names if n.strip()]
    raw = [item for tc in tool_calls if (item := _encode_tool_call(tc)) is not None]
    return raw if len(raw) == len(tool_calls) else None

def build_echo(text: str, tool_names: Sequence[str] = (), *, tool_calls: Sequence[object] = ()) -> tuple[str, ...]:
    """Формирует упорядоченные маркеры эха ответа и вызовов инструментов."""
    cleaned = text.strip()
    if len(cleaned) > MAX_ECHO_CHARS:
        return ()
    items = ["text:" + escape_role_delimiters(cleaned)] if cleaned else []
    call_items = _encode_calls(tool_calls, tool_names)
    if call_items is None:
        return ()
    items.extend(call_items)
    return () if sum(len(i) - i.index(":") - 1 for i in items) > MAX_ECHO_CHARS else tuple(items)

def make_checkpoint(prompt: str, fingerprint: str, echo: tuple[str, ...]) -> PromptCheckpoint:
    """Создаёт контрольную точку префикса промпта для последующего сравнения."""
    digest = _prefix_digest(prompt, fingerprint) or ""
    if not digest or not fingerprint:
        return PromptCheckpoint(length=len(prompt), digest="", echo=())
    return PromptCheckpoint(length=len(prompt), digest=digest, echo=tuple(echo))

def _parse_echo(echo: tuple[str, ...]) -> tuple[str, list[str]] | None:
    if not echo:
        return None
    text, calls = "", list[str]()
    for idx, item in enumerate(echo):
        if idx == 0 and item.startswith("text:") and item[5:]:
            text = item[5:]
        elif item.startswith(("tc:", "name:")):
            calls.append(item)
        else:
            return None
    return text, calls

def _project_calls(markers: list[str], repeatable_names: frozenset[str]) -> ProjectionResult | None:
    calls: list[EchoCall] = []
    for marker in markers:
        obj = loads_strict_dict(marker[3:]) if marker.startswith("tc:") else None
        if obj is None:
            return None
        call_id, name, args = obj.get("id"), obj.get("name"), obj.get("arguments")
        if not isinstance(call_id, str) or not isinstance(name, str) or not isinstance(args, dict):
            return None
        canonical_args = dump_canonical_dict(args)
        if canonical_args is None:
            return None
        calls.append(EchoCall(call_id, name, canonical_args))
    return project_late_duplicates(calls, repeatable_names)

def _echo_decision(echo: tuple[str, ...], tail: str, policy: EchoPolicy | None) -> DeltaDecision:
    expected, segment = _parse_echo(echo), parse_assistant_segment(tail)
    if expected is None or segment is None or segment.text != expected[0]:
        return DeltaDecision("", "echo_mismatch")
    markers = expected[1]
    if segment.matches(markers):
        if policy is None or policy.exact_tool_result_mode == "off" or segment.has_tool_results(tail):
            return DeltaDecision(tail, "resumed")
        if policy.exact_tool_result_mode == "active":
            return DeltaDecision("", "echo_mismatch", exact_result_mismatch=True)
        return DeltaDecision(tail, "resumed", exact_result_mismatch=True)
    return _dedup_decision(segment, markers, tail, policy)

def _dedup_decision(segment: AssistantSegment, markers: list[str], tail: str, policy: EchoPolicy | None) -> DeltaDecision:
    if policy is None or policy.echo_dedup_mode == "off" or not policy.repeatable_tool_names or len(segment.calls) >= len(markers):
        return DeltaDecision("", "echo_mismatch")
    projection = _project_calls(markers, policy.repeatable_tool_names)
    if projection is None or not segment.matches([markers[i] for i in projection.retained_indices]):
        return DeltaDecision("", "echo_mismatch")
    if not segment.has_tool_results(tail):
        return DeltaDecision("", "echo_mismatch")
    if policy.echo_dedup_mode == "active":
        return DeltaDecision(tail, "resumed", dropped=projection.dropped, dedup_candidate=True)
    return DeltaDecision("", "echo_mismatch", dropped=projection.dropped, dedup_candidate=True)

def select_delta(prompt: str, fingerprint: str, checkpoint: PromptCheckpoint, *, policy: EchoPolicy | None = None) -> DeltaDecision:
    """Проверяет неизменность префикса и возвращает дельту промпта."""
    if not fingerprint or not checkpoint.digest or len(prompt) < checkpoint.length:
        return DeltaDecision("", "prompt_rewritten")
    if _prefix_digest(prompt[:checkpoint.length], fingerprint) != checkpoint.digest:
        return DeltaDecision("", "prompt_rewritten")
    tail = prompt[checkpoint.length:]
    if not tail.strip():
        return DeltaDecision("", "empty_delta")
    return _echo_decision(checkpoint.echo, tail, policy)
