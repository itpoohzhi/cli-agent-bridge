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
from functools import cache
from typing import Final, cast

from core.log_redaction import mask_credential_context

_HEAD_SHA_ENV: Final[str] = "BRIDGE_GIT_HEAD_SHA"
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
current_tool_block_telemetry: ContextVar[ToolBlockTelemetryContext] = ContextVar(
    "current_tool_block_telemetry", default=_UNBOUND
)


@contextmanager
def bind_tool_block_telemetry(
    *, adapter: str = "-", model: str = "-", req_id: str = "-",
    repair_enabled: bool | None = None, head_sha: str = "-",
) -> Iterator[ToolBlockTelemetryContext]:
    """Привязывает контекст телеметрии на время блока `with`."""
    context = ToolBlockTelemetryContext(adapter, model, req_id, repair_enabled, head_sha)
    token = current_tool_block_telemetry.set(context)
    try:
        yield context
    finally:
        current_tool_block_telemetry.reset(token)


def _syntax_class(body: str, error: json.JSONDecodeError | None) -> str:
    skeleton = _JSON_STRING_RE.sub(lambda m: "" if m.group(1) else '"', body)
    if error is not None and error.msg == "Extra data" and body.startswith("{"):
        tail = body[error.pos :]
        return "wrong_close_tag" if _WRONG_CLOSE_RE.search(tail) else "trailing_after_json"
    depth = skeleton.count("{") - skeleton.count("}")
    if depth == 1 and '"' not in skeleton and body.startswith("{") and body.endswith("}"):
        return "missing_outer_brace"
    if error is not None and "escape" in error.msg:
        return "invalid_escape"
    if error is not None and error.msg.startswith("Unterminated string"):
        return "unterminated_string"
    if _WRONG_CLOSE_RE.search(skeleton):
        return "wrong_close_tag"
    if body.startswith('"arguments"') or (not body.startswith("{") and '"name"' in body):
        return "lost_prefix"
    return "other_syntax"


def classify_malformed_block(raw_block: str, *, err_pos: int | None = None) -> str:
    """Детерминированный класс синтаксической формы блока (не намерения модели)."""
    del err_pos  # класс определяется только по самому блоку
    body = raw_block.strip()
    if body.startswith(("```", "~~~")):
        newline = body.find("\n")
        body = body[newline + 1 :] if newline != -1 else body[3:]
    body = body.strip().removesuffix("```").removesuffix("~~~").strip()
    error: json.JSONDecodeError | None = None
    try:
        _ = loads_strict_no_dups(body)
    except DuplicateJsonKeyError:
        return "duplicate_key"
    except json.JSONDecodeError as exc:
        error = exc
    except (ValueError, RecursionError):
        return "other_syntax"
    return _syntax_class(body, error)


@cache
def resolve_head_sha() -> str:
    """SHA сборки из env (кэш на процесс); без subprocess на горячем пути."""
    return _field(os.environ.get(_HEAD_SHA_ENV, "").strip())


def _field(value: str) -> str:
    return _UNSAFE_VALUE_RE.sub("_", mask_credential_context(value)) or "-"


def format_malformed_telemetry_suffix(
    raw_block: str, *, err_pos: int | None = None, err_class: str | None = None
) -> str:
    """`class=… block_sha8=… adapter=… model=… req_id=… repair=… head_sha=…`."""
    context = current_tool_block_telemetry.get()
    cls = classify_malformed_block(raw_block, err_pos=err_pos) if err_class is None else err_class
    digest = hashlib.sha256(raw_block.encode("utf-8", "replace")).hexdigest()[:8]
    repair = "-" if context.repair_enabled is None else ("on" if context.repair_enabled else "off")
    head_sha = resolve_head_sha() if context.head_sha == "-" else _field(context.head_sha)
    return (
        f"class={_field(cls)} block_sha8={digest} adapter={_field(context.adapter)} "
        f"model={_field(context.model)} req_id={_field(context.req_id)} "
        f"repair={repair} head_sha={head_sha}"
    )
