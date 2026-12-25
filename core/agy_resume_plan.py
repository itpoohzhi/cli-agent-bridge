"""План возобновления agy и проверка эха: ходы 1..N-1 защищены SHA-256 _prefix_digest (prompt_rewritten), ход N входит на N+1."""
from __future__ import annotations
from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import cast
from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS
from core.agy_conversation_store import PromptCheckpoint
from core.agy_resume_json import safe_canonical_digest, safe_dumps_json, safe_loads_dict
from core.prompt_rendering import escape_role_delimiters

MAX_ECHO_CHARS = DEFAULT_RAW_MAX_CHARS
_SECTION_END_RE = re.compile(r"\n\n\[(?:user|assistant|system|developer|tool result[^\n\]]*)\](?:\n| |$)")
_OPEN_TC_RE = re.compile(r"(?<!\\)<tool_call>")
_CLOSE_TC_RE = re.compile(r"(?<!\\)</tool_call>")
_TC_BLOCK_RE = re.compile(r"(?<!\\)<tool_call>(.*?)(?<!\\)</tool_call>\s*", re.DOTALL)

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

def shape_fingerprint(shape: TurnShape) -> str:
    """Вычисляет детерминированный отпечаток конфигурации хода."""
    payload: dict[str, object] = {"model": shape.model, "effort": shape.effort, "cwd": shape.cwd, "emulate_tools": shape.emulate_tools, "tools": shape.tools}
    serialized = safe_dumps_json(payload, default_str=True)
    return "" if serialized is None else (safe_canonical_digest([], scope=serialized) or "")

def _prefix_digest(prefix: str, fingerprint: str) -> str | None:
    return safe_canonical_digest([{"role": "prompt", "content": prefix}], scope=fingerprint)

def _dump_call(tc_id: str, name: str, args: dict[str, object]) -> str | None:
    return safe_dumps_json({"id": tc_id, "name": name, "arguments": args})

def _parse_args(raw: object) -> dict[str, object] | None:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return cast("dict[str, object]", raw)
    return safe_loads_dict(raw) if isinstance(raw, str) else None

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
    dumped = _dump_call(str(raw_id or ""), name, args)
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
    return () if sum(len(i.split(":", 1)[1]) for i in items) > MAX_ECHO_CHARS else tuple(items)

def make_checkpoint(prompt: str, fingerprint: str, echo: tuple[str, ...]) -> PromptCheckpoint:
    """Создаёт контрольную точку префикса промпта для последующего сравнения."""
    digest = _prefix_digest(prompt, fingerprint) or ""
    if not digest or not fingerprint:
        return PromptCheckpoint(length=len(prompt), digest="", echo=())
    return PromptCheckpoint(length=len(prompt), digest=digest, echo=tuple(echo))

def _parse_tc_block(raw_json: str) -> tuple[str, str] | None:
    obj = safe_loads_dict(raw_json)
    if obj is None:
        return None
    name, args, raw_id = obj.get("name"), obj.get("arguments"), obj.get("id")
    if not isinstance(name, str) or not name.strip() or not isinstance(args, dict) or not isinstance(raw_id, (str, type(None))):
        return None
    dumped = _dump_call(raw_id or "", name, cast("dict[str, object]", args))
    return None if dumped is None else (name, dumped)

def _parse_tool_calls(calls_part: str) -> list[tuple[str, str]] | None:
    calls: list[tuple[str, str]] = []
    pos = 0
    while pos < len(calls_part):
        block = _TC_BLOCK_RE.match(calls_part, pos)
        if block is None or (parsed := _parse_tc_block(block.group(1))) is None:
            return None
        calls.append(parsed)
        pos = block.end()
    return calls

def _parse_assistant_segment(tail: str) -> tuple[str, list[tuple[str, str]]] | None:
    stripped = tail.lstrip("\r\n")
    if not stripped.startswith("[assistant]\n"):
        return None
    end_m = _SECTION_END_RE.search(rest := stripped[12:])
    body = rest[:end_m.start()] if end_m else rest
    open_m = _OPEN_TC_RE.search(body)
    text = (body[:open_m.start()] if open_m else body).strip()
    if _CLOSE_TC_RE.search(text):
        return None
    calls = _parse_tool_calls(body[open_m.start():]) if open_m else []
    return None if calls is None else (text, calls)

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
    return (text, calls)
def _calls_match(actual: list[tuple[str, str]], expected: list[str]) -> bool:
    return len(actual) == len(expected) and all((d if m.startswith("tc:") else n) == m[3 if m.startswith("tc:") else 5:] for (n, d), m in zip(actual, expected, strict=True))

def _echo_matches(echo: tuple[str, ...], tail: str) -> bool:
    expected, segment = _parse_echo(echo), _parse_assistant_segment(tail)
    return expected is not None and segment is not None and segment[0] == expected[0] and _calls_match(segment[1], expected[1])

def select_delta(prompt: str, fingerprint: str, checkpoint: PromptCheckpoint) -> DeltaDecision:
    """Проверяет неизменность префикса и возвращает дельту промпта."""
    if not fingerprint or not checkpoint.digest or len(prompt) < checkpoint.length:
        return DeltaDecision("", "prompt_rewritten")
    if _prefix_digest(prompt[:checkpoint.length], fingerprint) != checkpoint.digest:
        return DeltaDecision("", "prompt_rewritten")
    tail = prompt[checkpoint.length:]
    if not tail.strip():
        return DeltaDecision("", "empty_delta")
    return DeltaDecision(tail, "resumed") if _echo_matches(checkpoint.echo, tail) else DeltaDecision("", "echo_mismatch")
