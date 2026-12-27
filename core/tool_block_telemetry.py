"""Zero-I/O строгий JSON без дублей ключей и телеметрия malformed `<tool_call>`."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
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
_STRING_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f]")
_OUTSIDE_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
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

@contextmanager
def override_tool_repair_telemetry(repair_enabled: bool | None) -> Iterator[ToolBlockTelemetryContext]:
    """Временно переопределяет флаг ремонта, не меняя остальные поля контекста."""
    if repair_enabled is None:
        yield current_tool_block_telemetry.get()
        return
    token = current_tool_block_telemetry.set(replace(current_tool_block_telemetry.get(), repair_enabled=repair_enabled))
    try:
        yield current_tool_block_telemetry.get()
    finally:
        current_tool_block_telemetry.reset(token)

def _tail_or_brace_class(body: str, skeleton: str, error: json.JSONDecodeError) -> str | None:
    if error.msg == "Extra data" and body.startswith("{"):
        return "wrong_close_tag" if _WRONG_CLOSE_RE.search(body[error.pos :]) else "trailing_after_json"
    if skeleton.count("{") - skeleton.count("}") == 1 and '"' not in skeleton and body.startswith("{") and body.endswith("}"):
        return "missing_outer_brace"
    return None

def _syntax_class(body: str, skeleton: str, error: json.JSONDecodeError, code: str) -> str:
    if (early := _tail_or_brace_class(body, skeleton, error)) is not None:
        return early
    if code in {"invalid_escape", "unterminated_string"}:
        return code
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

def _json_error_code(error: json.JSONDecodeError) -> str:
    """В журнал попадают только фиксированные коды, без текста ошибки."""
    if "escape" in error.msg:
        return "invalid_escape"
    if error.msg.startswith("Unterminated string"):
        return "unterminated_string"
    if error.msg == "Extra data":
        return "extra_data"
    if error.msg.endswith("delimiter"):
        return "expecting_delimiter"
    if error.msg == "Expecting value":
        return "expecting_value"
    return "other_json_error"


def _structure(body: str) -> tuple[str, bool]:
    """Оставляет вне строк только структурный текст и маркер незакрытой строки."""
    string_ctrl = False

    def remove_string(match: re.Match[str]) -> str:
        nonlocal string_ctrl
        if not string_ctrl:
            string_ctrl = _STRING_CTRL_RE.search(body, match.start(), match.end()) is not None
        return "" if match.group(1) else '"'

    skeleton = _JSON_STRING_RE.sub(remove_string, body)
    return skeleton, string_ctrl or _OUTSIDE_CTRL_RE.search(skeleton) is not None


def _diagnose_json(body: str, skeleton: str) -> tuple[str, str, int]:
    """Класс блока, ограниченный код ошибки и позиция за один разбор JSON."""
    try:
        parsed = loads_strict_no_dups(body)
    except DuplicateJsonKeyError:
        return "duplicate_key", "duplicate_key", -1
    except json.JSONDecodeError as exc:
        code = _json_error_code(exc)
        return _syntax_class(body, skeleton, exc, code), code, exc.pos
    except RecursionError:
        return "other_syntax", "recursion_error", -1
    except ValueError:
        return "other_syntax", "other_json_error", -1
    return _envelope_class(parsed), "none", -1


def _block_body(raw_block: str) -> str:
    body = raw_block.strip()
    if body.startswith(("```", "~~~")):
        newline = body.find("\n")
        body = body[newline + 1 :] if newline != -1 else body[3:]
    return body.strip().removesuffix("```").removesuffix("~~~").strip()


def classify_malformed_block(raw_block: str, *, err_pos: int | None = None) -> str:
    """Детерминированный класс синтаксиса или конверта блока (не намерения модели)."""
    del err_pos
    body = _block_body(raw_block)
    skeleton, _ = _structure(raw_block)
    return _diagnose_json(body, skeleton)[0]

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

def _bool_flag(value: bool | None) -> str:
    return _MISSING if value is None else ("on" if value else "off")

def format_tool_tag_telemetry_suffix(
    *, cutoff_enabled: bool | None = None, tail_scan_enabled: bool | None = None,
    repair_enabled: bool | None = None, calls_count: int | None = None,
) -> str:
    """Безопасный контекст отказа служебного тега без содержимого потока."""
    context = current_tool_block_telemetry.get()
    effective_repair = context.repair_enabled if repair_enabled is None else repair_enabled
    declared_sha = _usable(context.head_sha)
    head_sha = _PROCESS_HEAD_SHA() if declared_sha is None else _field(declared_sha)
    calls = _MISSING if calls_count is None else str(calls_count)
    return (f"adapter={_field(context.adapter)} model={_field(context.model)} "
            f"req_id={_resolve_req_id(context.req_id)} repair={_bool_flag(effective_repair)} "
            f"cutoff={_bool_flag(cutoff_enabled)} tail_scan={_bool_flag(tail_scan_enabled)} "
            f"calls={calls} head_sha={head_sha}")

def format_malformed_telemetry_suffix(
    raw_block: str, *, err_pos: int | None = None, err_class: str | None = None,
    diagnostics: bool = True, repair_enabled: bool | None = None,
) -> str:
    """Метаданные отказа без содержимого блока, аргументов и текста исключения."""
    context = current_tool_block_telemetry.get()
    body = _block_body(raw_block)
    # До strip: управляющий символ может завершать оборванную строку.
    skeleton, has_ctrl = _structure(raw_block)
    cls, code, pos = _diagnose_json(body, skeleton)
    if err_class is not None:
        cls = err_class
    details = ""
    if diagnostics:
        if type(err_pos) is int and 0 <= err_pos <= len(raw_block):
            pos = err_pos
        elif pos >= 0:
            pos += raw_block.find(body)
        braces = skeleton.count("{") - skeleton.count("}")
        brackets = skeleton.count("[") - skeleton.count("]")
        details = (f" json_err={code} err_pos={pos} brace_bal={braces}"
                   f" bracket_bal={brackets} has_ctrl={str(has_ctrl).lower()}")
    digest = hashlib.sha256(raw_block.encode("utf-8", "replace")).hexdigest()[:_SHA8_LEN]
    effective_repair = context.repair_enabled if repair_enabled is None else repair_enabled
    repair = _bool_flag(effective_repair)
    declared_sha = _usable(context.head_sha)
    head_sha = _PROCESS_HEAD_SHA() if declared_sha is None else _field(declared_sha)
    return (f"class={_field(cls)} block_sha8={digest} adapter={_field(context.adapter)} "
            f"model={_field(context.model)} req_id={_resolve_req_id(context.req_id)} repair={repair} head_sha={head_sha}{details}")
