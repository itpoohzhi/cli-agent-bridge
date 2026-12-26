"""Сравнение эха хода, проекция дублей и проверка результатов инструментов."""
from __future__ import annotations
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
import json
import math
import re
from typing import Literal, NoReturn, cast
from core.agy_resume_json import RESUME_JSON_MAX_DEPTH, RESUME_JSON_MAX_SHARED_CHARS, exceeds_json_text_depth, safe_dumps_json
EchoMode = Literal["off", "shadow", "active"]
_FAST_MAX_KEYS, _FAST_MAX_CHARS, _FAST_MAX_DEPTH = min(64, RESUME_JSON_MAX_SHARED_CHARS // 128), RESUME_JSON_MAX_SHARED_CHARS // 4, 2
_STD_LOADS, _STD_DUMPS = json.loads, json.dumps
_SECTION_END_RE = re.compile(r"\n\n\[(?:user|assistant|system|developer|tool result[^\n\]]*)\](?:\n| |$)")
_RESULT_SECTION_RE = re.compile(r"(?:\A|\n\n)\[(?:tool result (?P<id>[^\[\]\r\n]+)|user|assistant|system|developer|attachments)\](?=[ \n]|\Z)")
_OPEN_TC_RE, _CLOSE_TC_RE = re.compile(r"(?<!\\)<tool_call>"), re.compile(r"(?<!\\)</tool_call>")
_TC_BLOCK_RE = re.compile(r"(?<!\\)<tool_call>(.*?)(?<!\\)</tool_call>\s*", re.DOTALL)
def _reject_const(value: str) -> NoReturn:
    raise ValueError(f"invalid JSON constant: {value}")
def _no_dup_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(out := dict(pairs)) != len(pairs):
        raise ValueError("duplicate JSON key")
    return out
_FAST_DECODER, _FAST_ENCODER = json.JSONDecoder(object_pairs_hook=_no_dup_pairs, parse_constant=_reject_const), json.JSONEncoder(sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
@dataclass(frozen=True, slots=True)
class EchoPolicy:  # Режимы проверки эха и явно разрешённые повторяемые инструменты.
    echo_dedup_mode: EchoMode = "off"
    exact_tool_result_mode: EchoMode = "off"
    repeatable_tool_names: frozenset[str] = frozenset()
@dataclass(frozen=True, slots=True)
class EchoCall:  # Идентификатор вызова, имя инструмента и канонические аргументы.
    call_id: str
    name: str
    canonical_args: str
@dataclass(frozen=True, slots=True)
class ProjectionResult:  # Вызовы и их позиции после удаления поздних дублей.
    calls: tuple[EchoCall, ...]
    retained_indices: tuple[int, ...]
    dropped: int
    dropped_call_ids: frozenset[str]
def project_late_duplicates(expected: Sequence[EchoCall], repeatable_names: frozenset[str]) -> ProjectionResult:
    """Удаляет поздние дубли по имени и аргументам для разрешённых имён."""
    seen: set[tuple[str, str]] = set()
    calls: list[EchoCall] = []
    positions: list[int] = []
    dropped_ids: set[str] = set()
    for index, call in enumerate(expected):
        if call.name in repeatable_names:
            if (key := (call.name, call.canonical_args)) in seen:
                dropped_ids.add(call.call_id)
                continue
            seen.add(key)
        calls.append(call)
        positions.append(index)
    return ProjectionResult(tuple(calls), tuple(positions), len(expected) - len(calls), frozenset(dropped_ids))
@dataclass(frozen=True, slots=True)
class ToolResultCheck:  # Идентификаторы вызовов, для которых не хватило секций результатов.
    missing_call_ids: frozenset[str]
    @property
    def ok(self) -> bool:
        return not self.missing_call_ids
def verify_tool_results_for_calls(tail_after_assistant: str, required_call_ids: Sequence[str], dropped_call_ids: frozenset[str] = frozenset()) -> ToolResultCheck:
    """Проверяет секции текущего хода. Рендерер экранирует заголовки внутри содержимого."""
    missing = Counter(cid for cid in required_call_ids if cid not in dropped_call_ids)
    for match in _RESULT_SECTION_RE.finditer(tail_after_assistant) if missing else ():
        if (call_id := match["id"]) is None:
            break
        if call_id in missing:
            missing[call_id] -= 1
            if not missing[call_id]:
                del missing[call_id]
                if not missing:
                    break
    return ToolResultCheck(frozenset(missing))
@dataclass(frozen=True, slots=True)
class AssistantSegment:  # Эхо ассистента в каноническом формате и позиция следующей секции.
    text: str
    calls: tuple[tuple[str, str, str], ...]
    end: int
    def matches(self, markers: Sequence[str]) -> bool:
        return len(self.calls) == len(markers) and all(
            (dumped == marker[3:] if marker.startswith("tc:") else name == marker[5:])
            for (name, dumped, _), marker in zip(self.calls, markers, strict=True)
        )
    def has_tool_results(self, tail: str) -> bool:
        return verify_tool_results_for_calls(tail[self.end:], [call_id for _, _, call_id in self.calls]).ok
def loads_strict_dict(raw: str) -> dict[str, object] | None:
    """Парсит JSON-объект с проверкой глубины, дублей ключей и NaN/Infinity."""
    if raw.count("{") + raw.count("[") > min(_FAST_MAX_DEPTH, RESUME_JSON_MAX_DEPTH) and exceeds_json_text_depth(raw, RESUME_JSON_MAX_DEPTH):
        return None
    try:
        parsed: object = _FAST_DECODER.decode(raw) if json.loads is _STD_LOADS else json.loads(raw, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_const)
    except (ValueError, TypeError, RecursionError):
        return None
    return cast("dict[str, object]", parsed) if type(parsed) is dict else None
def _flat_state(mapping: dict[object, object]) -> int:
    if len(mapping) > _FAST_MAX_KEYS:
        return 0
    for key, val in dict.items(mapping):
        t = type(val)
        if type(key) is not str or (t is not float and val is not None and t is not bool and t is not str and t is not int):
            return 0
        if t is float and not math.isfinite(cast("float", val)):
            return -1
    return 1
def _fast_dumps_checked(payload: dict[str, object], args: dict[object, object], min_depth: int) -> str | None:
    if RESUME_JSON_MAX_DEPTH < min_depth or (state := _flat_state(args)) == 0:
        return safe_dumps_json(payload)
    if state < 0:
        return None
    try:
        out = _FAST_ENCODER.encode(payload) if json.dumps is _STD_DUMPS else json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    return out if len(out) <= _FAST_MAX_CHARS else safe_dumps_json(payload)
def dump_canonical_dict(args: object) -> str | None:
    """Сериализует словарь аргументов в канонический JSON (fast-path для плоских dict)."""
    return _fast_dumps_checked(cast("dict[str, object]", args), cast("dict[object, object]", args), 1) if type(args) is dict else safe_dumps_json(args)
def dump_tool_call(call_id: str, name: str, args: object) -> str | None:
    """Сериализует вызов в канонический формат маркера эха."""
    payload: dict[str, object] = {"id": call_id, "name": name, "arguments": args}
    return _fast_dumps_checked(payload, cast("dict[object, object]", args), 2) if (type(call_id) is str and type(name) is str and type(args) is dict) else safe_dumps_json(payload)
def _parse_tool_calls(calls_part: str) -> tuple[tuple[str, str, str], ...] | None:
    calls: list[tuple[str, str, str]] = []
    pos = 0
    while pos < len(calls_part):
        if (block := _TC_BLOCK_RE.match(calls_part, pos)) is None or (obj := loads_strict_dict(block.group(1))) is None:
            return None
        name, args, raw_id = obj.get("name"), obj.get("arguments"), obj.get("id")
        if not isinstance(name, str) or not name.strip() or not isinstance(args, dict) or not isinstance(raw_id, (str, type(None))):
            return None
        if (dumped := dump_tool_call(call_id := (raw_id or ""), name, args)) is None:
            return None
        calls.append((name, dumped, call_id))
        pos = block.end()
    return tuple(calls)
def parse_assistant_segment(tail: str) -> AssistantSegment | None:
    """Извлекает первый блок ассистента из дельты промпта."""
    if not (stripped := tail.lstrip("\r\n")).startswith("[assistant]\n"):
        return None
    rest = stripped[len("[assistant]\n"):]
    end = end_m.start() if (end_m := _SECTION_END_RE.search(rest)) else len(rest)
    body = rest[:end]
    text = (body[:open_m.start()] if (open_m := _OPEN_TC_RE.search(body)) else body).strip()
    if _CLOSE_TC_RE.search(text):
        return None
    calls = _parse_tool_calls(body[open_m.start():]) if open_m else ()
    return None if calls is None else AssistantSegment(text, calls, len(tail) - len(rest) + end)
