"""Strict tool-call frames with shared byte, depth and key limits."""
from __future__ import annotations
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from math import inf, isfinite
from os import environ
from os.path import commonprefix
from typing import cast
from core.passthrough_tool_limits_policy import HARD_TOOL_CALLS_CEILING, SAFE_ACCUMULATOR_FLOOR
from core.runtime_env import bounded_int, env_bool, flag_enabled
from core.tool_json_repair_policy import DEFAULT_TOOL_JSON_REPAIR_POLICY
from core.tool_stream_buffer import DEFAULT_CLOSE_TAG, DEFAULT_MAX_TOOL_BUFFER_BYTES, DEFAULT_OPEN_TAG
from core.transport_failure_contracts import ParsedToolCall
CONTRACT_VERSION, TOOL_CONTRACT_V2_FLAG = "tool_call/v2", "BRIDGE_TOOL_CONTRACT_V2_ENABLED"
DEFAULT_MAX_FRAME_BYTES, DEFAULT_MAX_DEPTH = DEFAULT_MAX_TOOL_BUFFER_BYTES, DEFAULT_TOOL_JSON_REPAIR_POLICY.max_nesting_depth
DEFAULT_MAX_KEYS, DEFAULT_MAX_CALLS = HARD_TOOL_CALLS_CEILING, SAFE_ACCUMULATOR_FLOOR
OPEN_TAG, CLOSE_TAG = DEFAULT_OPEN_TAG, DEFAULT_CLOSE_TAG
JSON_WHITESPACE, NON_JSON_WS = " \t\r\n", re.compile(r"[^ \t\r\n]")
_SPECIAL = re.compile(r'["\\\x00-\x1f]')
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_ESC = dict(zip('"\\/bfnrt', '"\\/\b\f\n\r\t', strict=True))
_QUOTE = {v: "\\" + k for k, v in _ESC.items() if k != "/"}
class ContractVerdict(StrEnum):
    ACCEPT, REJECT = "ACCEPT", "REJECT"
class ToolContractCode(StrEnum):
    OK, TOOL_PAYLOAD_TOO_LARGE = "OK", "TOOL_PAYLOAD_TOO_LARGE"
    DUPLICATE_KEY, TRAILING_AFTER_JSON = "DUPLICATE_KEY", "TRAILING_AFTER_JSON"
    INVALID_ESCAPE, OTHER_SYNTAX, INVALID_UTF8 = "INVALID_ESCAPE", "OTHER_SYNTAX", "INVALID_UTF8"
    UNCLOSED_OR_WRONG_ENVELOPE = "UNCLOSED_OR_WRONG_ENVELOPE"
    DEPTH_LIMIT_EXCEEDED, KEYS_LIMIT_EXCEEDED = "DEPTH_LIMIT_EXCEEDED", "KEYS_LIMIT_EXCEEDED"
class ToolContractDetail(StrEnum):
    OK, PAYLOAD_TOO_LARGE = "ok", "payload_too_large"
    DUPLICATE_KEY, TRAILING_AFTER_JSON = "duplicate_key", "trailing_after_json"
    INVALID_ESCAPE, UNCLOSED = "invalid_escape", "unclosed"
    WRONG_ENVELOPE_OTHER, UNEXPECTED_SERVICE_TAG = "wrong_envelope_other", "unexpected_service_tag"
    DEPTH_LIMIT_EXCEEDED, KEYS_LIMIT_EXCEEDED = "depth_limit_exceeded", "keys_limit_exceeded"
    CALLS_LIMIT_EXCEEDED, OTHER_SYNTAX, INVALID_UTF8 = "calls_limit_exceeded", "other_syntax", "invalid_utf8"
class TagScanStatus(StrEnum):
    FOUND, UNEXPECTED_OPEN, WAIT = "found", "unexpected_open", "wait"
_D, _C = ToolContractDetail, ToolContractCode
def is_tool_contract_v2_enabled() -> bool:
    return flag_enabled(TOOL_CONTRACT_V2_FLAG)
@dataclass(frozen=True, slots=True)
class ToolContractV2Config:
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
    max_depth: int = DEFAULT_MAX_DEPTH
    max_keys: int = DEFAULT_MAX_KEYS
    max_calls: int = DEFAULT_MAX_CALLS
    conflict_guard_enabled: bool = False
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ToolContractV2Config:
        src = environ if env is None else env
        def limit(key: str, default: int) -> int:
            return bounded_int(src, "BRIDGE_TOOL_CONTRACT_V2_MAX_" + key, default, 1, inf)
        return cls(limit("FRAME_BYTES", DEFAULT_MAX_FRAME_BYTES), limit("DEPTH", DEFAULT_MAX_DEPTH),
                   limit("KEYS", DEFAULT_MAX_KEYS), limit("CALLS", DEFAULT_MAX_CALLS),
                   env_bool(src, ("BRIDGE_TOOL_CONTRACT_V2_CONFLICT_GUARD_ENABLED",), False))
def read_tool_contract_v2_config(env: Mapping[str, str] | None = None) -> ToolContractV2Config:
    return ToolContractV2Config.from_env(env)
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
    def ok(self) -> bool:
        return self.verdict == ContractVerdict.ACCEPT and self.code == _C.OK
    @property
    def tool_dispatch_allowed(self) -> bool:
        return self.verdict == ContractVerdict.ACCEPT and bool(self.calls)
def _accept(size: int, calls: tuple[ParsedToolCall, ...]) -> ToolContractResult:
    return ToolContractResult(ContractVerdict.ACCEPT, _C.OK, _D.OK, size, calls)
_LIMIT_CODES = {_D.PAYLOAD_TOO_LARGE: _C.TOOL_PAYLOAD_TOO_LARGE, _D.CALLS_LIMIT_EXCEEDED: _C.KEYS_LIMIT_EXCEEDED}
def _reject(detail: ToolContractDetail, size: int = 0) -> ToolContractResult:
    code = _LIMIT_CODES.get(detail) or _C.__members__.get(detail.name, _C.UNCLOSED_OR_WRONG_ENVELOPE)
    return ToolContractResult(ContractVerdict.REJECT, code, detail, size)
def _require(ok: bool, detail: ToolContractDetail = _D.OTHER_SYNTAX, size: int = 0) -> None:
    if not ok:
        raise ValueError(detail, size)
def _checked_text(raw: str | bytes, limit: int, preverified_bytes: int | None = None) -> tuple[str, int]:
    total = 0
    try:
        if isinstance(raw, bytes):
            _require(max(preverified_bytes or 0, len(raw)) <= limit, _D.PAYLOAD_TOO_LARGE, limit + 1)
            return raw.decode("utf-8"), len(raw)
        if preverified_bytes is not None or raw.isascii():
            size = len(raw) if preverified_bytes is None else preverified_bytes
            _require(size <= limit, _D.PAYLOAD_TOO_LARGE, limit + 1)
            return raw, size
        for i in range(0, len(raw), 4096):
            total += len(raw[i:i + 4096].encode("utf-8"))
            _require(total <= limit, _D.PAYLOAD_TOO_LARGE, limit + 1)
        return raw, total
    except UnicodeDecodeError as exc:
        raise ValueError(_D.INVALID_UTF8, exc.end + int(exc.reason == "invalid continuation byte")) from exc
    except UnicodeEncodeError as exc:
        raise ValueError(_D.INVALID_UTF8, total + len(exc.object[:exc.start].encode()) + 1) from exc
class _Plain(str):
    """A verified unescaped ASCII run."""
def _plain(s: str) -> bool:
    return s.isascii() and "\\" not in s and s.isprintable()
def _dump_canonical(value: object) -> str:
    if isinstance(value, dict):
        obj = cast(dict[str, object], value)
        return "{" + ",".join(_dump_canonical(k) + ":" + _dump_canonical(obj[k]) for k in sorted(obj)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(_dump_canonical, cast(list[object], value))) + "]"
    if isinstance(value, str):
        if not isinstance(value, _Plain) and _SPECIAL.search(value):
            value = _SPECIAL.sub(lambda m: _QUOTE.get(m[0], f"\\u{ord(m[0]):04x}"), value)
        return f'"{value}"'
    return "null" if value is None else repr(value).lower()
@dataclass
class _JsonParser:
    text: str
    max_depth: int
    max_keys: int
    start_depth: int
    keys_used: int
    ends: dict[str, int] = field(default_factory=dict, init=False)
    pos: int = field(default=0, init=False)
    def _skip_ws(self) -> str:
        self.pos = m.start() if (m := NON_JSON_WS.search(self.text, self.pos)) else len(self.text)
        return self.text[self.pos:self.pos + 1]
    def _take(self, skip: bool = False) -> str:
        ch = self._skip_ws() if skip else self.text[self.pos:self.pos + 1]
        _require(bool(ch), _D.UNCLOSED)
        self.pos += 1
        return ch
    def _parse_value(self, depth: int) -> object:
        ch = self._take(True)
        if ch in "{[":
            _require(depth < self.max_depth, _D.DEPTH_LIMIT_EXCEEDED)
            return self._parse_object(depth + 1) if ch == "{" else self._parse_array(depth + 1)
        if ch == '"':
            return self._parse_string()
        if ch in "-0123456789":
            return self._parse_number()
        word, value = {"t": ("rue", True), "f": ("alse", False), "n": ("ull", None)}.get(ch, ("", None))
        _require(bool(word))
        for c in word:
            _require(self._take() == c)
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
            key = self._parse_string()
            _require(key not in obj, _D.DUPLICATE_KEY)
            self.keys_used += 1
            _require(self.keys_used <= self.max_keys, _D.KEYS_LIMIT_EXCEEDED)
            _require(self._take(True) == ":")
            obj[key] = self._parse_value(depth)
            if depth == 1:
                self.ends[key] = self.pos
        return obj
    def _parse_array(self, depth: int) -> list[object]:
        return [self._parse_value(depth) for _ in self._items("]")]
    def _parse_string(self) -> str:
        if (end := self.text.find('"', self.pos)) - self.pos > 4096 and _plain(chunk := self.text[self.pos:end]):
            self.pos = end + 1
            return _Plain(chunk)
        parts, clean = list[str](), True
        while m := _SPECIAL.search(self.text, self.pos):
            parts.append(self.text[self.pos:m.start()])
            self.pos = m.end()
            if m[0] == '"':
                return _Plain("".join(parts)) if clean else "".join(parts)
            _require(m[0] == "\\")
            parts.append(esc := self._escape())
            clean = clean and ord(esc) >= 0x20 and esc not in '"\\'
        self.pos = len(self.text)
        raise ValueError(_D.UNCLOSED, 0)
    def _hex(self) -> int:
        value = 0
        for _ in range(4):
            ch = self._take()
            _require(ch in "0123456789abcdefABCDEF", _D.INVALID_ESCAPE)
            value = value * 16 + int(ch, 16)
        return value
    def _escape(self) -> str:
        if (c := self._take()) != "u":
            _require(c in _ESC, _D.INVALID_ESCAPE)
            return _ESC[c]
        if 0xD800 <= (n := self._hex()) <= 0xDBFF:
            _require(self.text.startswith("\\u", self.pos), _D.INVALID_UTF8)
            self.pos += 2
            low = self._hex()
            _require(0xDC00 <= low <= 0xDFFF, _D.INVALID_UTF8)
            n = 0x10000 + (n - 0xD800) * 1024 + low - 0xDC00
        _require(not 0xDC00 <= n <= 0xDFFF, _D.INVALID_UTF8)
        return chr(n)
    def _parse_number(self) -> int | float:
        if not (m := _NUMBER.match(self.text, self.pos - 1)):
            raise ValueError(_D.OTHER_SYNTAX, 0)
        self.pos = m.end()
        value = float(m[0]) if any(c in m[0] for c in ".eE") else int(m[0])
        _require(isinstance(value, int) or isfinite(value))
        return value
    def decode(self) -> dict[str, object]:
        value = self._parse_value(self.start_depth)
        if self._skip_ws():
            self.pos += 1
            raise ValueError(_D.TRAILING_AFTER_JSON, 0)
        _require(isinstance(value, dict), _D.WRONG_ENVELOPE_OTHER)
        return cast(dict[str, object], value)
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
        inner = _JsonParser(args, parser.max_depth, parser.max_keys, 1, parser.keys_used)
        args, parser.keys_used = inner.decode(), inner.keys_used
    arguments = cast(dict[str, object], args)
    _require(not guard or not arguments.keys() & {"name", "arguments", "id"}, _D.WRONG_ENVELOPE_OTHER)
    return ParsedToolCall(cast(str, ident), cast(str, name), _dump_canonical(arguments))
def parse_block_with_budget(raw_body: str | bytes, config: ToolContractV2Config, *, keys_used: int = 0,
                            preverified_bytes: int | None = None) -> tuple[ToolContractResult, int]:
    parser = _JsonParser("", config.max_depth, config.max_keys, 0, keys_used)
    try:
        parser.text, size = _checked_text(raw_body, config.max_frame_bytes, preverified_bytes)
        return _accept(size, (_call(parser, config.conflict_guard_enabled),)), parser.keys_used
    except (ValueError, RecursionError) as exc:
        detail, offset = exc.args if len(exc.args) == 2 else (_D.OTHER_SYNTAX, 0)
        return _reject(detail, offset or len(parser.text[:parser.pos].encode())), keys_used
def parse_tool_block_v2(raw_body: str | bytes, config: ToolContractV2Config | None = None) -> ToolContractResult:
    return parse_block_with_budget(raw_body, config or ToolContractV2Config.from_env())[0]
def classify_outside_prefix(rem: str, has_calls: bool, *, eof: bool) -> ToolContractResult | None:
    if rem.startswith(OPEN_TAG) or (has_calls and not rem):
        return None
    if OPEN_TAG.startswith(rem) or CLOSE_TAG[:-1].startswith(rem):
        return _reject(_D.UNCLOSED, len(rem)) if eof else None
    tag = re.compile(f"{CLOSE_TAG}|{OPEN_TAG[:-1]}.?", re.DOTALL)
    if m := tag.match(rem):
        return _reject(_D.UNEXPECTED_SERVICE_TAG, len(rem[:m.end()].encode()))
    end = 1 + max(len(commonprefix([rem, OPEN_TAG])), len(commonprefix([rem, CLOSE_TAG])))
    detail = _D.TRAILING_AFTER_JSON if has_calls else _D.WRONG_ENVELOPE_OTHER
    return _reject(detail, len(rem[:end].encode()))
def find_close_outside_string_v2(text: str, start: int = 0) -> tuple[int, TagScanStatus]:
    quoted = False
    while (end := text.find("<", start)) >= 0:
        count = text.count('"', start, end)
        if text.find("\\", start, end) >= 0:
            count = sum(bool(m[1]) for m in re.finditer(r'\\.|(")', text[start:end], re.DOTALL))
        quoted ^= bool(count % 2)
        if not quoted and text.startswith((CLOSE_TAG, OPEN_TAG), end):
            return end, TagScanStatus.FOUND if text.startswith(CLOSE_TAG, end) else TagScanStatus.UNEXPECTED_OPEN
        start = end + 1
    return -1, TagScanStatus.WAIT
def parse_tool_calls_v2(raw: str | bytes, config: ToolContractV2Config | None = None) -> ToolContractResult:
    cfg = config or ToolContractV2Config.from_env()
    try:
        return _parse_frame(*_checked_text(raw, cfg.max_frame_bytes), cfg)
    except ValueError as exc:
        return _reject(*exc.args)
def _parse_frame(text: str, size: int, cfg: ToolContractV2Config) -> ToolContractResult:
    calls: list[ParsedToolCall] = []
    pos = keys = 0
    while match := NON_JSON_WS.search(text, pos):
        pos = match.start()
        prefix = OPEN_TAG if text.startswith(OPEN_TAG, pos) else text[pos:]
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
        body, n = text[pos:end], end - pos if text.isascii() else None
        result, keys = parse_block_with_budget(body, cfg, keys_used=keys, preverified_bytes=n)
        if not result.tool_dispatch_allowed:
            return replace(result, byte_length=len(text[:pos].encode()) + result.byte_length)
        calls.extend(result.calls)
        pos = end + len(CLOSE_TAG)
    error = classify_outside_prefix("", bool(calls), eof=True)
    return replace(error, byte_length=size) if error else _accept(size, tuple(calls))
