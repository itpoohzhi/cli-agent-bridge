"""Zero-I/O строгий JSON без дублей ключей и телеметрия malformed `<tool_call>`."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Final, cast

from core import runtime_build_info
from core.log_redaction import mask_credential_context
from core.request_id import current_request_id
from core.tool_call_envelope import EnvelopeKind, extract_tool_call_name, extract_tool_call_name_strict

_HEAD_SHA_ENV: Final[str] = "BRIDGE_GIT_HEAD_SHA"
_MISSING: Final[str] = "-"
_UNKNOWN_SHA: Final[str] = "unknown"
_SHA8_LEN: Final[int] = 8
_FULL_SHA_LENS: Final[frozenset[int]] = frozenset((40, 64))
_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdef")
# Незакрытая строка матчится тем же шаблоном (пустая группа), поэтому проход линейный.
_JSON_STRING_RE: Final[re.Pattern[str]] = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*(")?', re.DOTALL)
_WRONG_CLOSE_RE: Final[re.Pattern[str]] = re.compile(r"</tool>|</function|</invoke")
_UNSAFE_VALUE_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._:/@+*-]+")


class DuplicateJsonKeyError(ValueError):
    """Дубликат ключа JSON-объекта: fail-closed, ремонту не подлежит."""

def reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """`object_pairs_hook`: отклоняет повтор ключа на любом уровне вложенности."""
    parsed: dict[str, object] = {}
    for key, value in pairs:
        if key in parsed:
            raise DuplicateJsonKeyError(f"duplicate JSON key: {key!r}")
        parsed[key] = value
    return parsed

def loads_strict_no_dups(text: str) -> object:
    """`json.loads(strict=False)` без молчаливого last-wins."""
    return cast("object", json.loads(text, strict=False, object_pairs_hook=reject_duplicate_json_keys))

def try_loads_no_dups(text: str) -> tuple[bool, object]:
    """Проба кандидата ремонта; дубликат ключа не проба, а окончательный отказ."""
    try:
        return True, loads_strict_no_dups(text)
    except DuplicateJsonKeyError:
        raise
    except (ValueError, RecursionError):
        return False, None

@dataclass(frozen=True, slots=True)
class ToolBlockTelemetryContext:
    """Контекст хода для строки лога; `-` означает «адаптер не сообщил»."""
    adapter: str = "-"
    model: str = "-"
    req_id: str = "-"
    repair_enabled: bool | None = None
    head_sha: str = "-"

_UNBOUND: Final[ToolBlockTelemetryContext] = ToolBlockTelemetryContext()
current_tool_block_telemetry: ContextVar[ToolBlockTelemetryContext] = ContextVar("current_tool_block_telemetry", default=_UNBOUND)

@contextmanager
def bind_tool_block_telemetry(
    *, adapter: str = "-", model: str = "-", req_id: str = "-", repair_enabled: bool | None = None, head_sha: str = "-",
) -> Iterator[ToolBlockTelemetryContext]:
    """Привязывает контекст телеметрии на время блока `with`."""
    context = ToolBlockTelemetryContext(adapter, model, req_id, repair_enabled, head_sha)
    token = current_tool_block_telemetry.set(context)
    try:
        yield context
    finally:
        current_tool_block_telemetry.reset(token)

def _tail_or_brace_class(body: str, skeleton: str, error: json.JSONDecodeError) -> str | None:
    if error.msg == "Extra data" and body.startswith("{"):
        return "wrong_close_tag" if _WRONG_CLOSE_RE.search(body[error.pos :]) else "trailing_after_json"
    if skeleton.count("{") - skeleton.count("}") == 1 and '"' not in skeleton and body.startswith("{") and body.endswith("}"):
        return "missing_outer_brace"
    return None

def _syntax_class(body: str, error: json.JSONDecodeError) -> str:
    skeleton = _JSON_STRING_RE.sub(lambda m: "" if m.group(1) else '"', body)
    if (early := _tail_or_brace_class(body, skeleton, error)) is not None:
        return early
    if "escape" in error.msg:
        return "invalid_escape"
    if error.msg.startswith("Unterminated string"):
        return "unterminated_string"
    if _WRONG_CLOSE_RE.search(skeleton):
        return "wrong_close_tag"
    if body.startswith('"arguments"') or (not body.startswith("{") and '"name"' in body):
        return "lost_prefix"
    return "other_syntax"

def _envelope_class(parsed: object) -> str:
    """Класс конверта валидного JSON; стандартный сохраняет `other_syntax`."""
    if not isinstance(parsed, dict):
        return EnvelopeKind.NON_OBJECT_JSON.value
    obj = cast("dict[str, object]", parsed)
    unnamed = "name" not in obj and "function" not in obj and extract_tool_call_name(obj) is None
    if unnamed and ("path" in obj or "file_path" in obj):
        return EnvelopeKind.WRONG_ENVELOPE_PATH_AS_NAME.value
    try:
        # Перекодирование убирает сырые управляющие символы, допустимые лишь при `strict=False`.
        verdict = extract_tool_call_name_strict(json.dumps(obj))
    except (ValueError, RecursionError):
        return "other_syntax"
    return "other_syntax" if verdict.kind is EnvelopeKind.STANDARD else verdict.telemetry_class

def classify_malformed_block(raw_block: str, *, err_pos: int | None = None) -> str:
    """Детерминированный класс синтаксиса или конверта блока (не намерения модели)."""
    del err_pos  # класс определяется только по самому блоку
    body = raw_block.strip()
    if body.startswith(("```", "~~~")):
        newline = body.find("\n")
        body = body[newline + 1 :] if newline != -1 else body[3:]
    body = body.strip().removesuffix("```").removesuffix("~~~").strip()
    try:
        parsed = loads_strict_no_dups(body)
    except DuplicateJsonKeyError:
        return "duplicate_key"
    except json.JSONDecodeError as exc:
        return _syntax_class(body, exc)
    except (ValueError, RecursionError):
        return "other_syntax"
    return _envelope_class(parsed)

def _field(value: str) -> str:
    return _UNSAFE_VALUE_RE.sub("_", mask_credential_context(value)) or _MISSING

def _usable(value: str | None) -> str | None:
    """Значение поля или `None`, если оно пустое/`-` («адаптер не сообщил»)."""
    if value is None:
        return None
    cleaned = value.strip()
    return None if cleaned in ("", _MISSING) else cleaned

def _resolve_req_id(explicit: str) -> str:
    """Приоритет: явный контекст хода → `current_request_id` → `-`."""
    for candidate in (explicit, current_request_id.get()):
        cleaned = _usable(candidate)
        if cleaned is not None:
            return _field(cleaned)
    return _MISSING

def _normalize_sha(raw: str) -> str:
    """Полный 40/64-hex SHA → первые 8 hex (нижний регистр); иначе строка через `_field`."""
    lowered = raw.strip().lower()
    if len(lowered) in _FULL_SHA_LENS and set(lowered) <= _HEX_DIGITS:
        return _field(lowered[:_SHA8_LEN])
    return _field(raw)

def _probe_head_sha() -> str:
    """Полный SHA из SSOT-провенанса; любой сбой резолвера — `unknown`."""
    try:
        return runtime_build_info.resolve_git_head_sha(Path(__file__).resolve().parents[1])
    except Exception:
        return _UNKNOWN_SHA

class _ProcessHeadSha:
    """Единственный владелец процессного кэша SHA сборки (git — один раз на процесс)."""
    def __init__(self) -> None:
        self._value: str | None = None
        self._lock: Lock = Lock()
    def cache_clear(self) -> None:
        """Сбрасывает кэш: следующий вызов снова спросит провенанс."""
        with self._lock:
            self._value = None
    def __call__(self) -> str:
        """Хвост SHA; env `BRIDGE_GIT_HEAD_SHA` приоритетнее и не кэшируется."""
        declared = _usable(os.environ.get(_HEAD_SHA_ENV, ""))
        if declared is not None:
            return _normalize_sha(declared)
        with self._lock:
            value = self._value
            if value is None:
                value = _normalize_sha(_probe_head_sha())
                self._value = value
            return value

# Приватный канонический владелец кэша: горячий путь не зависит от подмены публичного имени.
_PROCESS_HEAD_SHA: Final[_ProcessHeadSha] = _ProcessHeadSha()
resolve_head_sha: Final[_ProcessHeadSha] = _PROCESS_HEAD_SHA

def format_malformed_telemetry_suffix(
    raw_block: str, *, err_pos: int | None = None, err_class: str | None = None
) -> str:
    """`class=… block_sha8=… adapter=… model=… req_id=… repair=… head_sha=…`."""
    context = current_tool_block_telemetry.get()
    cls = classify_malformed_block(raw_block, err_pos=err_pos) if err_class is None else err_class
    digest = hashlib.sha256(raw_block.encode("utf-8", "replace")).hexdigest()[:_SHA8_LEN]
    repair = _MISSING if context.repair_enabled is None else ("on" if context.repair_enabled else "off")
    declared_sha = _usable(context.head_sha)
    head_sha = _PROCESS_HEAD_SHA() if declared_sha is None else _field(declared_sha)
    return (f"class={_field(cls)} block_sha8={digest} adapter={_field(context.adapter)} "
            f"model={_field(context.model)} req_id={_resolve_req_id(context.req_id)} repair={repair} head_sha={head_sha}")
