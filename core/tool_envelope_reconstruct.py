"""Строгая реконструкция одного ограниченного блока без исправления его содержимого."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Literal, cast

from core import tool_call_envelope as envelope
from core.tool_brace_boundary_repair import is_early_arguments_close_shape
from core.tool_schema_subset import normalize_tool_schemas, validate_schema_subset
from core.tool_tail_contract import DEFAULT_MAX_EXTRA_BRACES, parse_object_with_allowed_tail


@dataclass(frozen=True, slots=True)
class ReconstructionResult:
    """Только not_applicable допускает продолжение обычного разбора."""

    outcome: Literal["not_applicable", "reject", "accept"]
    call: dict[str, object] | None = None
    reason: str = ""


def _parameters(entry: object) -> object:
    if not isinstance(entry, dict):
        return entry
    tool = cast("dict[str, object]", entry)
    function = tool.get("function")
    if isinstance(function, dict):
        return cast("dict[str, object]", function).get("parameters")
    if "name" in tool and isinstance(tool.get("parameters"), dict):
        return tool["parameters"]
    return tool


def envelope_schemas(tool_schemas: object) -> object:
    """Одинаковое представление схем для строгого разбора и реконструкции."""
    if not isinstance(tool_schemas, dict):
        return tool_schemas
    entries = cast("dict[str, object]", tool_schemas)
    return {key: _parameters(value) for key, value in entries.items()}


def _schema_failure(name: str, arguments: dict[str, object], tool_schemas: object) -> str:
    schemas = normalize_tool_schemas(tool_schemas)
    if schemas is None or name not in schemas:
        return "undeclared_tool"
    schema = schemas[name]
    props = schema.get("properties")
    if schema.get("type") != "object" or not isinstance(props, Mapping):
        return "missing_properties"
    # При отсутствии additionalProperties сами замыкаем список параметров.
    if schema.get("additionalProperties", False) is not False:
        return "open_schema"
    if arguments.keys() - props.keys():
        return "undeclared_argument"
    check = validate_schema_subset(arguments, schema)
    return "" if check.valid else check.reason


def _identity_failure(call: dict[str, object], arguments: dict[str, object]) -> str:
    if arguments.get("name", call["name"]) != call["name"]:
        return "name_conflict"
    if "id" in call:
        identifier = call["id"]
        if not isinstance(identifier, str) or not identifier.strip():
            return "invalid_id"
        if arguments.get("id", identifier) != identifier:
            return "id_conflict"
    return ""


def _candidate_failure(call: dict[str, object], tool_schemas: object) -> str:
    if tuple(call) not in (("arguments", "id", "name"), ("arguments", "name")):
        return "invalid_suffix"
    name, arguments = call["name"], call["arguments"]
    if not isinstance(name, str) or not name or name.strip() != name:
        return "invalid_name"
    if envelope._path_like(name):
        return "path_as_name"
    if not isinstance(arguments, dict):
        return "arguments_not_object"
    args = cast("dict[str, object]", arguments)
    return _identity_failure(call, args) or _schema_failure(name, args, tool_schemas)


def _wrap_arguments(raw: str, tool_schemas: object) -> ReconstructionResult:
    # Первый объект уже завершён. Строгий декодер проверяет запятую на границе
    # токенов, весь суффикс и единственную конечную скобку без обрезки хвоста.
    try:
        call = cast("dict[str, object]", envelope._load_original('{"arguments":' + raw))
    except envelope._DuplicateKey:
        return ReconstructionResult("reject", reason="duplicate_key")
    except envelope._NonFiniteNumber:
        return ReconstructionResult("reject", reason="non_finite_number")
    except (ValueError, RecursionError):
        return ReconstructionResult("reject", reason="invalid_suffix")
    if reason := _candidate_failure(call, tool_schemas):
        return ReconstructionResult("reject", reason=reason)
    return ReconstructionResult("accept", call, "trailing_after_json")


def iter_structural_tags(raw: str, tags: tuple[str, ...]) -> Iterator[int]:
    """Позиции тегов вне строк JSON для проверки и разбиения блока."""
    in_string = escaped = False
    for index, char in enumerate(raw):
        if escaped:
            escaped = False
        elif in_string and char == "\\":
            escaped = True
        elif char == '"':
            in_string = not in_string
        elif not in_string and char == "<" and raw.startswith(tags, index):
            yield index


def _has_structural_tag(raw: str) -> bool:
    tags = ("</tool>", "<tool_call>", "</tool_call>")
    return next(iter_structural_tags(raw, tags), None) is not None


def _is_strict_extra_braces_envelope(raw: str) -> bool:
    """True only for a valid strict JSON tool envelope with allowed trailing ``}`` noise."""
    parsed = parse_object_with_allowed_tail(
        raw, max_extra_braces=DEFAULT_MAX_EXTRA_BRACES, strict=True
    )
    if not parsed.ok or parsed.obj is None or parsed.tail_kind != "extra_braces":
        return False
    name = parsed.obj.get("name")
    arguments = parsed.obj.get("arguments")
    if not isinstance(name, str) or not name.strip() or not isinstance(arguments, dict):
        return False
    args = cast("dict[str, object]", arguments)
    return not envelope._path_like(name) and not _identity_failure(parsed.obj, args)


def reconstruct_tool_call(
    raw: str, tool_schemas: object = None, *, enabled: bool = False,
    json_repair_enabled: bool = False, v2_enabled: bool = False,
) -> ReconstructionResult:
    """Восстановить только пропущенный префикс перед объектом аргументов."""
    if enabled is not True or json_repair_enabled is not True or v2_enabled is not False:
        return ReconstructionResult("not_applicable")
    schemas = envelope_schemas(tool_schemas)
    # Классификатор читает исходный блок с object_pairs_hook и parse_constant.
    # Для целого объекта решение о hoist остаётся у прежнего флага парсера.
    verdict = envelope.extract_tool_call_name_strict(raw, tool_schemas=schemas)
    if (
        verdict.kind is envelope.EnvelopeKind.STANDARD and verdict.reason == "flat_lift"
        and verdict.name is not None and verdict.arguments is not None
    ):
        return ReconstructionResult("accept", {"name": verdict.name, "arguments": verdict.arguments}, "flat_lift")
    if verdict.reason in ("trailing_after_json", "other_syntax") and _has_structural_tag(raw):
        return ReconstructionResult("reject", reason="wrong_close_tag")
    if verdict.reason == "trailing_after_json":
        wrapped = _wrap_arguments(raw, schemas)
        if wrapped.outcome == "accept":
            return wrapped
        if wrapped.reason == "invalid_suffix" and _is_strict_extra_braces_envelope(raw):
            return ReconstructionResult("not_applicable")
        if is_early_arguments_close_shape(raw) and wrapped.reason in {
            "invalid_suffix", "undeclared_argument", "undeclared_tool", "schema_mismatch", "missing_required",
        }:
            return ReconstructionResult("not_applicable")
        return wrapped
    if verdict.reason in {
        "root_not_object", "duplicate_key", "non_finite_number", "path_as_name", "top_nested_name_conflict",
    }:
        return ReconstructionResult("reject", reason=verdict.reason)
    return ReconstructionResult("not_applicable")
