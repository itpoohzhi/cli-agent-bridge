"""План возобновления диалога agy и строгая проверка эха ведущего сегмента.
Результаты инструментов ходов 1..N-1 защищены SHA-256 `_prefix_digest(prompt[:length], fingerprint)` (`prompt_rewritten`);
новые результаты хода N отсутствуют при commit и входят в `_prefix_digest` на ходе N+1."""
from __future__ import annotations
from collections.abc import Sequence
from dataclasses import dataclass
import json
import re
from typing import cast
from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS
from core.agy_conversation_store import PromptCheckpoint
from core.prompt_rendering import escape_role_delimiters
from core.session_continuity import canonical_digest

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
    raw = json.dumps({"model": shape.model, "effort": shape.effort, "cwd": shape.cwd, "emulate_tools": shape.emulate_tools, "tools": shape.tools}, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return canonical_digest([], scope=raw)

def _prefix_digest(prefix: str, fingerprint: str) -> str:
    return canonical_digest([{"role": "prompt", "content": prefix}], scope=fingerprint)

def _dump_call(tc_id: str, name: str, args: dict[str, object]) -> str:
    return json.dumps({"id": tc_id, "name": name, "arguments": args}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def _loads_dict(raw: str) -> dict[str, object] | None:
    try:
        parsed: object = json.loads(raw)
    except ValueError:
        return None
    return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else None

def _parse_args(raw: object) -> dict[str, object] | None:
    return {} if (raw is None or raw == "") else (cast("dict[str, object]", raw) if isinstance(raw, dict) else (_loads_dict(raw) if isinstance(raw, str) else None))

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
    try:
        return "tc:" + _dump_call(str(raw_id or ""), name, args)
    except (TypeError, ValueError):
        return None

def _encode_calls(tool_calls: Sequence[object], tool_names: Sequence[str]) -> list[str] | None:
    if not tool_calls:
        return ["name:" + n.strip() for n in tool_names if n.strip()]
    raw = [i for tc in tool_calls if (i := _encode_tool_call(tc)) is not None]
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
    return PromptCheckpoint(length=len(prompt), digest=_prefix_digest(prompt, fingerprint), echo=tuple(echo))

def _parse_tc_block(raw_json: str) -> tuple[str, str] | None:
    obj = _loads_dict(raw_json)
    name, args, raw_id = (obj.get("name"), obj.get("arguments"), obj.get("id")) if obj is not None else (None, None, None)
    if not isinstance(name, str) or not name.strip() or not isinstance(args, dict):
        return None
    return (name, _dump_call(raw_id or "", name, cast("dict[str, object]", args))) if (raw_id is None or isinstance(raw_id, str)) else None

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
    text = ""
    calls: list[str] = []
    for idx, item in enumerate(echo):
        if item.startswith("text:") and idx == 0 and item[5:]:
            text = item[5:]
        elif item.startswith(("tc:", "name:")):
            calls.append(item)
        else:
            return None
    return (text, calls)

def _calls_match(actual: list[tuple[str, str]], expected: list[str]) -> bool:
    return len(actual) == len(expected) and all((d == m[3:] if m.startswith("tc:") else n == m[5:]) for (n, d), m in zip(actual, expected, strict=True))

def select_delta(prompt: str, fingerprint: str, checkpoint: PromptCheckpoint) -> DeltaDecision:
    """Проверяет неизменность префикса и возвращает дельту промпта."""
    plen = checkpoint.length
    if len(prompt) < plen or _prefix_digest(prompt[:plen], fingerprint) != checkpoint.digest:
        return DeltaDecision("", "prompt_rewritten")
    tail = prompt[plen:]
    if not tail.strip():
        return DeltaDecision("", "empty_delta")
    expected, segment = _parse_echo(checkpoint.echo), _parse_assistant_segment(tail)
    if expected is None or segment is None or segment[0] != expected[0] or not _calls_match(segment[1], expected[1]):
        return DeltaDecision("", "echo_mismatch")
    return DeltaDecision(tail, "resumed")
