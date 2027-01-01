"""Ядро эмуляции OpenAI function calling: чистые функции без I/O; реэкспорт в `server.py`."""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable
from core import (
    agy_v2_wire as _avw, tool_block_parsing as _tbp, tool_block_telemetry as _tbt, tool_call_envelope as _tce, tool_fragment_redaction as _tfr,
    tool_envelope_reconstruct as _ter, tool_json_repair as _tjr, tool_post_call_policy as _tpcp, tool_post_call_tail as _tpct, tool_stream_buffer as _tsb,
)
from core.backend_adapter import ToolCall, ToolFunction, TurnEvent, TurnResult
from core.log_redaction import redact_log_text
from core.invoke_xml_parser import INVOKE_CANDIDATE_RE as _INVOKE_CANDIDATE_RE, drain_invoke as _drain_invoke_impl, parse_execute_block as _parse_execute_block_impl, parse_invoke_arguments as _parse_invoke_arguments_impl
from core.tool_call_schema_policy import canonicalize_tool_invocation as _canonicalize_tool_invocation, resolve_exec_tool_name as _resolve_exec_tool_name, resolve_parameters_schema as _resolve_parameters_schema, strip_undeclared_bash_metadata as _strip_undeclared_bash_metadata
from core.tool_call_shape import DEFAULT_MAX_PARALLEL_DEPTH as DEFAULT_MAX_PARALLEL_DEPTH, _PARALLEL_NAME, _SUBCALL_ARGS_KEYS, _call_name_and_args as _call_name_and_args, _has_unnamed as _has_unnamed, _normalize_arguments as _normalize_arguments, _normalize_tool_call as _normalize_tool_call, _parallel_items as _parallel_items, _subcall_name as _subcall_name, _with_arguments as _with_arguments, has_any_unnamed_call as has_any_unnamed_call, has_unnamed_call as has_unnamed_call
from core.prompt_prefix_stability import PrefixStabilityConfig as PrefixStabilityConfig, _render_message as _render_stable_message, _render_tools_section, assemble_prompt_blocks, compute_tools_budget_overhead as compute_tools_budget_overhead, escape_role_delimiters as escape_role_delimiters
from core.stream_fsm.repetition_guard import StreamRepetitionGuard
from core.tool_trailing_semicolon_repair import recover_eof_tool_inner
from core.tool_eof_multi_recovery import is_eof_multi_recovery_enabled, recover_eof_multi_tool_blocks
from core.tool_mode import DEFAULT_EMULATE_SPEC, NormalizerModeSpec, NormalizerSinks, ToollessTagPolicy, ToolMode, find_rejected_envelope, rejected_envelope_prefix_len, _tool_choice_none as _tool_choice_none
from core.stream_tag_prefix import has_tool_prefix_candidate, invoke_normalizable_envelope, partial_prefix_len

logger = logging.getLogger(__name__)
_recover_trailing_braces = _tbp.recover_trailing_braces
_loads_tolerant = _tbp.loads_tolerant_json
_find_tool_close_outside_string = _tbp.find_tool_close_outside_string
_envelope_schemas = _ter.envelope_schemas

TOOL_CALL_OPEN = "<tool_call>"
TOOL_CALL_CLOSE = "</tool_call>"

DEFAULT_MAX_REPETITION_REPEATS = 20  # ADR-0020 (BND-001): умолчания RepetitionGuard
DEFAULT_MAX_REPETITION_TOKEN_LEN = 64
REPETITION_MIN_REPEATS = 3
REPETITION_MAX_REPEATS_CAP = 1000

def verify_tool_call_envelope_safe(payload: str, *, max_chars: int = 262_144, max_bytes: int = 393_216, allow_tail_capture: bool = False):
    from core.tool_call_safe_verifier import verify_tool_call_payload
    return verify_tool_call_payload(payload, max_chars=max_chars, max_bytes=max_bytes, allow_tail_capture=allow_tail_capture)


def _flatten_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
        return "\n".join(p for p in parts if p)
    return str(content)


def _render_content(content: Any, counter: list) -> str:
    """Содержимое сообщения -> текст; на месте изображений маркер `[image N]`.

    Нумерация сквозная по порядку появления во всей истории. Неизвестные
    НЕ-image части (например input_audio) молча пропускаются, как раньше.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "image_url":
                    counter[0] += 1
                    parts.append(f"[image {counter[0]}]")
                elif "text" in item and item.get("text") is not None:
                    parts.append(str(item["text"]))
        return "\n".join(p for p in parts if p)
    return str(content)


def _render_tool_call(item: Any) -> str:
    """Историю вызова рендерим тем же блоком, что просим от модели."""
    payload = json.dumps(_normalize_tool_call(item), ensure_ascii=False)
    return f"{TOOL_CALL_OPEN}{payload}{TOOL_CALL_CLOSE}"


def _tool_choice_name(tool_choice: Any) -> str:
    """Имя обязательного инструмента из tool_choice ("" — без принуждения)."""
    if not isinstance(tool_choice, dict):
        return ""
    fn = (
        tool_choice.get("function")
        if isinstance(tool_choice.get("function"), dict)
        else {}
    )
    name = fn.get("name") or tool_choice.get("name") or ""
    return str(name) if name else ""


def _tools_section(
    tools: list, tool_choice: Any = None, has_attachments: bool = False, sort_keys: bool = False
) -> str:
    """Английская секция протокола и схем инструментов для промпта."""
    return _render_tools_section(tools, tool_choice, has_attachments, sort_keys=sort_keys)


def tools_protocol_section(
    tools: list,
    tool_choice: Any = None,
    *,
    has_attachments: bool = False,
    attachment_tool: str = "Read",
    sort_keys: bool = False,
) -> str:
    """Секция протокола `<tool_call>`; при `has_attachments` запрет исключает чтение вложений `attachment_tool`."""
    if not tools or _tool_choice_none(tool_choice):
        return ""
    return _render_tools_section(tools, tool_choice, has_attachments, attachment_tool, sort_keys=sort_keys)


def pure_text_protocol_instruction(
    *, has_attachments: bool = False, attachment_tool: str = "Read"
) -> str:
    """Инструкция текстового хода: нативные инструменты запрещены (кроме чтения вложений)."""
    exception = (
        f", except {attachment_tool} on the attachment files listed under [attachments]"
        if has_attachments
        else ""
    )
    return (
        "[CRITICAL: DO NOT USE ANY TOOLS (no read_file, no grep, no bash, no agent tools)"
        f"{exception}. Provide your analysis and answer directly as pure text.]"
    )


def _render_message(msg: Any, counter: list | None = None) -> str:
    """Одно сообщение истории -> текстовый блок (с рендером tool-вызовов/результатов)."""
    cfg = PrefixStabilityConfig.from_env()
    return _render_stable_message(
        msg,
        counter if counter is not None else [0],
        escape_roles=cfg.enabled,
        prune_marker=cfg.prune_marker,
        sort_keys=cfg.tools_sort_keys,
    )[1]


def _attachments_section(images: list) -> str:
    """Хвост промпта метода workspace-read (эталон — kit/mkprompt.py)."""
    lines = [
        "[attachments]",
        "This request includes %d image(s) as local files in the working directory. "
        "The markers [image N] in the conversation refer to them in order."
        % len(images),
    ]
    for index, image in enumerate(images, 1):
        lines.append(
            "- [image %d] ./%s (%s, %d bytes)"
            % (index, image["name"], image["mime"], len(image["data"]))
        )
    lines.append(
        "Open each image with the Read tool on exactly these paths before answering about it "
        "(Read is the only built-in tool you may use, and only on these files). Do not claim to "
        "see an image you have not opened. If an image cannot be opened, say so explicitly "
        "instead of guessing."
    )
    return "\n".join(lines)


def _messages_to_prompt(
    messages: list,
    tools: list | None = None,
    tool_choice: Any = None,
    images: list | None = None,
) -> str:
    """Единый текстовый промпт; с tools — секция протокола, с images — [attachments] (C-09)."""
    cfg = PrefixStabilityConfig.from_env()
    t_sec = (
        _tools_section(tools, tool_choice, bool(images), cfg.tools_sort_keys)
        if tools and not _tool_choice_none(tool_choice)
        else ""
    )
    text = assemble_prompt_blocks(
        messages,
        tools=None,
        tool_choice=tool_choice,
        images=None,
        config=cfg,
        tools_section=t_sec,
    )
    return f"{text}\n\n{_attachments_section(images)}" if images else text


def _strip_code_fence(text: str) -> str:
    """Снять обёртку ```…``` или ~~~…~~~ (в т.ч. ```json) вокруг JSON внутри блока."""
    body = text.strip()
    if body.startswith(("```", "~~~")):
        newline = body.find("\n")
        body = body[newline + 1 :] if newline != -1 else body[3:]
    if body.rstrip().endswith(("```", "~~~")):
        body = body.rstrip()[:-3]
    return body.strip()


_EXEC_SYNONYMS = frozenset({"execute", "run_command", "shell", "terminal"})
_DECLARED_TOOL_NAME_RE = re.compile(r'"(?:name|tool|action|tool_name)"\s*:\s*"([^"\\]+)"')
_TAIL_TOOL_NAME_RE = re.compile(
    r',\s*"(?:name|tool|action|tool_name)"\s*:\s*"([^"\\]+)"\s*(?:,\s*"id"\s*:\s*"(?:[^"\\]|\\.)*"\s*)?\}\s*$'
)


def _schema_arg_keys(text: str, tool_schemas: dict[str, Any] | None) -> tuple[frozenset[str] | None, frozenset[str] | None]:
    match = _DECLARED_TOOL_NAME_RE.search(text[:512]) if tool_schemas else None
    if match is None and tool_schemas and len(text) > 512:
        match = _TAIL_TOOL_NAME_RE.search(text[-512:])
    if match is None:
        return None, None
    name = match.group(1).strip()
    params = _resolve_parameters_schema(name, tool_schemas)
    if params is None and name.casefold() in (_EXEC_SYNONYMS | {"bash"}):
        params = _resolve_parameters_schema(_resolve_exec_tool_name(name, tool_schemas), tool_schemas)
    if params is None:
        return None, None
    props, req = params.get("properties"), params.get("required")
    required = frozenset(filter(lambda k: isinstance(k, str), req)) if isinstance(req, list) else frozenset()
    allowed = (frozenset(props) if isinstance(props, dict) else frozenset()) | required
    return (allowed or None), (required or None)


def _canonical_tool_invocation(
    name: str,
    arguments: dict[str, Any],
    tool_schemas: dict[str, Any] | None = None,
    *,
    synthesize_required_description: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Делегирует канонизацию вызова в ``core.tool_call_schema_policy``."""
    canon_name, canon_args = _canonicalize_tool_invocation(
        name, arguments, tool_schemas, synthesize_required_description=synthesize_required_description
    )
    return canon_name, dict(canon_args)


def _extract_tool_call_name(obj: dict[str, Any]) -> str | None:
    if "name" in obj:
        val = obj.get("name")
        return val.strip() if isinstance(val, str) and val.strip() else None
    for alt_key in ("tool", "action", "tool_name"):
        val = obj.get(alt_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_name_and_args(obj: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    target = obj["function"] if ("name" not in obj and isinstance(obj.get("function"), dict)) else obj
    name = _extract_tool_call_name(target)
    arguments = None if name is None else ({} if "arguments" not in target else _normalize_arguments(target.get("arguments")))
    return None if (name is None or arguments is None) else (name, arguments)


def _parse_tool_call_block(
    inner: str, tool_schemas: dict[str, Any] | None = None, *, json_repair_enabled: bool = False,
    envelope_hoist_enabled: bool = False, envelope_conflict_guard_enabled: bool = True,
    v2_enabled: bool | None = None, envelope_reconstruct_enabled: bool = False,
) -> dict | None:
    """Содержимое блока -> {"name","arguments"}; None, если блок невалиден."""
    v2_handled, v2_block = _avw.parse_tool_block_if_v2(inner, v2_enabled=v2_enabled)
    if v2_handled:
        return v2_block
    if envelope_reconstruct_enabled is True and (result := _ter.reconstruct_tool_call(
        inner, tool_schemas, enabled=True, json_repair_enabled=json_repair_enabled, v2_enabled=bool(v2_enabled),
    )).outcome != "not_applicable":
        if result.outcome == "reject" or (pair := _extract_name_and_args(result.call or {})) is None:
            return None
        name, arguments = _canonical_tool_invocation(*pair, tool_schemas)
        return {"name": name, "arguments": arguments}
    stripped = _strip_code_fence(inner)
    verdict = _tce.extract_tool_call_name_strict(stripped, tool_schemas=_envelope_schemas(tool_schemas), hoist_enabled=envelope_hoist_enabled, conflict_guard_enabled=envelope_conflict_guard_enabled)
    if verdict.kind in (_tce.EnvelopeKind.NAME_CONFLICT, _tce.EnvelopeKind.WRONG_ENVELOPE_ARGS_ONLY):
        return None
    if (verdict.kind is _tce.EnvelopeKind.HOISTED or (verdict.kind is _tce.EnvelopeKind.STANDARD and verdict.reason == "flat_lift")) and verdict.name is not None:
        name, arguments = _canonical_tool_invocation(verdict.name, verdict.arguments or {}, tool_schemas)
        return {"name": name, "arguments": arguments}
    allowed, required = _schema_arg_keys(stripped, tool_schemas) if json_repair_enabled else (None, None)
    try:
        obj = _loads_tolerant(stripped, json_repair_enabled=json_repair_enabled, allowed_arg_keys=allowed, required_arg_keys=required)
    except ValueError:
        return None
    extracted = _extract_name_and_args(obj) if isinstance(obj, dict) else None
    if extracted is None:
        return None
    name, arguments = _canonical_tool_invocation(extracted[0], extracted[1], tool_schemas)
    return {"name": name, "arguments": arguments}


class LiveParserError(Exception):
    """Strict-live (AD-002): recognized `<tool_call>` блок невалиден либо не закрыт.

    При `strict_live=True` исключение завершает весь ход без выдачи сырого XML.
    Legacy-режим (stream=false либо без sink) отдаёт блок текстом.
    """

    def __init__(self, *args: object, error_kind: str = "") -> None:
        super().__init__(*(redact_log_text(str(arg)) for arg in args))
        self.error_kind: str = error_kind


def _is_quoted_open(text: str, start: int) -> bool:
    """`<tool_call>` в inline-коде markdown (`` `<tool_call>` ``) — не тег."""
    if start > 0 and text[start - 1] == "`":
        return True
    tail = text[start + len(TOOL_CALL_OPEN) : start + len(TOOL_CALL_OPEN) + 3]
    return bool(tail) and tail[0] == "`" and tail != "```"


def _split_tool_call_inner(inner: str) -> list[str]:
    """Разбить содержимое блока по вложенным `<tool_call>` вне строковых литералов JSON.

    Модель иногда пропускает `</tool_call>` между соседними вызовами пачки и ставит
    один общий закрывающий тег в конце. Литерал `<tool_call>` внутри JSON-строки
    границей не считается (та же логика, что в `_find_close_outside_string`).
    Пустые сегменты сохраняются: пустой элемент делает всю пачку невалидной.
    """
    segments: list[str] = []
    seg_start = 0
    for index in _ter.iter_structural_tags(inner, (TOOL_CALL_OPEN,)):
        if not _is_quoted_open(inner, index):
            segments.append(inner[seg_start:index])
            seg_start = index + len(TOOL_CALL_OPEN)
    segments.append(inner[seg_start:])
    return segments


def _parse_tool_call_blocks(
    inner: str, tool_schemas: dict[str, Any] | None = None, *, json_repair_enabled: bool = False,
    envelope_hoist_enabled: bool = False, envelope_conflict_guard_enabled: bool = True,
    v2_enabled: bool | None = None, envelope_reconstruct_enabled: bool = False,
) -> list[dict] | None:
    """Содержимое блока -> список вызовов; None, если блок (или любой его член) невалиден."""
    v2_handled, v2_blocks = _avw.parse_tool_blocks_if_v2(inner, open_tag=TOOL_CALL_OPEN, v2_enabled=v2_enabled)
    if v2_handled:
        return v2_blocks
    # Ограничение реконструкции одним объектом действует только вне V2.
    single_only = envelope_reconstruct_enabled is True and json_repair_enabled is True
    v2_enabled = False
    single = _parse_tool_call_block(
        inner, tool_schemas, json_repair_enabled=json_repair_enabled, envelope_hoist_enabled=envelope_hoist_enabled,
        envelope_conflict_guard_enabled=envelope_conflict_guard_enabled,
        envelope_reconstruct_enabled=envelope_reconstruct_enabled, v2_enabled=v2_enabled,
    )
    if single is not None:
        return [single]
    if single_only or TOOL_CALL_OPEN not in inner:
        return None
    segments = _split_tool_call_inner(inner)
    if len(segments) < 2:
        return None
    calls: list[dict] = []
    for segment in segments:
        call = _parse_tool_call_block(segment, tool_schemas, json_repair_enabled=json_repair_enabled, envelope_hoist_enabled=envelope_hoist_enabled,
                                     envelope_conflict_guard_enabled=envelope_conflict_guard_enabled, envelope_reconstruct_enabled=envelope_reconstruct_enabled, v2_enabled=False)
        if call is None:
            return None
        calls.append(call)
    return calls


_OPAQUE_BLOCK = "￼"  # в `_history` на месте разобранного блока вызова


# CommonMark §4.5: >= 3 символов забора и <= 3 пробелов отступа.
_COMMONMARK_FENCE_MIN_RUN = 3


def _fence_run(line: str) -> tuple[str, int, str]:
    """Строка -> (символ, длина серии, остаток), если это строка-забор fenced-блока.

    Забор — серия от 3 одинаковых бэктиков или тильд после отступа до 3 пробелов;
    ("", 0, "") — не забор.
    """
    stripped = line.lstrip(" ")
    if (
        len(line) - len(stripped) > _COMMONMARK_FENCE_MIN_RUN
        or stripped[:1] not in ("`", "~")
    ):
        return "", 0, ""
    char = stripped[0]
    rest = stripped.lstrip(char)
    run = len(stripped) - len(rest)
    return (char, run, rest) if run >= _COMMONMARK_FENCE_MIN_RUN else ("", 0, "")


def _is_fence_open(char: str, run: int, rest: str) -> bool:
    """Строка-забор открывает блок: в info-строке бэктик-забора нет бэктиков."""
    return bool(run) and (char == "~" or "`" not in rest)


def _is_atx_heading(line: str) -> bool:
    """Строка — ATX-заголовок: отступ до 3 пробелов, 1-6 `#`, затем пробел/таб/конец."""
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    rest = stripped.lstrip("#")
    return 1 <= len(stripped) - len(rest) <= 6 and (
        not rest.rstrip("\r") or rest[0] in " \t"
    )


def _code_context(
    doc: str, pos: int, final: bool, *, code_end: list[int] | None = None
) -> str:
    """Положение `pos` в `doc` относительно markdown-кода: "code" | "text" | "wait".

    "code" — внутри fenced-блока (CommonMark: забор с отступом до 3 пробелов, закрывает
    серия того же символа (``` или ~~~) не короче открывающей, без текста после неё) или парного inline-кода (серия из
    k бэктиков и ближайшая серия ровно из k в том же абзаце; абзац обрывают пустая
    строка, забор и ATX-заголовок — он сам отдельный блок). Непарная серия — обычный
    текст. "wait" — ответ зависит от ещё не пришедшего текста (только при `final=False`).
    Результат определяется одним `doc`, поэтому не зависит от нарезки потока на чанки.
    """
    line_start = doc.rfind("\n", 0, pos) + 1
    fence_char, fence_len, para, index = "", 0, 0, 0
    while index < line_start:
        eol = doc.index("\n", index)
        line = doc[index:eol]
        char, run, rest = _fence_run(line)
        if fence_len:
            if char == fence_char and run >= fence_len and not rest.strip(" \t\r"):
                fence_len, para = 0, eol + 1
        elif _is_fence_open(char, run, rest):
            fence_char, fence_len = char, run
        elif not line.strip() or _is_atx_heading(line):
            para = eol + 1
        index = eol + 1
    if fence_len:
        return "code"
    eol = doc.find("\n", pos)
    char, run, rest = _fence_run(doc[line_start : len(doc) if eol == -1 else eol])
    if _is_fence_open(char, run, rest):  # тег в info-строке забора
        if code_end is not None:
            code_end[:] = [len(doc) if eol == -1 else eol + 1]
        return "code" if eol != -1 or final else "wait"
    para_end, decided = len(doc), final
    index = len(doc) if eol == -1 else eol + 1
    if _is_atx_heading(doc[line_start : len(doc) if eol == -1 else eol]):
        para = line_start  # заголовок — отдельный однострочный блок
        if eol != -1:
            para_end, decided, index = eol, True, len(doc)
    while index < len(doc):  # абзац кончается пустой строкой, забором или заголовком
        nxt = doc.find("\n", index)
        line = doc[index : len(doc) if nxt == -1 else nxt]
        # заголовок с текстом после `#` решён по префиксу, не дожидаясь конца строки
        if (
            nxt == -1
            and not final
            and not (_is_atx_heading(line) and line.lstrip(" ").lstrip("#"))
        ):
            break
        char, run, rest = _fence_run(line)
        if not line.strip() or _is_fence_open(char, run, rest) or _is_atx_heading(line):
            para_end, decided = index, True
            break
        if nxt == -1:
            break
        index = nxt + 1
    # Частый случай обычного inline-кода: одинаковые одиночные разделители
    # образуют последовательные пары. C count/find избегают Python-индекса
    # и обхода каждого символа длинного уже опубликованного абзаца.
    if doc.find("\\", para, pos) == -1 and doc.find("``", para, para_end) == -1:
        if doc.count("`", para, pos) % 2 == 0:
            return "text"
        close = doc.find("`", pos, para_end)
        if close == -1:
            return "text" if decided else "wait"
        close_end = close + 1
        if code_end is not None:
            code_end[:] = [close_end]
        return "wait" if close_end == len(doc) and not final else "code"

    # Индекс следующей серии той же длины строится один раз на абзац.
    # Поиск закрытия для каждой непарной серии через скан всего хвоста был O(N²).
    next_run: dict[int, int] = {}
    last_by_length: dict[int, int] = {}
    for match in reversed(list(_BACKTICK_RUN_RE.finditer(doc, para, para_end))):
        run_length = match.end() - match.start()
        next_run[match.start()] = last_by_length.get(run_length, -1)
        last_by_length[run_length] = match.end()
    index = para
    while index < pos:
        char = doc[index]
        if char == "\\":
            index += 2
        elif char != "`":
            index += 1
        else:
            open_start = index
            while index < para_end and doc[index] == "`":
                index += 1
            close_end = next_run.get(open_start, -1)
            if close_end == -1:
                if not decided:  # пара может прийти позже
                    return "wait"
            elif close_end > pos:
                if code_end is not None:
                    code_end[:] = [close_end]
                return "wait" if close_end == len(doc) and not final else "code"
            else:
                index = close_end
    return "text"


_BACKTICK_RUN_RE = re.compile(r"`+")


class RepetitionLoopDetected(LiveParserError):
    """RepetitionGuard обнаружил авторегрессионный цикл повторений (ADR-0020)."""

    code = "upstream_repetition_loop"


_SEPARATOR_LINE_RE = re.compile(r"^[-=*_]{3,}$")
_TABLE_SEP_LINE_RE = re.compile(
    r"^\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?$"
)
_NUMERIC_VECTOR_LINE_RE = re.compile(r"^(?=.*\d)[\d\s.,;:+()\[\]{}%−-]+$")
# SSOT-лимит буфера RepetitionGuard для незавершённых строк и числовых векторов.
_GUARD_MAX_BUFFER_CHARS = 32768
# Разбиение только по \r\n, \n, \r (без \v, \f, \u0085, \u2028, \u2029).
_CRLF_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+")
_GuardState = tuple[str, int, int, bool, str, bool, bool, int]


def _is_guard_data_line(stripped: str, in_table: bool) -> tuple[bool, bool]:
    """Определить, нужно ли пропустить строку и активна ли Markdown-таблица."""
    if _TABLE_SEP_LINE_RE.fullmatch(stripped):
        return True, True
    if in_table:
        if (
            stripped
            and "|" in stripped
            and (
                stripped.startswith("|")
                or stripped.endswith("|")
                or " || " not in stripped
            )
        ):
            return True, True
        in_table = False
    if len(stripped) < _GUARD_MAX_BUFFER_CHARS and (
        _SEPARATOR_LINE_RE.fullmatch(stripped)
        or _NUMERIC_VECTOR_LINE_RE.fullmatch(stripped)
    ):
        return True, in_table
    return False, in_table


def _unpack_guard_state(state: tuple[Any, ...] | None) -> _GuardState:
    if not state:
        return "", 0, 0, False, "", False, False, 0
    fence_char = str(state[0] or "")
    fence_len = int(state[1] or 0) if len(state) >= 2 else 0
    inline_ticks = int(state[2] or 0) if len(state) >= 3 else 0
    in_table = bool(state[3]) if len(state) >= 4 else False
    pending_line = str(state[4] or "") if len(state) >= 5 else ""
    line_mid = bool(state[5]) if len(state) >= 6 else False
    skip_table_eol = bool(state[6]) if len(state) >= 7 else False
    last_cr = int(state[7]) if len(state) >= 8 else 0
    return (
        fence_char,
        fence_len,
        inline_ticks,
        in_table,
        pending_line,
        line_mid,
        skip_table_eol,
        last_cr,
    )


def _pack_guard_state(
    fence_char: str,
    fence_len: int,
    inline_ticks: int,
    in_table: bool = False,
    pending_line: str = "",
    line_mid: bool = False,
    skip_table_eol: bool = False,
    last_cr: int = 0,
) -> _GuardState | None:
    return (fence_char, fence_len, inline_ticks, in_table, pending_line, line_mid, skip_table_eol, last_cr) if (
        fence_len or inline_ticks or in_table or pending_line or line_mid or skip_table_eol or last_cr
    ) else None


def _may_be_exempt_prefix(raw_line: str, in_table: bool) -> bool:
    """Проверить, может ли неполная строка стать таблицей, разделителем или fence."""
    s = raw_line.lstrip(" \t")
    if not s:
        return True
    if in_table:
        return ("|" in s) or (len(s) <= DEFAULT_MAX_REPETITION_TOKEN_LEN)
    if (
        all(ch in "|:- \t" for ch in s)
        or all(ch in "-=*_ \t" for ch in s)
        or all(ch in "0123456789.,;:+()[]{}%−- \t" for ch in s)
    ):
        return True
    return s.startswith(("```", "~~~")) or (
        len(s) < _COMMONMARK_FENCE_MIN_RUN
        and (all(ch == "`" for ch in s) or all(ch == "~" for ch in s))
    )


def _strip_inline_code_line(raw_line: str, inline_ticks: int) -> tuple[str, int]:
    """Вырезать inline-код из строки с переносом незакрытого состояния `inline_ticks`."""
    out: list[str] = []
    idx = 0
    length = len(raw_line)
    while idx < length:
        ch = raw_line[idx]
        if ch == "`":
            end = idx
            while end < length and raw_line[end] == "`":
                end += 1
            run = end - idx
            if inline_ticks == 0:
                inline_ticks = run
                out.append(" ")
            elif run == inline_ticks:
                inline_ticks = 0
                out.append(" ")
            idx = end
            continue
        if inline_ticks == 0 or ch in ("\n", "\r"):
            out.append(ch)
        idx += 1
    return "".join(out), inline_ticks


def _collapse_incomplete_fence_line(
    raw_line: str, fence_char: str, fence_len: int
) -> str:
    """Схлопнуть хвостовые пробелы потенциального закрывающего fence."""
    char, run, rest = _fence_run(raw_line)
    if char == fence_char and run >= fence_len and not rest.strip(" \t"):
        return fence_char * fence_len + (" " if rest else "")
    return raw_line


def _can_buffer_incomplete_line(
    raw_line: str,
    fence_char: str,
    fence_len: int,
    inline_ticks: int,
    in_table: bool,
) -> bool:
    """Проверить, можно ли отложить неполную строку до следующего чанка."""
    if len(raw_line) >= _GUARD_MAX_BUFFER_CHARS:
        return False
    if fence_len:
        stripped_indent = raw_line.lstrip(" ")
        return (
            len(raw_line) - len(stripped_indent) <= _COMMONMARK_FENCE_MIN_RUN
            and (not stripped_indent or stripped_indent.startswith(fence_char))
        )
    return not inline_ticks and _may_be_exempt_prefix(raw_line, in_table)


def _strip_complete_guard_line(
    raw_line: str,
    fence_char: str,
    fence_len: int,
    inline_ticks: int,
    in_table: bool,
) -> tuple[str | None, str, int, int, bool]:
    """Обработать завершённую логическую строку и обновить состояние забора/таблицы."""
    line = raw_line.rstrip("\r\n")
    char, run, rest = _fence_run(line)
    if fence_len:
        if char == fence_char and run >= fence_len and not rest.strip(" \t\r"):
            fence_char, fence_len = "", 0
        return None, fence_char, fence_len, inline_ticks, in_table
    if len(line) >= _GUARD_MAX_BUFFER_CHARS and not (
        in_table and line.lstrip(" \t").startswith("|")
    ):
        stripped_line, inline_ticks = _strip_inline_code_line(raw_line, inline_ticks)
        return stripped_line, fence_char, fence_len, inline_ticks, False
    if _is_fence_open(char, run, rest):
        return None, char, run, 0, False
    stripped_line, inline_ticks = _strip_inline_code_line(raw_line, inline_ticks)
    if inline_ticks:
        return stripped_line, fence_char, fence_len, inline_ticks, False
    skip, in_table = _is_guard_data_line(stripped_line.strip(), in_table)
    return (
        None if skip else stripped_line,
        fence_char,
        fence_len,
        inline_ticks,
        in_table,
    )


def _strip_code_for_guard(
    text: str,
    state: tuple[Any, ...] | None = None,
    *,
    final: bool = False,
) -> tuple[str, _GuardState | None]:
    """Текст без fenced/inline-кода, разделителей, таблиц и числовых векторов."""
    out: list[str] = []
    (
        fence_char,
        fence_len,
        inline_ticks,
        in_table,
        pending_line,
        line_mid,
        skip_table_eol,
        last_cr,
    ) = _unpack_guard_state(state)
    if last_cr and not pending_line and text:
        prev_cr = last_cr
        last_cr = 0
        if text.startswith("\n"):
            if prev_cr == 2:
                out.append("\n")
            text = text[1:]
    if pending_line:
        text = pending_line + text
        pending_line = ""
    parts = _CRLF_LINE_RE.findall(text)
    last_idx = len(parts) - 1
    last_line_emitted = False
    for idx, raw_line in enumerate(parts):
        if skip_table_eol:
            if raw_line.endswith(("\n", "\r")):
                skip_table_eol = False
            last_line_emitted = False
            continue
        is_incomplete = (
            idx == last_idx and not final and not raw_line.endswith(("\n", "\r"))
        )
        if not line_mid and is_incomplete:
            if (
                in_table
                and not fence_len
                and not inline_ticks
                and len(raw_line) >= _GUARD_MAX_BUFFER_CHARS
                and raw_line.lstrip(" \t").startswith("|")
            ):
                skip_table_eol = True
                last_line_emitted = False
                continue
            if fence_len:
                raw_line = _collapse_incomplete_fence_line(
                    raw_line, fence_char, fence_len
                )
            if _can_buffer_incomplete_line(
                raw_line, fence_char, fence_len, inline_ticks, in_table
            ):
                pending_line = raw_line
                last_line_emitted = False
                continue
            line_mid = True
            if not fence_len:
                in_table = False
        if line_mid:
            if raw_line.endswith(("\n", "\r")):
                line_mid = False
            if not fence_len:
                stripped_line, inline_ticks = _strip_inline_code_line(
                    raw_line, inline_ticks
                )
                out.append(stripped_line)
                last_line_emitted = True
            else:
                last_line_emitted = False
            continue
        emit, fence_char, fence_len, inline_ticks, in_table = (
            _strip_complete_guard_line(
                raw_line, fence_char, fence_len, inline_ticks, in_table
            )
        )
        if emit is not None:
            out.append(emit)
            last_line_emitted = True
        else:
            last_line_emitted = False
    if final:
        line_mid = False
        skip_table_eol = False
        last_cr = 0
    elif text:
        if not pending_line and text.endswith("\r"):
            last_cr = 2 if last_line_emitted else 1
        else:
            last_cr = 0
    return "".join(out), _pack_guard_state(fence_char, fence_len, inline_ticks, in_table, pending_line, line_mid, skip_table_eol, last_cr)


class RepetitionGuard:
    """Тонкий фасад к StreamRepetitionGuard (ADR-0020, M-MOD-I2)."""

    def __init__(
        self,
        max_repeats: int = DEFAULT_MAX_REPETITION_REPEATS,
        max_token_len: int = DEFAULT_MAX_REPETITION_TOKEN_LEN,
        enabled: bool = True,
    ) -> None:
        self.enabled = bool(enabled)
        self.max_repeats = (
            min(int(max_repeats), REPETITION_MAX_REPEATS_CAP)
            if int(max_repeats) >= 1
            else DEFAULT_MAX_REPETITION_REPEATS
        )
        self.max_token_len = (
            int(max_token_len)
            if int(max_token_len) >= 1
            else DEFAULT_MAX_REPETITION_TOKEN_LEN
        )
        self._max_buffer = max(
            _GUARD_MAX_BUFFER_CHARS, (self.max_repeats + 10) * (self.max_token_len + 4)
        )
        self._keep_buffer = self._max_buffer // 2
        self._buffer_fence: tuple[Any, ...] | None = None
        self._guard = StreamRepetitionGuard(
            max_repeats=self.max_repeats,
            max_token_len=self.max_token_len,
            enabled=self.enabled,
        )

    @property
    def detected(self) -> bool:
        return self._guard.detected

    @property
    def loop_detected(self) -> bool:
        return self._guard.detected

    @property
    def triggered(self) -> bool:
        return self._guard.detected

    def reset(self) -> None:
        self._buffer_fence = None
        self._guard.reset()

    def feed(self, chunk: str) -> tuple[str, bool]:
        """Принять очередной кусок текста; `(chunk, loop_detected)`."""
        if not self.enabled or not chunk or self._guard.detected:
            return chunk, self._guard.detected
        cleaned, self._buffer_fence = _strip_code_for_guard(chunk, self._buffer_fence)
        if cleaned:
            self._guard.feed(cleaned)
        return chunk, self._guard.detected

    def check(self, chunk: str | None = None) -> bool:
        """Скормить `chunk` (если дан) и вернуть флаг детекции."""
        if chunk:
            return self.feed(chunk)[1]
        return self.detected

    def detect(self, text: str) -> bool:
        """Разовая проверка целого текста без изменения состояния guard."""
        if not self.enabled or not text:
            return False
        cleaned, _ = _strip_code_for_guard(text, None, final=True)
        if not cleaned:
            return False
        temp = StreamRepetitionGuard(
            max_repeats=self.max_repeats,
            max_token_len=self.max_token_len,
            enabled=self.enabled,
        )
        return temp.feed(cleaned)[1]


def _parse_invoke_arguments(inner: str) -> dict:
    """Фасад к ``core.invoke_xml_parser.parse_invoke_arguments``."""
    return _parse_invoke_arguments_impl(inner)


def _parse_execute_block(
    buf: str, start: int = 0, tool_schemas: dict[str, Any] | None = None
) -> tuple[dict | None, int] | None:
    """Фасад к ``core.invoke_xml_parser.parse_execute_block``."""
    return _parse_execute_block_impl(buf, start, tool_schemas=tool_schemas)


def _log_malformed_tool_block(inner: str, window_chars: int, redact_margin_chars: int, *, repair_enabled: bool | None = None, inherit_none: bool = True) -> None:
    stripped, err_pos = _strip_code_fence(inner), None
    try:
        _tbt.loads_strict_no_dups(stripped)
    except (ValueError, RecursionError) as exc:
        err_pos = exc.pos + max(0, inner.find(stripped)) if isinstance(exc, json.JSONDecodeError) else None
    with _tbt.override_tool_repair_telemetry(repair_enabled, inherit_none=inherit_none):
        logger.warning("%s", _tbp.format_malformed_tool_block_log(inner, err_pos=err_pos, window_chars=window_chars, redact_margin_chars=redact_margin_chars, redact_fn=lambda s: _tfr.redact_tool_fragment(s).fragment))

class ToolCallParser:
    """Поток текстовых дельт -> content и завершённые вызовы инструментов."""
    _diagnostic_window_chars: int = 120
    _diagnostic_redact_margin_chars: int = 2048
    _json_repair_enabled: bool = False
    _REPAIR_UNSET = object()
    _last_repair_used: Any = _REPAIR_UNSET
    _envelope_hoist_enabled: bool = False
    _envelope_reconstruct_enabled: bool = False
    _envelope_conflict_guard_enabled: bool = True
    _suppressed: bool = False
    _scanner: _tjr.ActiveBlockScanner | None = None
    def configure_json_repair(self, enabled: bool) -> None: self._json_repair_enabled = bool(enabled)
    def flush_recovered_block(self, inner: str, open_tag: str, close_tag: str) -> None: self._finish_active_block(inner, open_tag, close_tag)
    def suppress_tail(self) -> None:
        self._suppressed, self._buf, self._active, self._scanner, self._deferred_chars = True, "", None, None, 0
        self._deferred_parts.clear()

    def __init__(
        self,
        on_content: Callable[[str], None],
        on_tool_call: Callable[[dict[str, Any]], None],
        strict_live: bool = False,
        *,
        tag_pairs: tuple[tuple[str, str], ...] = ((TOOL_CALL_OPEN, TOOL_CALL_CLOSE),),
        parse_blocks: Callable[
            [str], list[dict[str, Any]] | None
        ] = _parse_tool_call_blocks,
        suppress_after_tool: bool = False,
        allowed_tools=None,
        tool_schemas=None,
        invoke_normalization_enabled: bool = True,
        repetition_guard_enabled: bool = True,
        max_repetition_repeats: int = DEFAULT_MAX_REPETITION_REPEATS,
        max_repetition_token_len: int = DEFAULT_MAX_REPETITION_TOKEN_LEN,
    ) -> None:
        self._buf = ""
        self._on_content = on_content
        self._on_tool_call = on_tool_call
        self.strict_live = strict_live
        self._history: list[str] = []
        self._history_chars = 0
        self._line_parts: list[str] = []
        self._quoted_until = 0
        self._tag_pairs = tag_pairs
        self._parse_blocks = parse_blocks
        self._suppress_after_tool = suppress_after_tool
        self._active: tuple[str, str] | None = None
        self._parts: list[str] = []
        self._scan_pos = 0
        self._in_string = False
        self._escaped = False
        self._close_tail = ""
        self._wait_at = 0
        self._deferred_parts: list[str] = []
        self._deferred_chars = 0
        self._fence_state = ("", 0)
        self.tool_calls_count = 0
        self.trailing_chars_after_tool = 0
        self._trailing_started = False
        self._trailing_pending = 0
        self._allowed_tools = (
            {str(name) for name in allowed_tools} if allowed_tools is not None else None
        )
        self._tool_schemas = tool_schemas
        self._invoke_enabled = bool(invoke_normalization_enabled)
        self._guard = (
            RepetitionGuard(
                max_repeats=max_repetition_repeats,
                max_token_len=max_repetition_token_len,
                enabled=True,
            )
            if repetition_guard_enabled
            else None
        )

    @property
    def repetition_detected(self) -> bool:
        """Guard зафиксировал цикл повторений в уже отданном content."""
        return bool(self._guard is not None and self._guard.detected)

    def _check_allowed(self, name: str) -> bool:
        """Whitelist `allowed_tools`: strict — ошибка, иначе вызов отбрасывается."""
        if self._allowed_tools is None or name in self._allowed_tools:
            return True
        if self.strict_live:
            raise LiveParserError(f"unauthorized tool: {name}", error_kind="unauthorized_tool_call")
        return False

    def _emit_invoke_call(self, name: str, arguments: dict) -> None:
        """Invoke-вызов -> плоский `{"id", "name", "arguments"}` в `on_tool_call`."""
        calls: list[dict] = [
            {"id": _new_call_id(), "name": name, "arguments": arguments}
        ]
        if self._tool_schemas is not None:
            calls = []
            for item in sanitize_tool_call(
                {"id": _new_call_id(), "name": name, "arguments": arguments},
                self._tool_schemas,
            ):
                item_name, item_args = _call_name_and_args(item)
                normalized = _normalize_arguments(item_args)
                calls.append(
                    {
                        "id": str(item.get("id") or _new_call_id())
                        if isinstance(item, dict)
                        else _new_call_id(),
                        "name": item_name,
                        "arguments": normalized if normalized is not None else {},
                    }
                )
        for call in calls:
            if call["name"] and self._check_allowed(call["name"]):
                self._remember(_OPAQUE_BLOCK)
                self.tool_calls_count += 1
                self.trailing_chars_after_tool = 0
                self._trailing_started = False
                self._trailing_pending = 0
                self._on_tool_call(call)

    def _fast_plain(self, text: str) -> bool:
        return not self._buf and ("<" not in text or self._quoted_until - self._history_chars >= len(text) or bool(self._fence_state[1] and "\n" not in text))

    def feed(self, text: str) -> None:
        if not text or self._suppressed:
            return
        if self._active is not None:
            self._feed_active(text)
            if self._active is None and not self._suppressed:
                self._drain(final=False)
            return
        if self._wait_at:
            self._deferred_parts.append(text)
            self._deferred_chars += len(text)
            if len(self._buf) + self._deferred_chars < self._wait_at:
                return
            text, self._deferred_chars = "".join(self._deferred_parts), 0
            self._deferred_parts.clear()
        if self._fast_plain(text):
            self._emit(text)
            return
        self._buf += text
        self._drain(final=False)

    def _odd_parse_fn(self, open_tag: str, close_tag: str) -> Callable[[str], object | None]:
        span_re = _tbp.odd_span_regex(open_tag, close_tag)
        return lambda s: None if (close_tag in s and span_re.search(s)) else self._parse_active_inner(s, repair=True)

    def _recover_odd_active_blocks(self) -> None:
        while self._active is not None and self._json_repair_enabled and self._scanner is not None and not self._suppressed:
            open_tag, close_tag = self._active
            recovered = self._scanner.recover_odd_close(self._odd_parse_fn(open_tag, close_tag))
            if recovered is None:
                break
            self._active = self._scanner = None
            self._finish_active_block(recovered[0], open_tag, close_tag)
            if self._suppressed:
                return
            self._buf = recovered[1] + self._buf
            self._drain(final=True)

    def _recover_eof_multi_calls(self, raw: str, open_tag: str, close_tag: str) -> list[dict[str, Any]] | None:
        """All-or-nothing opt-in EOF recovery with strict envelope and schema checks."""
        if not self._json_repair_enabled or not is_eof_multi_recovery_enabled() or self._tool_schemas is None:
            return None
        slices = recover_eof_multi_tool_blocks(
            raw, open_tag, close_tag, enabled=True, tool_names=frozenset(self._tool_schemas),
        )
        if not slices:
            return None
        from core.tool_schema_subset import normalize_tool_schemas, validate_schema_subset

        env_schemas = _envelope_schemas(self._tool_schemas)
        schemas = normalize_tool_schemas(env_schemas)
        if schemas is None:
            return None
        collected: list[dict[str, Any]] = []
        for item in slices:
            verdict = _tce.extract_tool_call_name_strict(item, tool_schemas=env_schemas)
            if verdict.kind is not _tce.EnvelopeKind.STANDARD:
                return None
            parsed = self._parse_active_inner(item, repair=False)
            if not parsed:
                return None
            for call in parsed:
                cname = call.get("name")
                if not isinstance(cname, str) or cname not in schemas:
                    return None
                if not validate_schema_subset(call.get("arguments"), schemas[cname]).valid:
                    return None
            collected.extend(parsed)
        return collected or None

    def finish(self) -> None:
        if self._suppressed:
            return
        if self._deferred_parts:
            self._buf, self._deferred_chars = self._buf + "".join(self._deferred_parts), 0
            self._deferred_parts.clear()
        self._recover_odd_active_blocks()
        if self._suppressed:
            return
        if self._active is not None:
            inner_so_far = self._scanner.unclosed_text() if self._scanner is not None else ""
            open_tag, close_tag = self._active
            recovered = recover_eof_tool_inner(
                open_tag + inner_so_far, open_tag, close_tag,
                enabled=self._json_repair_enabled,
                parse_fn=lambda text: self._parse_active_inner(text, repair=False),
                tool_names=self._tool_schemas,
            )
            if recovered is not None:
                self._finish_active_block(recovered, open_tag, close_tag)
            elif (multi := self._recover_eof_multi_calls(open_tag + inner_so_far, open_tag, close_tag)) is not None:
                self._emit_parsed_calls(multi)
            elif inner_so_far.strip():
                if self.strict_live:
                    raise LiveParserError("unclosed tool_call block", error_kind="unclosed_tool_call")
                self._emit(self._active[0] + inner_so_far)
            self._active = self._scanner = None
        self._drain(final=True)

    def has_open_tool_call(self) -> bool:
        return False if self._suppressed else (self._active is not None or bool(self._buf))

    def _classify_open(self, after: int, final: bool) -> str:
        """`<tool_call>` в буфере: "real" | "quoted" (inline-код markdown) | "wait" (нужен следующий символ)."""
        if self._fence_state[1] or self._history_chars < self._quoted_until:
            return "quoted"
        # После wait следующий полный просмотр только на геометрической границе:
        # незавершённый markdown не пересканируется на каждом 4-байтном чанке.
        if not final and self._wait_at and len(self._buf) < self._wait_at:
            return "wait"
        history = "".join(self._history)
        code_end: list[int] = []
        context = _code_context(
            history + self._buf, len(history), final, code_end=code_end
        )
        if context != "text":
            if context == "wait":
                self._wait_at = max(len(self._buf) * 2, len(self._buf) + 1)
            elif code_end:
                self._quoted_until = self._history_chars + code_end[0] - len(history)
            return "quoted" if context == "code" else "wait"
        tail = self._buf[after : after + 3]
        if not tail:
            return "real" if final else "wait"
        # ```json-обёртка внутри блока — настоящий вызов
        if tail[0] != "`" or tail == "```":
            return "real"
        if not final and tail == "`" * len(tail) and len(tail) < 3:
            return "wait"
        return "quoted"

    def _parse_error(self, message: str) -> LiveParserError:
        return LiveParserError(message)

    def _drain_invoke(self, final: bool, start: int) -> bool:
        """Фасад к ``core.invoke_xml_parser.drain_invoke``."""
        return _drain_invoke_impl(self, final, start)

    def _drain(self, final: bool) -> None:
        while True:
            if len(self._tag_pairs) == 1:
                open_tag, close_tag = self._tag_pairs[0]
                start = self._buf.find(open_tag)
            else:
                candidates = [
                    (self._buf.find(op), op, cl) for op, cl in self._tag_pairs
                ]
                start, open_tag, close_tag = min(
                    (candidate for candidate in candidates if candidate[0] >= 0),
                    default=(-1, "", ""),
                )
            invoke = (
                _INVOKE_CANDIDATE_RE.search(self._buf) if self._invoke_enabled else None
            )
            if invoke is not None and (start == -1 or invoke.start() < start):
                if self._drain_invoke(final, invoke.start()):
                    continue
                return
            if start == -1:
                if final:
                    if (
                        self.strict_live
                        and self._pending_prefix()
                        and not self._tail_in_code()
                    ):
                        raise LiveParserError("unresolved tool_call prefix at finish")
                    self._flush_all()
                    return
                keep = self._pending_prefix()
                if keep:
                    self._emit(self._buf[:-keep])
                    self._buf = self._buf[-keep:]
                else:
                    self._flush_all()
                return
            if start > 0:
                # всё до тега завершено: текст уходит в content и в `_history`
                self._emit(self._buf[:start])
                self._buf = self._buf[start:]
            after = len(open_tag)
            verdict = self._classify_open(after, final)
            if verdict == "quoted":
                self._emit(self._buf[:after])
                self._buf = self._buf[after:]
                self._wait_at = 0
                continue
            if verdict == "wait":
                return
            # Весь markdown до реального тега уже разрешён. Для будущего разбора
            # достаточно типа текущей строки; JSON не добавляет markdown-разметку.
            line = "".join(self._line_parts)
            marker = "# x" if _is_atx_heading(line) else "x"
            self._history[:] = [marker]
            self._line_parts[:] = [marker]
            self._active = (open_tag, close_tag)
            self._scan_pos = 0
            self._in_string = self._escaped = False
            text, self._buf = self._buf[after:], ""
            self._wait_at = 0
            self._feed_active(text)
            if self._active is not None:
                if final:
                    self.finish()
                return

    def _find_close_outside_string(self, start: int) -> int:
        """Позиция `</tool_call>` вне строковых литералов JSON, или -1."""
        return _find_tool_close_outside_string(self._buf, start)

    def _emit_parsed_calls(self, calls: list[dict[str, Any]]) -> None:
        if self._allowed_tools is not None and self.strict_live:
            for call in calls:
                self._check_allowed(str(call.get("name") or ""))
        self._remember(_OPAQUE_BLOCK)
        for call in calls:
            if self._suppressed or not self._check_allowed(str(call.get("name") or "")):
                if self._suppressed:
                    return
                continue
            self.tool_calls_count += 1
            self.trailing_chars_after_tool = self._trailing_pending = 0
            self._trailing_started = False
            self._on_tool_call(call)

    def _parse_active_inner(self, inner: str, repair: bool, *, v2_enabled: bool | None = None) -> list[dict[str, Any]] | None:
        return _parse_tool_call_blocks(inner, self._tool_schemas, json_repair_enabled=repair, envelope_hoist_enabled=self._envelope_hoist_enabled,
            envelope_conflict_guard_enabled=self._envelope_conflict_guard_enabled, envelope_reconstruct_enabled=self._envelope_reconstruct_enabled, v2_enabled=v2_enabled) if self._parse_blocks is _parse_tool_call_blocks else self._parse_blocks(inner)
    def _resolve_active_calls(self, inner: str, open_tag: str, close_tag: str) -> list[dict[str, Any]] | None:
        if self._parse_blocks is not _parse_tool_call_blocks:
            self._last_repair_used = None
            return self._parse_blocks(inner)
        has_span = not (v2_on := _avw.is_tool_contract_v2_enabled()) and self._json_repair_enabled and close_tag in inner and bool(_tbp.odd_span_regex(open_tag, close_tag).search(inner))
        first_repair = self._json_repair_enabled and not has_span
        self._last_repair_used = first_repair and not v2_on
        calls = self._parse_active_inner(inner, repair=first_repair, v2_enabled=v2_on)
        if calls is None and has_span and (split := _tbp.split_merged_odd_block(inner, open_tag, close_tag, self._odd_parse_fn(open_tag, close_tag))) is not None:
            self._last_repair_used = True
            calls, self._buf = self._parse_active_inner(split[0], repair=True, v2_enabled=False), split[1] + self._buf
        return calls
    def _finish_active_block(self, inner: str, open_tag: str, close_tag: str) -> None:
        if not self._suppressed and inner.strip():
            try:
                calls = self._resolve_active_calls(inner, open_tag, close_tag)
            finally:
                repair_used, self._last_repair_used = (self._json_repair_enabled if self._last_repair_used is self._REPAIR_UNSET else self._last_repair_used), self._REPAIR_UNSET
            if calls is not None:
                return self._emit_parsed_calls(calls)
            if self.strict_live:
                _log_malformed_tool_block(inner, self._diagnostic_window_chars, self._diagnostic_redact_margin_chars, repair_enabled=repair_used, inherit_none=False)
                raise LiveParserError("malformed tool_call block", error_kind="malformed_tool_call")
            self._emit(open_tag + inner + close_tag)
    def _feed_active(self, text: str) -> None:
        if self._scanner is None:
            assert self._active is not None
            self._scanner = _tjr.ActiveBlockScanner(*self._active)
        inner, tail = self._scanner.feed(text)
        if inner is not None:
            open_tag, close_tag = self._active or ("", "")
            self._active = self._scanner = None
            self._finish_active_block(inner, open_tag, close_tag)
            if not self._suppressed:
                self._buf += tail

    def _pending_prefix(self) -> int:
        """Длина хвоста — префикса открывающего тега (его нельзя отдать в content)."""
        tags = [open_tag.lower() for open_tag, _ in self._tag_pairs]
        if self._invoke_enabled:
            tags += [
                "<invoke",
                "</invoke",
                "<parameter",
                "</parameter>",
                "<execute",
                "</execute",
                "<command",
                "</command>",
                "<summary",
                "</summary>",
            ]
        best = 0
        buf_low = self._buf.lower()
        for tag in tags:
            if buf_low.endswith(tag):
                best = max(best, len(tag))
                continue
            limit = min(len(tag) - 1, len(buf_low))
            for length in range(limit, 0, -1):
                if buf_low[-length:] == tag[:length]:
                    best = max(best, length)
                    break
        return best

    def _tail_in_code(self) -> bool:
        """Хвост-префикс тега в буфере лежит внутри markdown-кода."""
        if self._fence_state[1]:
            return True
        doc = "".join(self._history) + self._buf
        return _code_context(doc, len(doc) - self._pending_prefix(), True) == "code"

    def _emit(self, text: str) -> None:
        if text:
            self._remember(text)
            if self._guard is not None:
                _, detected = self._guard.feed(text)
                if detected and self.strict_live:
                    raise RepetitionLoopDetected(
                        "upstream_repetition_loop: excessive token repetitions"
                    )
            if self._suppress_after_tool and self.tool_calls_count:
                stripped = text.strip()
                if stripped:
                    leading = len(text) - len(text.lstrip())
                    if self._trailing_started:
                        self.trailing_chars_after_tool += (
                            self._trailing_pending + leading
                        )
                    self.trailing_chars_after_tool += len(stripped)
                    self._trailing_started = True
                    self._trailing_pending = len(text) - len(text.rstrip())
                elif self._trailing_started:
                    self._trailing_pending += len(text)
                return
            self._on_content(text)

    def _remember(self, text: str) -> None:
        """Курсор markdown: завершённые блоки больше не участвуют в поиске."""
        boundary = self._quoted_until - self._history_chars
        if 0 < boundary <= len(text):
            # Закрытый inline-span больше не влияет на следующие теги.
            # Хвост после него обрабатывается отдельно, чтобы не потерять новый opener.
            self._quoted_until = 0
            self._remember(text[:boundary])
            line = "".join(self._line_parts)
            marker = ("# x" if _is_atx_heading(line) else "x") if line else ""
            self._history[:] = [marker] if marker else []
            self._line_parts[:] = [marker] if marker else []
            if boundary < len(text):
                self._remember(text[boundary:])
            return
        self._history_chars += len(text)
        for part in text.splitlines(keepends=True):
            self._history.append(part)
            self._line_parts.append(part)
            if not part.endswith("\n"):
                continue
            line = "".join(self._line_parts).rstrip("\n")
            self._line_parts.clear()
            char, run, rest = _fence_run(line)
            fence_char, fence_len = self._fence_state
            if fence_len:
                if char == fence_char and run >= fence_len and not rest.strip(" \t\r"):
                    self._fence_state = ("", 0)
                self._history.clear()
            elif _is_fence_open(char, run, rest):
                self._fence_state = (char, run)
                self._history.clear()
            elif not line.strip() or _is_atx_heading(line):
                self._history.clear()

    def _flush_all(self) -> None:
        if self._buf:
            text, self._buf = self._buf, ""
            self._emit(text)


# --- Универсальный live reasoning и вложения (ADR 0014 AD-003/AD-005) -----------
# Ядро окружение не читает: эффективные лимиты (env/конфиг) передаёт владелец
# маршрута параметрами; здесь только безопасные значения по умолчанию.
REASONING_TAGS = ("think", "thought", "thinking", "analysis")
DEFAULT_MAX_REASONING_DEPTH = 8
DEFAULT_MAX_IMAGES = 10
DEFAULT_MAX_IMAGE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_TOTAL_IMAGE_BYTES = 20 * 1024 * 1024
# Служебные теги протокола <tool_call>, не имеющие смысла вне настоящего блока.
_ORPHAN_SERVICE_TAGS = (
    TOOL_CALL_CLOSE,
    "<arg_key>",
    "</arg_key>",
    "<arg_value>",
    "</arg_value>",
)
# (MIME, магический префикс, расширение файла) — принимаемые форматы вложений.
# Для GIF/WebP префикс — только ориентир таблицы расширений: точную сигнатуру
# (GIF87a/GIF89a; RIFF+WEBP в [8:12]) проверяет `_sniff_image_mime`.
_IMAGE_FORMATS = (
    ("image/png", b"\x89PNG\r\n\x1a\n", "png"),
    ("image/jpeg", b"\xff\xd8\xff", "jpg"),
    ("image/gif", b"GIF8", "gif"),
    ("image/webp", b"RIFF", "webp"),
)
_SUPPORTED_IMAGE_MIMES = tuple(mime for mime, _magic, _ext in _IMAGE_FORMATS)


class ImageInputError(ValueError):
    """Отказ валидации изображения запроса; `code` — машинный код причины."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _sniff_image_mime(data: bytes) -> str:
    """MIME по магическим байтам ('' — сигнатура неизвестна).

    WebP — составной контейнер RIFF: одного префикса мало, нужен маркер
    `WEBP` в байтах [8:12] (RIFF/WAVE и обрезанные заголовки отклоняются).
    """
    if len(data) >= 8 and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 3 and data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 6 and (data.startswith(b"GIF87a") or data.startswith(b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def extract_data_url_images(
    messages: Any,
    *,
    max_images: int = DEFAULT_MAX_IMAGES,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_IMAGE_BYTES,
) -> list[dict]:
    """Все `image_url`-части истории -> [{"name", "mime", "data"}] в порядке появления.

    Принимаются только data URI с base64 PNG/JPEG/GIF/WebP: строгая проверка кодировки и
    соответствия MIME сигнатуре; URL не скачиваются, `file://` не читается,
    пользовательские пути не используются (имена генерируются: `image_N.<ext>`).
    Любое нарушение — `ImageInputError` до запуска CLI (fail-closed).
    """
    images: list[dict] = []
    total = 0
    if not isinstance(messages, list):
        return images
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for item in msg["content"]:
            if not isinstance(item, dict) or item.get("type") != "image_url":
                continue
            image_url = item.get("image_url")
            url = image_url.get("url") if isinstance(image_url, dict) else None
            if not isinstance(url, str):
                raise ImageInputError("invalid_image_content")
            if not url.startswith("data:"):
                raise ImageInputError("image_url_not_allowed")
            comma = url.find(",")
            if comma == -1:
                raise ImageInputError("invalid_image_content")
            fields = [f.strip().lower() for f in url[5:comma].split(";")]
            mime = fields[0] if fields else ""
            if not mime or "base64" not in fields[1:]:
                raise ImageInputError("invalid_image_content")
            ext = next((e for m, _magic, e in _IMAGE_FORMATS if m == mime), "")
            if not ext:
                raise ImageInputError("unsupported_image_type")
            if len(images) >= max_images:
                raise ImageInputError("too_many_images")
            approx_bytes = (len(url) - comma - 1) * 3 // 4
            if approx_bytes > max_image_bytes:
                raise ImageInputError("image_too_large")
            if total + approx_bytes > max_total_bytes:
                raise ImageInputError("images_too_large")
            payload = url[comma + 1 :]
            if not payload:
                raise ImageInputError("invalid_image_base64")
            try:
                data = base64.b64decode(payload, validate=True)
            except (binascii.Error, ValueError):
                raise ImageInputError("invalid_image_base64") from None
            sniffed = _sniff_image_mime(data)
            if not sniffed:
                raise ImageInputError("unsupported_image_type")
            if sniffed != mime:
                raise ImageInputError("image_type_mismatch")
            if len(data) > max_image_bytes:
                raise ImageInputError("image_too_large")
            total += len(data)
            if total > max_total_bytes:
                raise ImageInputError("images_too_large")
            images.append(
                {"name": f"image_{len(images) + 1}.{ext}", "mime": mime, "data": data}
            )
    return images


def extract_thinking_delta(delta: Any) -> str:
    """Текст нативной дельты размышления (`thinking_delta`) -> строка; иначе ''.

    Транспортные адаптеры переводят свои события в общий словарь дельты; текст
    берётся из `thinking` (форма Claude stream-json) либо `thinking_delta`.
    """
    if not isinstance(delta, dict) or delta.get("type") != "thinking_delta":
        return ""
    value = delta.get("thinking")
    if value is None:
        value = delta.get("thinking_delta")
    return value if isinstance(value, str) else ""


class StreamNormalizer:
    """Единый нормализатор живого потока: content / reasoning / tool_calls (AD-005).

    Первый тег задаёт непрозрачный контекст до закрытия; Markdown-код литерален.
    Нативное thinking обходит парсер. Аккумулятор обновляется перед sink.
    Строгий режим отклоняет повреждённые блоки без утечки служебного XML.
    """

    def __init__(
        self,
        on_content=None,
        on_reasoning=None,
        on_tool_call=None,
        *,
        strict_live: bool = True,
        reasoning_tags=REASONING_TAGS,
        max_reasoning_depth: int = DEFAULT_MAX_REASONING_DEPTH,
        tool_schemas: dict[str, Any] | None = None,
    ):
        sinks = NormalizerSinks(on_content, on_reasoning, on_tool_call)
        self._initialize(sinks, strict_live)
        self._tags = tuple(reasoning_tags)
        self._max_depth = max(int(max_reasoning_depth), 1)
        self._tool_schemas = tool_schemas
        self._apply_mode_spec(DEFAULT_EMULATE_SPEC)

    @classmethod
    def for_mode(
        cls,
        mode_spec: NormalizerModeSpec,
        sinks: NormalizerSinks | None = None,
        *,
        strict_live: bool = True,
        tool_schemas: dict[str, Any] | None = None,
    ) -> "StreamNormalizer":
        """Создаёт нормализатор без промежуточного парсера в режиме OFF."""
        instance = cls.__new__(cls)
        instance._initialize(sinks or NormalizerSinks(), strict_live)
        instance._tool_schemas = tool_schemas
        instance._apply_mode_spec(mode_spec)
        return instance

    def _initialize(self, sinks: NormalizerSinks, strict_live: bool) -> None:
        self._on_content = sinks.on_content or (lambda _text: None)
        self._on_reasoning = sinks.on_reasoning or (lambda _text: None)
        self._on_tool_call = sinks.on_tool_call or (lambda _call: None)
        self.strict_live, self._tags = strict_live, REASONING_TAGS
        self._max_depth = DEFAULT_MAX_REASONING_DEPTH
        self._tool_schemas: dict[str, Any] | None = None
        self._parser: ToolCallParser | None = None
        self._buf, self._tag, self._doc = "", "", ""
        self._state = "text"  # text | reasoning | tool
        self._depth = 0
        self._pending_content: list[str] = []
        self._content_pieces: list[str] = []
        self._reasoning_pieces: list[str] = []
        self._calls: list[dict] = []
        self._post_call_policy = _tpcp.PostCallPolicy()
        self._post_call_state = _tpcp.PostCallState.ACTIVE
        self._on_reopen_bytes: Callable[[int], bool] | None = None
        self._tail_scanner = _tpct.PostCallTailScanner()
        self._tool_buf: _tsb.ToolStreamBuffer | None = None
        self._tail_suppressed = False
        self._invoke_envelopes_enabled = True

    def _apply_mode_spec(self, mode_spec: NormalizerModeSpec) -> None:
        # OFF/FORBID+TEXT: проза с tool-like тегами без fail-closed (REQ-P3-003, AD-010).
        self._toolless_text = mode_spec.mode is not ToolMode.EMULATE and mode_spec.policy is ToollessTagPolicy.TEXT
        active = not self._toolless_text
        self._reject_tools = active and mode_spec.mode is not ToolMode.EMULATE
        # EMULATE+strict_live тоже fail-closed: голый конверт вне <tool_call> — утечка.
        self._reject_envelopes = self._reject_tools or (active and self.strict_live)
        self._live_invoke_envelopes = self._invoke_envelopes_enabled and mode_spec.mode is ToolMode.EMULATE
        if mode_spec.mode is ToolMode.EMULATE:
            self._parser = ToolCallParser(
                self._emit_content,
                self._emit_call,
                strict_live=self.strict_live,
                tool_schemas=self._tool_schemas,
            )
        candidates: list[tuple[str, str, str]] = []
        for tag in self._tags:
            candidates.append((f"<{tag}>", "reasoning_open", tag))
            candidates.append((f"</{tag}>", "orphan", tag))
        if active:
            candidates.append((TOOL_CALL_OPEN, "tool_open", ""))
            candidates.extend((lit, "orphan", "") for lit in _ORPHAN_SERVICE_TAGS)
        self._candidates = candidates

    @property
    def content(self) -> str:
        return "".join(self._content_pieces)

    @property
    def reasoning_content(self) -> str:
        return "".join(self._reasoning_pieces)

    @property
    def tool_calls(self) -> list[dict]:
        return list(self._calls)

    @property
    def post_call_suppressed(self) -> bool:
        return self._post_call_state is _tpcp.PostCallState.POST_CALL_SUPPRESSED

    def configure_post_call_policy(self, policy: _tpcp.PostCallPolicy) -> None:
        self._post_call_policy = policy
        if self._parser is not None:
            self._parser._diagnostic_window_chars = policy.diagnostic_window_chars
            self._parser._diagnostic_redact_margin_chars = policy.diagnostic_redact_margin_chars
            self._parser.configure_json_repair(policy.json_repair_enabled)
            self._parser._envelope_hoist_enabled = policy.envelope_normalization_enabled
            self._parser._envelope_reconstruct_enabled = policy.envelope_reconstruct_enabled
            self._parser._envelope_conflict_guard_enabled = policy.envelope_conflict_guard_enabled

    def configure_reopen_bytes_guard(self, guard: Callable[[int], bool] | None) -> None:
        """Charge reopened bytes and refund the precharged remainder on suppression."""
        self._on_reopen_bytes = guard

    def budgeted_close_prefix(self, text: bytes, budget: int) -> bytes:
        """Let the parser inspect a possible orphan close before charging its tail."""
        if self.post_call_suppressed or not (self._post_call_policy.cutoff_enabled and self._post_call_policy.tail_scan_enabled):
            return b""
        return _tpct.budgeted_close_prefix(self._buf, text, budget, (TOOL_CALL_CLOSE, *(f"</{t}>" for t in self._tags)))

    def configure_invoke_envelopes(self, enabled: bool) -> None:
        """LIVE-INVOKE-001: kill-switch текстовых invoke/execute-конвертов (дефолт включено)."""
        self._invoke_envelopes_enabled = bool(enabled)
        self._live_invoke_envelopes = self._invoke_envelopes_enabled and self._parser is not None

    def suppress_tail(self) -> None:
        self._tail_suppressed, self._buf, self._state, self._tool_buf = True, "", "text", None
        self._pending_content.clear()
        if self._parser is not None:
            self._parser.suppress_tail()

    def has_open_tool_call(self) -> bool:
        """Есть ли незакрытый блок вызова инструмента, рассуждения или удержанный префикс."""
        if self._tail_suppressed:
            return False
        return (
            self._state in ("tool", "reasoning")
            or (self._parser is not None and self._parser.has_open_tool_call())
            or bool(self._partial_prefix_len([lit for lit, _k, _t in self._candidates]))
            or (self._reject_envelopes and rejected_envelope_prefix_len(self._buf) > 0)
        )

    def feed(self, text: str) -> None:
        self.feed_text(text)

    def feed_text(self, text: str) -> None:
        if not text or self._tail_suppressed:
            return
        if self._post_call_state is _tpcp.PostCallState.POST_CALL_SUPPRESSED:
            self._handle_suppressed_text(text)
            return
        if self._state == "tool" and self._tool_buf is not None:
            try:
                if not self._tool_buf.append(text):
                    return
            except ValueError as exc:
                raise LiveParserError(str(exc)) from exc
        else:
            self._buf += text
        self._drain(final=False)

    def feed_thinking(self, text: str) -> None:
        """Нативная дельта размышления транспорта (мимо парсера инструментов)."""
        if text:
            self._emit_reasoning(text)

    def feed_event_delta(self, delta: Any) -> None:
        """Словарь дельты транспорта: `thinking_delta` -> reasoning, `text_delta` -> текст."""
        thinking = extract_thinking_delta(delta)
        if thinking:
            self.feed_thinking(thinking)
        elif isinstance(delta, dict) and delta.get("type") == "text_delta":
            text = delta.get("text")
            if isinstance(text, str):
                self.feed_text(text)

    def finish(self) -> None:
        if self._tail_suppressed:
            return
        if self._post_call_state is _tpcp.PostCallState.POST_CALL_SUPPRESSED:
            if self._tail_scanner.finish().incomplete_at_eof:
                raise LiveParserError("incomplete post-call marker")
            if _tpcp.PostCallFSM.decide(self._post_call_state, _tpcp.PostCallEvent.EOF, self._post_call_ctx()).clean_complete:
                return
        self._drain(final=True)
        if self._tail_suppressed:
            return
        if self._parser is not None:
            self._parser.finish()
        if self._pending_content and not self._tail_suppressed:
            for piece in self._pending_content:
                self._content_pieces.append(piece)
                self._on_content(piece)
            self._pending_content.clear()

    def _emit_content(self, text: str) -> None:
        if not text or self._tail_suppressed:
            return
        if self._parser is None:
            self._content_pieces.append(text)
            self._on_content(text)
            return
        if self._calls:
            if text.strip():
                self._emit_reasoning(text)
            return
        self._pending_content.append(text)

    def _emit_reasoning(self, text: str) -> None:
        if text and not self._tail_suppressed:
            self._reasoning_pieces.append(text)
            self._on_reasoning(text)

    def _emit_call(self, call: dict) -> None:
        if self._tail_suppressed or not str(call.get("name") or "").strip():
            return
        self._calls.append(call)
        if self._pending_content:
            preamble = "".join(self._pending_content)
            self._pending_content.clear()
            if preamble.strip():
                self._emit_reasoning(preamble)
        self._on_tool_call(call)

    def _feed_parser(self, text: str) -> None:
        if text:
            # JSON вызова не участвует в Markdown-контексте последующего текста.
            self._doc += _OPAQUE_BLOCK if self._state == "tool" else text
            if self._parser is None:
                self._emit_content(text)
            else:
                self._parser.feed(text)

    def _partial_prefix_len(self, literals) -> int:
        """Фасад к ``core.stream_tag_prefix.partial_prefix_len``."""
        return partial_prefix_len(self._buf, literals)

    def _drain(self, final: bool) -> None:
        while not self._tail_suppressed:
            if self._state == "reasoning":
                if not self._drain_reasoning(final):
                    return
            elif self._state == "tool":
                if not self._drain_tool(final):
                    return
            elif not self._drain_text(final):
                return

    def _rejected_envelope_candidate(self) -> tuple[int, str] | None:
        """Первый tool-конверт как orphan-кандидат; invoke-нормализуемые — мимо (в парсер)."""
        envelope = find_rejected_envelope(self._buf) if self._reject_envelopes else None
        if envelope is not None and self._live_invoke_envelopes and invoke_normalizable_envelope(envelope[1]):
            return None
        return envelope

    def _drain_text(self, final: bool) -> bool:
        """S_PREFIX_HOLD не считается открытым блоком S_TOOL_GATE."""
        found = ((self._buf.find(item[0]), item) for item in self._candidates)
        found = min((item for item in found if item[0] >= 0), key=lambda item: item[0], default=None)
        envelope = self._rejected_envelope_candidate()
        if envelope is not None and (found is None or envelope[0] <= found[0]):
            found = (envelope[0], (envelope[1], "orphan", ""))
        if found is None:
            if final:
                self._finish_prefix_hold()
            else:
                keep = self._partial_prefix_len([lit for lit, _k, _t in self._candidates])
                if self._reject_envelopes:
                    keep = max(keep, rejected_envelope_prefix_len(self._buf))
                end = len(self._buf) - keep
                self._feed_parser(self._buf[:end])
                self._buf = self._buf[end:]
            return False
        index, candidate = found
        if index:
            self._feed_parser(self._buf[:index])
            self._buf = self._buf[index:]
            return True
        return self._handle_candidate(candidate, final)
    def _tag_telemetry(self) -> str:
        effective_repair = False if _avw.is_tool_contract_v2_enabled() else self._post_call_policy.json_repair_enabled
        return _tbt.format_tool_tag_telemetry_suffix(cutoff_enabled=self._post_call_policy.cutoff_enabled, tail_scan_enabled=self._post_call_policy.tail_scan_enabled, repair_enabled=effective_repair, calls_count=len(self._calls))
    def _finish_prefix_hold(self) -> None:
        if self._reject_tools and has_tool_prefix_candidate(self._buf, self._candidates, self._reject_envelopes):
            if _code_context(self._doc + self._buf, len(self._doc), True) != "code":
                rf = _tfr.redact_tool_fragment(self._buf)
                logger.warning("unresolved_tag_prefix frag=%s sha8=%s %s", rf.fragment, rf.snippet_sha8, self._tag_telemetry())
                raise LiveParserError("unresolved tool/service tag prefix at finish")
        if self._parser is not None:
            self._parser.finish()
        self._doc += self._buf
        self._emit_content(self._buf)
        self._buf = ""
    def _post_call_ctx(self) -> _tpcp.PostCallContext:
        has_open = self._state in ("tool", "reasoning") or (self._parser is not None and self._parser._active is not None)
        return _tpcp.PostCallContext(self._post_call_policy.cutoff_enabled, self.strict_live, self._reject_tools, has_open, len(self._calls), tail_scan_enabled=self._post_call_policy.tail_scan_enabled)

    def _apply_post_call_suppression(self, dec: _tpcp.PostCallDecision) -> None:
        if dec.log_cutoff_once:
            logger.info("post_call_cutoff_suppressed reason=%s", dec.reason or "post_call_orphan_tool_close")
        if dec.clear_tail_buf:
            self._buf = ""
            if self._parser is not None:
                self._parser._buf = ""
    def _handle_suppressed_text(self, text: str) -> None:
        res = self._tail_scanner.feed(text)
        if not res.found:
            return
        dec = _tpcp.PostCallFSM.decide(self._post_call_state, _tpcp.PostCallEvent.TOOL_OPEN, self._post_call_ctx())
        self._post_call_state = dec.next_state
        if dec.raise_parse_error:
            rf = _tfr.redact_tool_fragment(res.reopen_text)
            logger.warning("post_call_tail_tool_open frag=%s sha8=%s %s", rf.fragment, rf.snippet_sha8, self._tag_telemetry())
            raise LiveParserError("unexpected service tag: tool_call")
        if self._on_reopen_bytes is not None and not self._on_reopen_bytes(len(res.reopen_text.encode("utf-8"))):
            return
        self._buf = res.reopen_text
        self._drain(final=False)

    def _handle_orphan_tag(self, literal: str, tag: str) -> bool | None:
        if tag and self._toolless_text and not self.strict_live:
            return None  # OFF+TEXT: одинокий закрывающий тег рассуждения остаётся литералом
        ev = _tpcp.PostCallEvent.ORPHAN_TOOL_CLOSE if literal == TOOL_CALL_CLOSE else (
            _tpcp.PostCallEvent.ORPHAN_REASONING_CLOSE if tag else _tpcp.PostCallEvent.ORPHAN_OTHER_SERVICE_TAG
        )
        dec = _tpcp.PostCallFSM.decide(self._post_call_state, ev, self._post_call_ctx())
        self._post_call_state = dec.next_state
        if dec.raise_parse_error:
            rf = _tfr.redact_tool_fragment(self._buf)
            logger.warning("unexpected_service_tag frag=%s sha8=%s %s", rf.fragment, rf.snippet_sha8, self._tag_telemetry())
            raise LiveParserError(f"unexpected service tag: {literal.strip('<>/')}")
        if dec.drop_silently:
            rem = _tpct.split_orphan_remainder(self._buf, literal)
            self._apply_post_call_suppression(dec)
            if rem:
                if self._on_reopen_bytes is not None:
                    _ = self._on_reopen_bytes(-len(rem.encode("utf-8")))
                self._handle_suppressed_text(rem)
            return False
        if tag and not self._toolless_text and not self._reject_tools:
            self._buf = self._buf[len(literal):]
            return True
        return None

    def _handle_non_code_candidate(self, literal: str, kind: str, tag: str) -> bool | None:
        if kind == "reasoning_open":
            self._state, self._tag, self._depth = "reasoning", tag, 1
            self._buf = self._buf[len(literal) :]
            return True
        if kind == "tool_open":
            if self._reject_tools and not tag:
                rf = _tfr.redact_tool_fragment(self._buf)
                logger.warning("unexpected_service_tag frag=%s sha8=%s %s", rf.fragment, rf.snippet_sha8, self._tag_telemetry())
                raise LiveParserError(f"unexpected service tag: {literal.strip('<>/')}")
            self._state, self._tool_buf = "tool", _tsb.ToolStreamBuffer(TOOL_CALL_OPEN, TOOL_CALL_CLOSE)
            try:
                _ = self._tool_buf.append(self._buf)
            except ValueError as exc:
                raise LiveParserError(str(exc)) from exc
            self._buf = ""
            return True
        return self._handle_orphan_tag(literal, tag) if kind == "orphan" else None

    def _handle_candidate(self, candidate: tuple[str, str, str], final: bool) -> bool:
        literal, kind, tag = candidate
        context = _code_context(self._doc + self._buf, len(self._doc), final)
        if context == "wait":
            return False
        if context != "code":
            handled = self._handle_non_code_candidate(literal, kind, tag)
            if handled is not None:
                return handled
        self._feed_parser(literal)
        self._buf = self._buf[len(literal) :]
        return True

    def _drain_reasoning(self, final: bool) -> bool:
        """Шаг внутри размышления; тело выпускается инкрементально, держится только префикс тега."""
        open_lit, close_lit = f"<{self._tag}>", f"</{self._tag}>"
        idx_open, idx_close = self._buf.find(open_lit), self._buf.find(close_lit)
        found = [i for i in (idx_open, idx_close) if i != -1]
        if not found:
            if final:
                if self.strict_live or not self._toolless_text:
                    raise LiveParserError("unclosed reasoning tag")
                self._emit_reasoning(self._buf)
                self._buf, self._state, self._tag, self._depth = "", "text", "", 0
                return False
            keep = self._partial_prefix_len((open_lit, close_lit))
            if keep:
                self._emit_reasoning(self._buf[:-keep])
                self._buf = self._buf[-keep:]
            else:
                self._emit_reasoning(self._buf)
                self._buf = ""
            return False
        idx = min(found)
        if idx > 0:
            self._emit_reasoning(self._buf[:idx])
            self._buf = self._buf[idx:]
            return True
        if self._buf.startswith(close_lit):
            self._depth -= 1
            self._buf = self._buf[len(close_lit) :]
            if self._depth == 0:
                self._state, self._tag = "text", ""
            return True
        self._depth += 1
        if self._depth > self._max_depth:
            raise LiveParserError("reasoning tags nested too deeply")
        self._buf = self._buf[len(open_lit) :]
        return True

    def _drain_tool(self, final: bool) -> bool:
        """Шаг внутри `<tool_call>`: блок непрозрачен, целиком уходит в ToolCallParser."""
        if (buf := self._tool_buf) is None or (not buf.has_close() and not final):
            return False
        if buf.has_close():
            block, rem = buf.seal()
            self._feed_parser(block)
            if not self._tail_suppressed:
                self._buf, self._state, self._tool_buf = rem, "text", None
            return not self._tail_suppressed
        raw, p = buf.seal_raw(), self._parser
        if self._post_call_policy.json_repair_enabled and p is not None and (rec := _tsb.recover_odd_tool_close_block(raw, TOOL_CALL_OPEN, TOOL_CALL_CLOSE, p._odd_parse_fn(TOOL_CALL_OPEN, TOOL_CALL_CLOSE))) is not None:
            self._buf, self._state, self._tool_buf = rec[1], "text", None
            self._doc += _OPAQUE_BLOCK
            p.flush_recovered_block(rec[0], TOOL_CALL_OPEN, TOOL_CALL_CLOSE)
            return not self._tail_suppressed
        recovered = recover_eof_tool_inner(
            raw, TOOL_CALL_OPEN, TOOL_CALL_CLOSE,
            enabled=self._post_call_policy.json_repair_enabled and p is not None,
            parse_fn=lambda text: p._parse_active_inner(text, repair=False) if p is not None else None,
            tool_names=p._tool_schemas if p is not None else None,
        )
        if recovered is not None and p is not None:
            self._buf, self._state, self._tool_buf = "", "text", None
            self._doc += _OPAQUE_BLOCK
            p.flush_recovered_block(recovered, TOOL_CALL_OPEN, TOOL_CALL_CLOSE)
            return not self._tail_suppressed
        if p is not None and (multi := p._recover_eof_multi_calls(raw, TOOL_CALL_OPEN, TOOL_CALL_CLOSE)) is not None:
            self._buf, self._state, self._tool_buf = "", "text", None
            self._doc += _OPAQUE_BLOCK
            p._emit_parsed_calls(multi)
            return not self._tail_suppressed
        if self.strict_live:
            self._post_call_state = _tpcp.PostCallFSM.decide(self._post_call_state, _tpcp.PostCallEvent.UNCLOSED_AT_EOF, self._post_call_ctx()).next_state
            rf = _tfr.redact_tool_fragment(raw)
            logger.warning("unclosed_tool_call frag=%s sha8=%s %s", rf.fragment, rf.snippet_sha8, self._tag_telemetry())
            raise LiveParserError("unclosed tool_call block", error_kind="unclosed_tool_call")
        self._feed_parser(raw)
        self._buf, self._state, self._tool_buf = "", "text", None
        return False


# Умолчания `parallel`; конфигурацию лимитов передаёт владелец маршрута (BND-001).
DEFAULT_MAX_PARALLEL_CALLS = 64
# Семантические payload-поля: пустая строка там может быть осмысленной нагрузкой.
PAYLOAD_FIELDS = frozenset({"prompt", "content", "command"})


def _new_call_id() -> str:
    return "call_" + uuid.uuid4().hex[:24]


def _make_call(template: Any, index: int, name: str, arguments: str) -> Any:
    """Новый вызов того же типа, что `template`, со свежим id `call_<hex>`."""
    if isinstance(template, ToolCall):
        return ToolCall(index, _new_call_id(), ToolFunction(name, arguments))
    call: dict[str, Any] = {
        "id": _new_call_id(),
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }
    if "index" in template:
        call["index"] = index
    return call


def _with_index(tool_call: Any, index: int) -> Any:
    if isinstance(tool_call, ToolCall):
        return replace(tool_call, index=index)
    return dict(tool_call, index=index) if "index" in tool_call else tool_call


def build_tool_schemas(tools: Any) -> dict[str, Any]:
    """`request.tools` (OpenAI) -> {имя: описание инструмента} для санитизации; чужие формы пропускаются."""
    schemas: dict[str, Any] = {}
    for tool in tools if isinstance(tools, list) else ():
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if isinstance(name, str) and name:
            schemas[name] = tool
    return schemas


def _parameters_schema(
    tool_name: str, tool_schemas: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Объект `parameters` схемы инструмента; None — схемы для имени нет."""
    from core.tool_call_schema_policy import resolve_parameters_schema

    return resolve_parameters_schema(tool_name, tool_schemas)


def _is_blank(value: Any) -> bool:
    return isinstance(value, str) and value.strip() == ""


def _is_string_property(prop: Any) -> bool:
    """Явно строковое свойство: `type == "string"` либо `"string"` в массиве `type`.

    Составные схемы, `$ref` и `enum` без явного строкового `type` — неразрешимы (fail-conservative).
    """
    if not isinstance(prop, dict) or any(
        key in prop for key in ("$ref", "anyOf", "oneOf", "allOf", "if", "then", "else")
    ):
        return False
    declared = prop.get("type")
    if isinstance(declared, list):
        return "string" in declared
    return declared == "string"


def _allows_blank(prop: dict) -> bool:
    """`const`/`enum` явно допускают пустую либо пробельную строку."""
    if "const" in prop and _is_blank(prop["const"]):
        return True
    enum = prop.get("enum")
    return isinstance(enum, list) and any(_is_blank(item) for item in enum)


def _is_protected(key: str, params: dict | None) -> bool:
    """Пустое значение нельзя считать отсутствием ключа (required, enum/const допускают '')."""
    if params is None:
        return False
    required = params.get("required")
    if isinstance(required, list) and key in required:
        return True
    properties = params.get("properties")
    prop = properties.get(key) if isinstance(properties, dict) else None
    return isinstance(prop, dict) and _allows_blank(prop)


def _is_removable_by_schema(key: str, params: dict | None) -> bool:
    """Пустое опциональное строковое поле, объявленное в `properties` схемы."""
    if params is None or key in PAYLOAD_FIELDS or _is_protected(key, params):
        return False
    properties = params.get("properties")
    return isinstance(properties, dict) and _is_string_property(properties.get(key))


def _sanitize_arguments_dict(args: dict, params: dict | None) -> dict:
    """Очистка пустых строк в аргументах; исходный словарь не меняется."""
    cleaned = dict(args)
    for key in list(cleaned):
        value = cleaned[key]
        if not _is_blank(value):
            continue
        if _is_removable_by_schema(key, params):
            del cleaned[key]
    return cleaned


@dataclass(frozen=True, slots=True)
class _SanitizeCfg:
    schemas: dict[str, Any] | None
    max_depth: int
    synth: bool


def _sanitize_arguments(
    name: str,
    arguments: Any,
    tool_schemas: dict | None,
    *,
    synthesize_required_description: bool = False,
) -> Any:
    """arguments (JSON-строка либо dict) -> очищенное представление."""
    parsed = _normalize_arguments(arguments)
    if parsed is None:
        return arguments
    cleaned = _sanitize_arguments_dict(parsed, _parameters_schema(name, tool_schemas))
    clean_name = name.strip()
    if clean_name.casefold() in ("bash", "pwsh"):
        _strip_undeclared_bash_metadata(
            cleaned,
            tool_schemas,
            clean_name,
            synthesize_required_description=synthesize_required_description,
        )
    if cleaned == parsed:
        return arguments
    return cleaned if isinstance(arguments, dict) else json.dumps(cleaned, ensure_ascii=False)


def _unpack_parallel(tool_call: Any, arguments: Any, limit: int) -> list[Any] | None:
    """Вложенные вызовы `parallel` как вызовы верхнего уровня; None — распаковать нечего.

    Не более `limit` детей: превышение прекращает распаковку, накопленное сохраняется.
    """
    items = _parallel_items(arguments)
    if items is None:
        return None
    calls: list[Any] = []
    for item in items:
        if len(calls) >= limit:
            break
        if not isinstance(item, dict):
            continue
        name = _subcall_name(item)
        if not name:
            continue
        sub_args = next((item[k] for k in _SUBCALL_ARGS_KEYS if k in item), None)
        if isinstance(sub_args, str):
            serialized = sub_args
        else:
            serialized = json.dumps(
                sub_args if sub_args is not None else {}, ensure_ascii=False
            )
        calls.append(_make_call(tool_call, len(calls), name, serialized))
    return calls or None


def _sanitize_call(
    tool_call: Any, cfg: _SanitizeCfg, depth: int, budget: list[int]
) -> list[Any]:
    """`budget[0]` — сколько вызовов ещё можно опубликовать из текущего верхнего вызова."""
    name, arguments = _call_name_and_args(tool_call)
    if not name or not str(name).strip():
        return []
    if name.rsplit(".", 1)[-1] == _PARALLEL_NAME and depth < cfg.max_depth:
        unpacked = _unpack_parallel(tool_call, arguments, max(budget[0], 0))
        if unpacked is not None:
            results: list[Any] = []
            for sub in unpacked:
                if budget[0] <= 0:
                    break
                results.extend(_sanitize_call(sub, cfg, depth + 1, budget))
            return results
    budget[0] -= 1
    cleaned = _sanitize_arguments(
        name, arguments, cfg.schemas, synthesize_required_description=cfg.synth
    )
    return [tool_call if cleaned is arguments else _with_arguments(tool_call, cleaned)]


def sanitize_tool_call(
    tool_call: ToolCall | dict,
    tool_schemas: dict[str, Any] | None = None,
    *,
    max_parallel_calls: int = DEFAULT_MAX_PARALLEL_CALLS,
    max_parallel_depth: int = DEFAULT_MAX_PARALLEL_DEPTH,
    synthesize_required_description: bool = False,
) -> list[Any]:
    """Один вызов -> список вызовов того же типа (ToolCall либо dict) с чистыми аргументами."""
    cfg = _SanitizeCfg(tool_schemas, max_parallel_depth, synthesize_required_description)
    return _sanitize_call(tool_call, cfg, 0, [max(int(max_parallel_calls), 1)])


def sanitize_tool_calls_list(
    tool_calls: list[Any],
    tool_schemas: dict[str, Any] | None = None,
    *,
    max_parallel_calls: int = DEFAULT_MAX_PARALLEL_CALLS,
    max_parallel_depth: int = DEFAULT_MAX_PARALLEL_DEPTH,
    synthesize_required_description: bool = False,
) -> list[Any]:
    """Санитизация списка вызовов в плоский список; `index` перенумеровывается подряд."""
    flat = [
        result
        for tool_call in tool_calls
        for result in sanitize_tool_call(
            tool_call,
            tool_schemas,
            max_parallel_calls=max_parallel_calls,
            max_parallel_depth=max_parallel_depth,
            synthesize_required_description=synthesize_required_description,
        )
    ]
    return [_with_index(call, index) for index, call in enumerate(flat)]


def finalize_turn(
    raw: TurnResult,
    emulate_tools: bool,
    sanitize: bool = False,
    *,
    tool_schemas: dict[str, Any] | None = None,
    max_parallel_calls: int = DEFAULT_MAX_PARALLEL_CALLS,
    max_parallel_depth: int = DEFAULT_MAX_PARALLEL_DEPTH,
    allowed_tools=None,
    invoke_normalization_enabled: bool = True,
    repetition_guard_enabled: bool = True,
    max_repetition_repeats: int = DEFAULT_MAX_REPETITION_REPEATS,
    max_repetition_token_len: int = DEFAULT_MAX_REPETITION_TOKEN_LEN,
) -> TurnResult:
    """Сырой итог адаптера -> `out` фасада с буфером `events` (content/reasoning/tool_call).

    Готовый `out` (в нём уже есть `events`, как у потокового пути, где разбор идёт по потоку)
    возвращается без изменений. Для остальных: размышления идут мимо парсера, текст — через
    `ToolCallParser` при `emulate_tools`, вызовы получают `call_<hex>` как в потоковом пути.
    При `sanitize` каждый вызов проходит `sanitize_tool_call` (в т.ч. распаковка `parallel`).
    """
    if raw.events is not None:
        return raw
    events: list[TurnEvent] = []
    tool_calls: list[ToolCall] = []
    pieces: list[str] = []
    reasoning = raw.reasoning
    if reasoning:
        events.append(TurnEvent("reasoning", reasoning))

    def add_content(text: str) -> None:
        if text:
            pieces.append(text)
            events.append(TurnEvent("content", text))

    def add_call(call: dict) -> None:
        entry = ToolCall(
            index=len(tool_calls),
            id=_new_call_id(),
            function=ToolFunction(
                call["name"], json.dumps(call["arguments"], ensure_ascii=False)
            ),
        )
        for item in (
            sanitize_tool_call(
                entry,
                tool_schemas,
                max_parallel_calls=max_parallel_calls,
                max_parallel_depth=max_parallel_depth,
            )
            if sanitize
            else [entry]
        ):
            item = replace(item, index=len(tool_calls))
            tool_calls.append(item)
            events.append(TurnEvent("tool_call", item))

    text = raw.text
    if emulate_tools:
        parser = ToolCallParser(
            add_content,
            add_call,
            allowed_tools=allowed_tools,
            tool_schemas=tool_schemas if sanitize else None,
            invoke_normalization_enabled=invoke_normalization_enabled,
            repetition_guard_enabled=repetition_guard_enabled,
            max_repetition_repeats=max_repetition_repeats,
            max_repetition_token_len=max_repetition_token_len,
        )
        parser.feed(text)
        parser.finish()
    else:
        add_content(text)
    return replace(raw, text="".join(pieces), tool_calls=tuple(tool_calls), events=tuple(events))
