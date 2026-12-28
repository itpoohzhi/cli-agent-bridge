"""Strict tool-call frames with shared byte, depth and key limits."""
from __future__ import annotations

import re
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import islice
from math import inf, isfinite
from os import environ, path
from typing import cast

from core.passthrough_tool_limits_policy import HARD_TOOL_CALLS_CEILING, SAFE_ACCUMULATOR_FLOOR
from core.runtime_env import bounded_int, env_bool, flag_enabled
from core.tool_json_repair_policy import DEFAULT_TOOL_JSON_REPAIR_POLICY
from core.tool_stream_buffer import DEFAULT_CLOSE_TAG, DEFAULT_MAX_TOOL_BUFFER_BYTES, DEFAULT_OPEN_TAG
from core.transport_failure_contracts import ParsedToolCall

CONTRACT_VERSION, TOOL_CONTRACT_V2_FLAG = "tool_call/v2", "BRIDGE_TOOL_CONTRACT_V2_ENABLED"
DEFAULT_MAX_FRAME_BYTES = DEFAULT_MAX_TOOL_BUFFER_BYTES
DEFAULT_MAX_DEPTH = DEFAULT_TOOL_JSON_REPAIR_POLICY.max_nesting_depth
MAX_SUPPORTED_DEPTH = min(256, max(DEFAULT_MAX_DEPTH, sys.getrecursionlimit() // 4))
DEFAULT_MAX_KEYS, DEFAULT_MAX_CALLS = HARD_TOOL_CALLS_CEILING, SAFE_ACCUMULATOR_FLOOR
OPEN_TAG, CLOSE_TAG = DEFAULT_OPEN_TAG, DEFAULT_CLOSE_TAG
JSON_WHITESPACE, NON_JSON_WS = " \t\r\n", re.compile(r"[^ \t\r\n]")
_SPECIAL, _IN_STR, _OUT_STR = re.compile(r'["\\\x00-\x1f]'), re.compile(r'["\\]'), re.compile(r'["<]')
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_ESC = dict(zip('"\\/bfnrt', '"\\/\b\f\n\r\t', strict=True))
_QUOTE = {v: "\\" + k for k, v in _ESC.items() if k != "/"}
ContractVerdict = StrEnum("ContractVerdict", {"ACCEPT": "ACCEPT", "REJECT": "REJECT"})
ToolContractCode = StrEnum("ToolContractCode", {
    "OK": "OK", "TOOL_PAYLOAD_TOO_LARGE": "TOOL_PAYLOAD_TOO_LARGE", "DUPLICATE_KEY": "DUPLICATE_KEY",
    "TRAILING_AFTER_JSON": "TRAILING_AFTER_JSON", "INVALID_ESCAPE": "INVALID_ESCAPE", "OTHER_SYNTAX": "OTHER_SYNTAX",
    "INVALID_UTF8": "INVALID_UTF8", "UNCLOSED_OR_WRONG_ENVELOPE": "UNCLOSED_OR_WRONG_ENVELOPE",
    "DEPTH_LIMIT_EXCEEDED": "DEPTH_LIMIT_EXCEEDED", "KEYS_LIMIT_EXCEEDED": "KEYS_LIMIT_EXCEEDED"})
ToolContractDetail = StrEnum("ToolContractDetail", (
    "OK PAYLOAD_TOO_LARGE DUPLICATE_KEY TRAILING_AFTER_JSON INVALID_ESCAPE UNCLOSED WRONG_ENVELOPE_OTHER "
    "UNEXPECTED_SERVICE_TAG DEPTH_LIMIT_EXCEEDED KEYS_LIMIT_EXCEEDED CALLS_LIMIT_EXCEEDED OTHER_SYNTAX INVALID_UTF8"))
TagScanStatus = StrEnum("TagScanStatus", "FOUND UNEXPECTED_OPEN WAIT")
_D, _C = ToolContractDetail, ToolContractCode
def is_tool_contract_v2_enabled() -> bool: return flag_enabled(TOOL_CONTRACT_V2_FLAG)
@dataclass(frozen=True, slots=True)
class ToolContractV2Config:
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
    max_depth: int = DEFAULT_MAX_DEPTH
    max_keys: int = DEFAULT_MAX_KEYS
    max_calls: int = DEFAULT_MAX_CALLS
    conflict_guard_enabled: bool = False
    def __post_init__(self) -> None:
        limits = (self.max_frame_bytes, self.max_depth, self.max_keys, self.max_calls)
        _require(all(not isinstance(n, bool) and isinstance(n, int) and n >= 1 for n in limits))
        _require(self.max_depth <= MAX_SUPPORTED_DEPTH, _D.DEPTH_LIMIT_EXCEEDED)
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ToolContractV2Config:
        src = environ if env is None else env
        def limit(key: str, default: int) -> int:
            return bounded_int(src, f"BRIDGE_TOOL_CONTRACT_V2_MAX_{key}", default, 1,
                               MAX_SUPPORTED_DEPTH if key == "DEPTH" else inf)
        return cls(limit("FRAME_BYTES", DEFAULT_MAX_FRAME_BYTES), limit("DEPTH", DEFAULT_MAX_DEPTH),
                   limit("KEYS", DEFAULT_MAX_KEYS), limit("CALLS", DEFAULT_MAX_CALLS),
                   env_bool(src, ("BRIDGE_TOOL_CONTRACT_V2_CONFLICT_GUARD_ENABLED",), False))
read_tool_contract_v2_config = ToolContractV2Config.from_env
@dataclass(frozen=True, slots=True)
class ToolContractResult:
    verdict: ContractVerdict
    code: ToolContractCode
    detail_class: ToolContractDetail
    byte_length: int
    calls: tuple[ParsedToolCall, ...] = ()
    version: str = field(default=CONTRACT_VERSION, init=False)
    retryable: bool = field(default=False, init=False)
    terminal: bool = field(default=True, init=False)
    @property
    def ok(self) -> bool: return self.verdict == ContractVerdict.ACCEPT and self.code == _C.OK
    @property
    def tool_dispatch_allowed(self) -> bool: return self.verdict == ContractVerdict.ACCEPT and bool(self.calls)
def _accept(size: int, calls: tuple[ParsedToolCall, ...]) -> ToolContractResult:
    return ToolContractResult(ContractVerdict.ACCEPT, _C.OK, _D.OK, size, calls)
_LIMIT_CODES = {_D.PAYLOAD_TOO_LARGE: _C.TOOL_PAYLOAD_TOO_LARGE, _D.CALLS_LIMIT_EXCEEDED: _C.KEYS_LIMIT_EXCEEDED}
def _reject(detail: ToolContractDetail, size: int = 0) -> ToolContractResult:
    code = _LIMIT_CODES.get(detail) or _C.__members__.get(detail.name, _C.UNCLOSED_OR_WRONG_ENVELOPE)
    return ToolContractResult(ContractVerdict.REJECT, code, detail, size)
def _require(ok: bool, detail: ToolContractDetail = _D.OTHER_SYNTAX, size: int = 0) -> None:
    if not ok:
        raise ValueError(detail, size)
def _frame_prefix(raw: str | bytes, room: int) -> tuple[str, int | None, bool]:
    if isinstance(raw, bytes):
        data, overflow = raw[:room], len(raw) > room
        try:
            return data.decode(), None, overflow
        except UnicodeDecodeError as exc:
            return data[:exc.start].decode(), exc.end + int(exc.reason == "invalid continuation byte"), overflow
    remaining = room
    for start in range(0, len(raw), 4096):
        try:
            data = raw[start:start + 4096].encode()
        except UnicodeEncodeError as exc:
            data = exc.object[:exc.start].encode()
            if len(data) <= remaining:
                return raw[:start + exc.start], room - remaining + len(data) + 1, False
        if len(data) > remaining:
            return raw[:start] + data[:remaining].decode(errors="ignore"), None, True
        remaining -= len(data)
    return raw, None, False
def _checked_text(raw: str | bytes, limit: int) -> tuple[str, int]:
    text, bad, overflow = _frame_prefix(raw, limit)
    _require(not overflow, _D.PAYLOAD_TOO_LARGE, limit + 1)
    _require(bad is None, _D.INVALID_UTF8, bad or 0)
    return text, len(raw) if isinstance(raw, bytes) or text.isascii() else len(text.encode())
def _dump_canonical(value: object) -> str:
    if isinstance(value, dict):
        obj = cast(dict[str, object], value)
        return "{" + ",".join(_dump_canonical(k) + ":" + _dump_canonical(obj[k]) for k in sorted(obj)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(_dump_canonical, cast(list[object], value))) + "]"
    if isinstance(value, str):
        return '"' + _SPECIAL.sub(lambda m: _QUOTE.get(m[0], f"\\u{ord(m[0]):04x}"), value) + '"'
    return "null" if value is None else repr(value).lower()
@dataclass
class _JsonParser:
    text: str
    max_depth: int
    max_keys: int
    keys_used: int
    ends: dict[str, int] = field(default_factory=dict, init=False)
    pos: int = field(default=0, init=False)
    arg_start: int = field(default=0, init=False)
    def _skip_ws(self) -> str:
        self.pos = m.start() if (m := NON_JSON_WS.search(self.text, self.pos)) else len(self.text)
        return self.text[self.pos:self.pos + 1]
    def _take(self, skip: bool = False) -> str:
        _require(bool(ch := self._skip_ws() if skip else self.text[self.pos:self.pos + 1]), _D.UNCLOSED)
        self.pos += 1
        return ch
    def _parse_value(self, depth: int, record_argument: bool = False) -> object:
        ch = self._take(True)
        if ch in "{[":
            _require(depth < self.max_depth, _D.DEPTH_LIMIT_EXCEEDED)
            depth += 1
            return self._parse_object(depth) if ch == "{" else [self._parse_value(depth) for _ in self._items("]")]
        if ch == '"':
            self.arg_start = self.pos if record_argument else self.arg_start
            return self._parse_string()
        if ch in "-0123456789":
            return self._parse_number()
        word, value = {"t": ("rue", True), "f": ("alse", False), "n": ("ull", None)}.get(ch, ("", None))
        _require(bool(word) and all(self._take() == c for c in word))
        return value
    def _items(self, close: str) -> Iterator[None]:
        if self._skip_ws() != close:
            while True:
                yield
                if self._skip_ws() != ",":
                    break
                self.pos += 1
        _require(self._take() == close)
    def _parse_object(self, depth: int) -> dict[str, object]:
        obj: dict[str, object] = {}
        for _ in self._items("}"):
            _require(self._take(True) == '"')
            _require((key := self._parse_string()) not in obj, _D.DUPLICATE_KEY)
            self.keys_used += 1
            _require(self.keys_used <= self.max_keys, _D.KEYS_LIMIT_EXCEEDED)
            _require(self._take(True) == ":")
            obj[key] = self._parse_value(depth, depth == 1 and key == "arguments")
            if depth == 1:
                self.ends[key] = self.pos
        return obj
    def _parse_string(self) -> str:
        parts: list[str] = []
        while m := _SPECIAL.search(self.text, self.pos):
            parts.append(self.text[self.pos:m.start()])
            self.pos = m.end()
            if m[0] == '"':
                return "".join(parts)
            _require(m[0] == "\\")
            parts.append(self._escape())
        self.pos = len(self.text)
        raise ValueError(_D.UNCLOSED, 0)
    def _hex(self) -> int:
        start = self.pos
        while self.pos < start + 4:
            _require(self._take() in "0123456789abcdefABCDEF", _D.INVALID_ESCAPE)
        return int(self.text[start:self.pos], 16)
    def _escape(self) -> str:
        if (c := self._take()) != "u":
            _require(c in _ESC, _D.INVALID_ESCAPE)
            return _ESC[c]
        if 0xD800 <= (n := self._hex()) <= 0xDBFF:
            _require(self.text.startswith("\\u", self.pos), _D.INVALID_UTF8)
            self.pos += 2
            _require(0xDC00 <= (low := self._hex()) <= 0xDFFF, _D.INVALID_UTF8)
            return chr(0x10000 + (n - 0xD800) * 1024 + low - 0xDC00)
        _require(not 0xDC00 <= n <= 0xDFFF, _D.INVALID_UTF8)
        return chr(n)
    def _parse_number(self) -> int | float:
        if not (m := _NUMBER.match(self.text, self.pos - 1)):
            raise ValueError(_D.OTHER_SYNTAX, 0)
        self.pos = m.end()
        value = float(m[0]) if any(c in m[0] for c in ".eE") else int(m[0])
        _require(isinstance(value, int) or isfinite(value))
        return value
    def decode(self, start_depth: int = 0) -> dict[str, object]:
        value = self._parse_value(start_depth)
        if self._skip_ws():
            self.pos += 1
            raise ValueError(_D.TRAILING_AFTER_JSON, 0)
        _require(isinstance(value, dict), _D.WRONG_ENVELOPE_OTHER)
        return cast(dict[str, object], value)
def _map_inner_offset(outer: str, raw_start: int, inner_pos: int) -> int:
    chars = re.finditer(r"\\(?:u[dD][89a-bA-B]..\\u....|u....|.)|[^\\]", outer[raw_start:])
    match = next(islice(chars, inner_pos - 1, None), None) if inner_pos else None
    return len(outer[:raw_start + (match.end() if match else 0)].encode())
def _call(parser: _JsonParser, guard: bool) -> ParsedToolCall:
    obj = parser.decode()
    name, ident, args = obj.get("name"), obj.get("id", ""), obj.get("arguments", {})
    valid = isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_.-]+", name) is not None
    checks = {"name": valid, "id": isinstance(ident, str), "arguments": isinstance(args, (dict, str))}
    _require("name" in obj, _D.WRONG_ENVELOPE_OTHER)
    for key in obj:
        parser.pos = parser.ends[key]
        _require(checks.get(key, False), _D.WRONG_ENVELOPE_OTHER)
    parser.pos = parser.ends.get("arguments", parser.pos)
    if isinstance(args, str):
        inner = _JsonParser(args, parser.max_depth, parser.max_keys, parser.keys_used)
        try:
            args, parser.keys_used = inner.decode(1), inner.keys_used
        except ValueError as exc:
            detail = exc.args[0] if len(exc.args) == 2 else _D.OTHER_SYNTAX
            raise ValueError(detail, _map_inner_offset(parser.text, parser.arg_start, inner.pos)) from exc
    _require(not guard or not cast(dict[str, object], args).keys() & checks.keys(), _D.WRONG_ENVELOPE_OTHER)
    return ParsedToolCall(cast(str, ident), cast(str, name), _dump_canonical(args))
_BlockResult = tuple[ToolContractResult, int]
def _parse_verified_block(body: str, size: int, config: ToolContractV2Config, keys_used: int) -> _BlockResult:
    _require(keys_used >= 0)
    parser = _JsonParser(body, config.max_depth, config.max_keys, keys_used)
    try:
        return _accept(size, (_call(parser, config.conflict_guard_enabled),)), parser.keys_used
    except (ValueError, RecursionError) as exc:
        fallback = _D.DEPTH_LIMIT_EXCEEDED if isinstance(exc, RecursionError) else _D.OTHER_SYNTAX
        detail, offset = exc.args if len(exc.args) == 2 else (fallback, 0)
        return _reject(detail, offset or len(body[:parser.pos].encode())), keys_used
def parse_block_with_budget(raw_body: str | bytes, config: ToolContractV2Config, *, keys_used: int = 0) -> _BlockResult:
    _require(keys_used >= 0)
    try:
        return _parse_verified_block(*_checked_text(raw_body, config.max_frame_bytes), config, keys_used)
    except ValueError as exc:
        return _reject(*exc.args), keys_used
def parse_tool_block_v2(raw_body: str | bytes, config: ToolContractV2Config | None = None) -> ToolContractResult:
    return parse_block_with_budget(raw_body, config or ToolContractV2Config.from_env())[0]
def classify_outside_prefix(rem: str, has_calls: bool, *, eof: bool) -> ToolContractResult | None:
    if rem.startswith(OPEN_TAG) or (has_calls and not rem):
        return None
    if OPEN_TAG.startswith(rem) or CLOSE_TAG[:-1].startswith(rem):
        return _reject(_D.UNCLOSED, len(rem)) if eof else None
    if m := re.match(f"{CLOSE_TAG}|{OPEN_TAG[:-1]}.?", rem, re.DOTALL):
        return _reject(_D.UNEXPECTED_SERVICE_TAG, len(rem[:m.end()].encode()))
    end = 1 + max(len(path.commonprefix([rem, OPEN_TAG])), len(path.commonprefix([rem, CLOSE_TAG])))
    return _reject(_D.TRAILING_AFTER_JSON if has_calls else _D.WRONG_ENVELOPE_OTHER, len(rem[:end].encode()))
def find_close_outside_string_v2(text: str, start: int = 0) -> tuple[int, TagScanStatus]:
    quoted = False
    while match := (_IN_STR if quoted else _OUT_STR).search(text, start):
        start = match.end() + int(quoted and match[0] == "\\")
        if match[0] == '"':
            quoted = not quoted
        elif not quoted and text.startswith((CLOSE_TAG, OPEN_TAG), match.start()):
            status = TagScanStatus.FOUND if text.startswith(CLOSE_TAG, match.start()) else TagScanStatus.UNEXPECTED_OPEN
            return match.start(), status
    return -1, TagScanStatus.WAIT
def parse_tool_calls_v2(raw: str | bytes, config: ToolContractV2Config | None = None) -> ToolContractResult:
    cfg = config or ToolContractV2Config.from_env()
    prefix, bad, overflow = _frame_prefix(raw, cfg.max_frame_bytes)
    result = _parse_frame(prefix, len(prefix.encode()), cfg)
    if not result.ok and result.detail_class is not _D.UNCLOSED:
        return result
    if bad is not None:
        return _reject(_D.INVALID_UTF8, bad)
    return _reject(_D.PAYLOAD_TOO_LARGE, cfg.max_frame_bytes + 1) if overflow else result
def _parse_frame(text: str, size: int, cfg: ToolContractV2Config) -> ToolContractResult:
    calls: list[ParsedToolCall] = []
    pos = keys = 0
    while match := NON_JSON_WS.search(text, pos):
        prefix = OPEN_TAG if text.startswith(OPEN_TAG, pos := match.start()) else text[pos:]
        if error := classify_outside_prefix(prefix, bool(calls), eof=True):
            return replace(error, byte_length=len(text[:pos].encode()) + error.byte_length)
        pos += len(OPEN_TAG)
        if len(calls) >= cfg.max_calls:
            return _reject(_D.CALLS_LIMIT_EXCEEDED, len(text[:pos].encode()))
        end, status = find_close_outside_string_v2(text, pos)
        if status == TagScanStatus.WAIT:
            return _reject(_D.UNCLOSED, size)
        if status == TagScanStatus.UNEXPECTED_OPEN:
            return _reject(_D.UNEXPECTED_SERVICE_TAG, len(text[:end + len(OPEN_TAG)].encode()))
        result, keys = _parse_verified_block(body := text[pos:end], len(body.encode()), cfg, keys)
        if not result.tool_dispatch_allowed:
            return replace(result, byte_length=len(text[:pos].encode()) + result.byte_length)
        calls.extend(result.calls)
        pos = end + len(CLOSE_TAG)
    return _accept(size, tuple(calls)) if calls else _reject(_D.UNCLOSED, size)
