"""Чистая проверка и канонизация разметки вызовов инструментов."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from math import inf, isfinite
from os import environ
from typing import cast

from core.passthrough_tool_limits_policy import HARD_TOOL_CALLS_CEILING, SAFE_ACCUMULATOR_FLOOR
from core.runtime_env import bounded_int, env_bool, flag_enabled
from core.tool_json_repair_policy import DEFAULT_TOOL_JSON_REPAIR_POLICY
from core.tool_stream_buffer import DEFAULT_CLOSE_TAG, DEFAULT_MAX_TOOL_BUFFER_BYTES, DEFAULT_OPEN_TAG
from core.transport_failure_contracts import ParsedToolCall

CONTRACT_VERSION = "tool_call/v2"
TOOL_CONTRACT_V2_FLAG = "BRIDGE_TOOL_CONTRACT_V2_ENABLED"
DEFAULT_MAX_FRAME_BYTES = DEFAULT_MAX_TOOL_BUFFER_BYTES
DEFAULT_MAX_DEPTH = DEFAULT_TOOL_JSON_REPAIR_POLICY.max_nesting_depth
DEFAULT_MAX_KEYS = HARD_TOOL_CALLS_CEILING
DEFAULT_MAX_CALLS = SAFE_ACCUMULATOR_FLOOR
OPEN_TAG = DEFAULT_OPEN_TAG
CLOSE_TAG = DEFAULT_CLOSE_TAG

_ENV_PREFIX = "BRIDGE_TOOL_CONTRACT_V2_"
_ENVELOPE_KEYS = frozenset({"name", "arguments", "id"})
_NON_WHITESPACE = re.compile(r"\S")
_JSON_MARKS = re.compile(r'["{}\[\]]')
_STRING_MARKS = re.compile(r'["\\]')
_PATH_NAME = re.compile(r"[/\\]|^\.\.?$")
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")
_WIRE_MARKS = re.compile(f'"|{re.escape(OPEN_TAG)}|{re.escape(CLOSE_TAG)}')

class ContractVerdict(StrEnum):
    ACCEPT = "ACCEPT"
    REJECT = "REJECT"

class ToolContractCode(StrEnum):
    OK = "OK"
    TOOL_PAYLOAD_TOO_LARGE = "TOOL_PAYLOAD_TOO_LARGE"
    DUPLICATE_KEY = "DUPLICATE_KEY"
    TRAILING_AFTER_JSON = "TRAILING_AFTER_JSON"
    INVALID_ESCAPE = "INVALID_ESCAPE"
    UNCLOSED_OR_WRONG_ENVELOPE = "UNCLOSED_OR_WRONG_ENVELOPE"
    DEPTH_LIMIT_EXCEEDED = "DEPTH_LIMIT_EXCEEDED"
    KEYS_LIMIT_EXCEEDED = "KEYS_LIMIT_EXCEEDED"
    OTHER_SYNTAX = "OTHER_SYNTAX"
    INVALID_UTF8 = "INVALID_UTF8"

@dataclass(frozen=True, slots=True)
class ToolContractV2Config:
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
    max_depth: int = DEFAULT_MAX_DEPTH
    max_keys: int = DEFAULT_MAX_KEYS
    max_calls: int = DEFAULT_MAX_CALLS
    conflict_guard_enabled: bool = True

    def __post_init__(self) -> None:
        for value in (self.max_frame_bytes, self.max_depth, self.max_keys, self.max_calls):
            if type(value) is not int or value <= 0:
                raise ValueError("Лимиты должны быть положительными целыми числами")
        if type(self.conflict_guard_enabled) is not bool:
            raise ValueError("conflict_guard_enabled должен быть логическим значением")

@dataclass(frozen=True, slots=True)
class ToolContractResult:
    verdict: ContractVerdict
    code: ToolContractCode
    detail_class: str
    calls: tuple[ParsedToolCall, ...] = ()
    reason: str = ""
    contract_version: str = CONTRACT_VERSION
    retryable: bool = False
    terminal: bool = True
    byte_length: int = 0

    @property
    def ok(self) -> bool:
        return self.verdict is ContractVerdict.ACCEPT and self.code is ToolContractCode.OK

    @property
    def tool_dispatch_allowed(self) -> bool:
        return self.ok and bool(self.calls)

def is_tool_contract_v2_enabled() -> bool:
    return flag_enabled(TOOL_CONTRACT_V2_FLAG)

def read_tool_contract_v2_config(env: Mapping[str, str] | None = None) -> ToolContractV2Config:
    source = environ if env is None else env
    return ToolContractV2Config(
        max_frame_bytes=bounded_int(source, _ENV_PREFIX + "MAX_FRAME_BYTES", DEFAULT_MAX_FRAME_BYTES, 1, inf),
        max_depth=bounded_int(source, _ENV_PREFIX + "MAX_DEPTH", DEFAULT_MAX_DEPTH, 1, inf),
        max_keys=bounded_int(source, _ENV_PREFIX + "MAX_KEYS", DEFAULT_MAX_KEYS, 1, inf),
        max_calls=bounded_int(source, _ENV_PREFIX + "MAX_CALLS", DEFAULT_MAX_CALLS, 1, inf),
        conflict_guard_enabled=env_bool(source, (_ENV_PREFIX + "CONFLICT_GUARD_ENABLED",), True),
    )

def reject_result(code: ToolContractCode, detail_class: str, reason: str = "", *, byte_length: int = 0) -> ToolContractResult:
    return ToolContractResult(ContractVerdict.REJECT, code, detail_class, reason=reason, byte_length=byte_length)

def accept_result(calls: tuple[ParsedToolCall, ...], *, byte_length: int = 0) -> ToolContractResult:
    return ToolContractResult(ContractVerdict.ACCEPT, ToolContractCode.OK, "ok", calls, byte_length=byte_length)

class _InvalidBlock(ValueError):
    def __init__(self, code: ToolContractCode, detail_class: str = "") -> None:
        self.code: ToolContractCode = code
        self.detail_class: str = detail_class or code.value.lower()
        super().__init__(self.detail_class)

def _checked_text(raw: str | bytes, limit: int) -> tuple[str, int] | ToolContractResult:
    size = 0
    try:
        size = len(raw) if isinstance(raw, bytes) or raw.isascii() else len(raw.encode("utf-8"))
        if size > limit:
            return reject_result(ToolContractCode.TOOL_PAYLOAD_TOO_LARGE, "payload_too_large", byte_length=size)
        return (raw.decode("utf-8") if isinstance(raw, bytes) else raw), size
    except UnicodeError:
        return reject_result(ToolContractCode.INVALID_UTF8, "invalid_utf8", byte_length=size)

def _string_end(text: str, start: int) -> int:
    quote = text.find('"', start)
    if quote < 0:
        return -1
    escape = text.find("\\", start, quote)
    if escape < 0:
        return quote + 1
    while (mark := _STRING_MARKS.search(text, escape + 2)) is not None:
        if mark[0] == '"':
            return mark.end()
        escape = mark.start()
    return -1

def find_close_outside_string_v2(text: str, start: int = 0) -> tuple[int, str]:
    """Ищет границу уже открытого блока, начиная с его тела."""
    while (mark := _WIRE_MARKS.search(text, start)) is not None:
        if mark[0] == CLOSE_TAG:
            return mark.start(), "found"
        if mark[0] == OPEN_TAG:
            return -1, "unexpected_open"
        start = _string_end(text, mark.end())
        if start < 0:
            break
    return -1, "wait"

def _scan_depth(text: str, limit: int) -> bool:
    depth = pos = 0
    while (mark := _JSON_MARKS.search(text, pos)) is not None:
        char, pos = mark[0], mark.end()
        if char == '"':
            pos = _string_end(text, pos)
            if pos < 0:
                return True
        elif char in "{[":
            depth += 1
            if depth > limit:
                raise _InvalidBlock(ToolContractCode.DEPTH_LIMIT_EXCEEDED)
        else:
            depth -= 1
            if depth == 0:
                return False
    return depth > 0

def _object_from_pairs(pairs: list[tuple[str, object]], limit: int, budget: list[int]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _InvalidBlock(ToolContractCode.DUPLICATE_KEY)
    budget[0] += len(pairs)
    if budget[0] > limit:
        raise _InvalidBlock(ToolContractCode.KEYS_LIMIT_EXCEEDED)
    return result

def _finite_float(raw: str) -> float:
    value = float(raw)
    if not isfinite(value):
        raise _InvalidBlock(ToolContractCode.OTHER_SYNTAX)
    return value

def _json_failure(message: str, unclosed: bool) -> _InvalidBlock:
    if message.startswith("Invalid \\"):
        return _InvalidBlock(ToolContractCode.INVALID_ESCAPE)
    if message == "Extra data":
        return _InvalidBlock(ToolContractCode.TRAILING_AFTER_JSON)
    if not message.startswith("Invalid control character") and (unclosed or message.startswith("Unterminated")):
        return _InvalidBlock(ToolContractCode.UNCLOSED_OR_WRONG_ENVELOPE, "unclosed")
    return _InvalidBlock(ToolContractCode.OTHER_SYNTAX)

def _decode(text: str, config: ToolContractV2Config, base_depth: int, budget: list[int]) -> object:
    body = text.lstrip(" \t\r\n")
    unclosed = body.startswith(("{", "[")) and _scan_depth(body, config.max_depth - base_depth)
    decoder = json.JSONDecoder(
        strict=True, object_pairs_hook=partial(_object_from_pairs, limit=config.max_keys, budget=budget),
        parse_constant=_finite_float, parse_float=_finite_float,
    )
    try:
        value = cast(object, decoder.decode(body))
    except json.JSONDecodeError as exc:
        raise _json_failure(exc.msg, unclosed) from None
    if _SURROGATE_ESCAPE.search(body):
        _ = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return value

def _check_envelope(raw: object, config: ToolContractV2Config, depth: int, budget: list[int]) -> ParsedToolCall:
    wrong = _InvalidBlock(ToolContractCode.UNCLOSED_OR_WRONG_ENVELOPE, "wrong_envelope_other")
    if not isinstance(raw, dict):
        raise wrong
    obj = cast(dict[str, object], raw)
    name, call_id = obj.get("name"), obj.get("id", "")
    if obj.keys() - _ENVELOPE_KEYS or not isinstance(name, str) or not isinstance(call_id, str):
        raise wrong
    name = name.strip()
    if not name or _PATH_NAME.search(name):
        raise wrong
    raw_args = obj.get("arguments", {})
    if isinstance(raw_args, str):
        raw_args = _decode(raw_args, config, depth + 1, budget)
    if not isinstance(raw_args, dict):
        raise wrong
    args = cast(dict[str, object], raw_args)
    if _has_name_conflict(args, name, config):
        raise wrong
    arguments = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return ParsedToolCall(call_id, name, arguments)

def _has_name_conflict(args: dict[str, object], name: str, config: ToolContractV2Config) -> bool:
    if not config.conflict_guard_enabled or "name" not in args:
        return False
    candidate = args["name"]
    return not isinstance(candidate, str) or candidate.strip() != name

def parse_tool_block_v2(
    raw_body: str | bytes, config: ToolContractV2Config | None = None, *,
    base_depth: int = 0, key_budget: list[int] | None = None,
) -> ToolContractResult:
    """Разбирает тело блока. В key_budget[0] хранится число учтённых ключей."""
    config = config or ToolContractV2Config()
    frame = _checked_text(raw_body, config.max_frame_bytes)
    if isinstance(frame, ToolContractResult):
        return frame
    body, size = frame
    budget = [0 if key_budget is None else key_budget[0]]
    try:
        raw = _decode(body, config, base_depth, budget)
        call = _check_envelope(raw, config, base_depth, budget)
    except _InvalidBlock as exc:
        return reject_result(exc.code, exc.detail_class, byte_length=size)
    except RecursionError:
        return reject_result(ToolContractCode.DEPTH_LIMIT_EXCEEDED, "depth_limit_exceeded", byte_length=size)
    except UnicodeError:
        return reject_result(ToolContractCode.INVALID_UTF8, "invalid_utf8", byte_length=size)
    except ValueError:
        return reject_result(ToolContractCode.OTHER_SYNTAX, "other_syntax", byte_length=size)
    if key_budget is not None:
        key_budget[0] = budget[0]
    return accept_result((call,), byte_length=size)

def _outside_frame(text: str, pos: int, after_block: bool, size: int) -> ToolContractResult:
    code = ToolContractCode.UNCLOSED_OR_WRONG_ENVELOPE
    if after_block:
        if text.startswith(CLOSE_TAG, pos):
            return reject_result(code, "unexpected_service_tag", byte_length=size)
        return reject_result(ToolContractCode.TRAILING_AFTER_JSON, "trailing_after_json", byte_length=size)
    end = text.find(OPEN_TAG, pos)
    end = len(text) if end < 0 else end
    if text.find(CLOSE_TAG, pos, end) >= 0 or text.find(OPEN_TAG[:-1], pos, end) >= 0:
        return reject_result(code, "unexpected_service_tag", byte_length=size)
    return reject_result(code, "wrong_envelope_other", byte_length=size)

def parse_tool_calls_v2(raw_payload: str | bytes, config: ToolContractV2Config | None = None) -> ToolContractResult:
    config = config or ToolContractV2Config()
    frame = _checked_text(raw_payload, config.max_frame_bytes)
    if isinstance(frame, ToolContractResult):
        return frame
    text, size = frame
    match = _NON_WHITESPACE.search(text)
    if match is None:
        return reject_result(ToolContractCode.UNCLOSED_OR_WRONG_ENVELOPE, "unclosed", byte_length=size)
    calls: list[ParsedToolCall] = []
    budget = [0]
    while match is not None:
        pos = match.start()
        if not text.startswith(OPEN_TAG, pos):
            return _outside_frame(text, pos, bool(calls), size)
        if len(calls) >= config.max_calls:
            return reject_result(ToolContractCode.KEYS_LIMIT_EXCEEDED, "calls_limit_exceeded", byte_length=size)
        start = pos + len(OPEN_TAG)
        end, status = find_close_outside_string_v2(text, start)
        if status != "found":
            detail = "unexpected_service_tag" if status == "unexpected_open" else "unclosed"
            return reject_result(ToolContractCode.UNCLOSED_OR_WRONG_ENVELOPE, detail, byte_length=size)
        block = parse_tool_block_v2(text[start:end], config, key_budget=budget)
        if not block.ok:
            return replace(block, byte_length=size)
        calls.extend(block.calls)
        match = _NON_WHITESPACE.search(text, end + len(CLOSE_TAG))
    return accept_result(tuple(calls), byte_length=size)
