"""Строгая классификация исходного JSON-конверта вызова инструмента."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from math import isfinite
from typing import Never, cast

from core.tool_envelope_normalizer import allows_operations_nested_name, has_structural_tag, lift_flat_envelope
from core.tool_tail_contract import parse_object_with_allowed_tail
from core.tool_schema_subset import JsonSchema, normalize_tool_schemas, validate_schema_subset


class EnvelopeKind(str, Enum):
    """Исход проверки формы и однозначности вызова."""

    STANDARD = "standard"
    HOISTED = "hoisted"
    NAME_CONFLICT = "name_conflict"
    WRONG_ENVELOPE_ARGS_ONLY = "wrong_envelope_args_only"
    WRONG_ENVELOPE_PATH_AS_NAME = "wrong_envelope_path_as_name"
    WRONG_ENVELOPE_OTHER = "wrong_envelope_other"
    NON_OBJECT_JSON = "non_object_json"
    INVALID_SYNTAX = "invalid_syntax"


@dataclass(frozen=True, slots=True)
class EnvelopeVerdict:
    """Итог классификации; имя и аргументы доступны только для допустимого вызова."""

    kind: EnvelopeKind
    name: str | None
    arguments: dict[str, object] | None
    reason: str
    telemetry_class: str


def _reject(kind: EnvelopeKind, reason: str, *, telemetry_class: str | None = None) -> EnvelopeVerdict:
    return EnvelopeVerdict(kind, None, None, reason, telemetry_class or kind.value)


class _DuplicateKey(ValueError):
    """Повтор ключа в объекте JSON."""


class _NonFiniteNumber(ValueError):
    """Число не имеет конечного представления."""


def _object_without_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _reject_constant(_token: str) -> Never:
    raise _NonFiniteNumber


def _finite_float(token: str) -> float:
    value = float(token)
    if not isfinite(value):
        raise _NonFiniteNumber
    return value


def _load_original(raw: str) -> object:
    return cast("object", json.loads(
        raw, object_pairs_hook=_object_without_duplicates,
        parse_constant=_reject_constant, parse_float=_finite_float,
    ))


def _nonempty_name(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def extract_tool_call_name(obj: Mapping[str, object]) -> str | None:
    """Извлекает имя по прежним правилам для совместимого вызова парсера."""
    if "name" in obj:
        name = _nonempty_name(obj["name"])
        return name.strip() if name is not None else None
    for alias in ("tool", "action", "tool_name"):
        if (name := _nonempty_name(obj.get(alias))) is not None:
            return name.strip()
    return None


def _path_like(name: str) -> bool:
    return "/" in name or "\\" in name or name.strip() in {".", ".."}


def _name_conflicts(
    top_name: str, arguments: dict[str, object], tool_schemas: object,
) -> bool:
    nested = _nonempty_name(arguments["name"])
    if nested is None:
        return True
    if tool_schemas is None:
        return nested != top_name
    schemas = normalize_tool_schemas(tool_schemas)
    if schemas is None or (nested != top_name and nested in schemas):
        return True
    schema = schemas.get(top_name)
    if schema is None:
        return True
    props = schema.get("properties")
    declaration = cast("JsonSchema", props).get("name") if isinstance(props, Mapping) else None
    if not isinstance(declaration, Mapping):
        return not allows_operations_nested_name(top_name, arguments, schemas)
    return (
        declaration.get("type") != "string"
        or not validate_schema_subset(arguments, schema).valid
    )


def _rival_schema_failure(
    candidate: str, arguments: dict[str, object], schemas: Mapping[str, JsonSchema],
) -> str | None:
    for name, rival in schemas.items():
        if name == candidate:
            continue
        check = validate_schema_subset(arguments, rival)
        if not check.supported:
            return "unsupported_rival_schema"
        if check.valid:
            return "matching_rival_schema"
    return None


def _hoist_failure(
    candidate: str, arguments: dict[str, object], rest: dict[str, object], tool_schemas: object,
) -> str | None:
    schemas = normalize_tool_schemas(tool_schemas)
    if schemas is None or candidate not in schemas:
        return "undeclared_tool"
    schema = schemas[candidate]
    props = schema.get("properties")
    if not isinstance(props, Mapping) or "name" in props or schema.get("additionalProperties") is True:
        return "ambiguous_target_schema"
    if rest.keys() - props.keys():
        return "undeclared_argument"
    check = validate_schema_subset(rest, schema)
    if not check.valid:
        return check.reason
    return _rival_schema_failure(candidate, arguments, schemas)


def _args_only(arguments: dict[str, object], tool_schemas: object, hoist_enabled: bool) -> EnvelopeVerdict:
    kind = EnvelopeKind.WRONG_ENVELOPE_ARGS_ONLY
    candidate = _nonempty_name(arguments.get("name"))
    if candidate is not None and _path_like(candidate):
        return _reject(EnvelopeKind.WRONG_ENVELOPE_PATH_AS_NAME, "path_as_name")
    if not hoist_enabled:
        return _reject(kind, "hoist_disabled")
    if candidate is None:
        return _reject(kind, "invalid_nested_name")
    rest = {key: value for key, value in arguments.items() if key != "name"}
    if reason := _hoist_failure(candidate, arguments, rest, tool_schemas):
        return _reject(kind, reason)
    return EnvelopeVerdict(EnvelopeKind.HOISTED, candidate, rest, "ok", EnvelopeKind.HOISTED.value)


def _extract_target(obj: dict[str, object]) -> tuple[str | None, dict[str, object] | None]:
    # Защита действует и для форм, которые может принять прежний парсер.
    function = obj.get("function")
    target = cast("dict[str, object]", function) if "name" not in obj and isinstance(function, dict) else obj
    top_name = _nonempty_name(target["name"]) if "name" in target else extract_tool_call_name(target)
    raw_arguments = target.get("arguments")
    if not isinstance(raw_arguments, dict):
        return top_name, None
    return top_name, cast("dict[str, object]", raw_arguments)


def _top_name_rejection(
    top_name: str, arguments: dict[str, object], tool_schemas: object, conflict_guard_enabled: bool,
) -> EnvelopeVerdict | None:
    if conflict_guard_enabled and "name" in arguments and _name_conflicts(top_name, arguments, tool_schemas):
        return _reject(EnvelopeKind.NAME_CONFLICT, "top_nested_name_conflict")
    if _path_like(top_name):
        return _reject(EnvelopeKind.WRONG_ENVELOPE_PATH_AS_NAME, "path_as_name")
    return None


def _flat_lift_verdict(lifted: Mapping[str, object]) -> EnvelopeVerdict:
    return EnvelopeVerdict(
        EnvelopeKind.STANDARD, cast("str", lifted["name"]), cast("dict[str, object]", lifted["arguments"]),
        "flat_lift", EnvelopeKind.STANDARD.value,
    )


def _classify_object(
    obj: dict[str, object], tool_schemas: object, hoist_enabled: bool, conflict_guard_enabled: bool,
) -> EnvelopeVerdict:
    other = EnvelopeKind.WRONG_ENVELOPE_OTHER
    top_name, arguments = _extract_target(obj)
    if arguments is None:
        if "arguments" not in obj and "name" in obj:
            lifted = lift_flat_envelope(obj, "", tool_schemas)
            if lifted is not None:
                return _flat_lift_verdict(lifted)
        return _reject(other, "arguments_not_object")
    if top_name is not None and (rej := _top_name_rejection(top_name, arguments, tool_schemas, conflict_guard_enabled)) is not None:
        return rej
    if "name" in obj:
        if top_name is None:
            return _reject(other, "invalid_top_name")
        return EnvelopeVerdict(EnvelopeKind.STANDARD, top_name, arguments, "ok", EnvelopeKind.STANDARD.value)
    if obj.keys() == {"arguments"}:
        return _args_only(arguments, tool_schemas, hoist_enabled)
    return _reject(other, "nonstandard_envelope")


def extract_tool_call_name_strict(
    raw: str, *, tool_schemas: object = None, hoist_enabled: bool = False,
    conflict_guard_enabled: bool = True,
) -> EnvelopeVerdict:
    """Классифицирует исходный JSON; вызывающий слой преобразует конфликт в 502."""
    invalid = EnvelopeKind.INVALID_SYNTAX
    try:
        parsed = _load_original(raw)
    except _DuplicateKey:
        return _reject(invalid, "duplicate_key", telemetry_class="duplicate_key")
    except _NonFiniteNumber:
        return _reject(invalid, "non_finite_number", telemetry_class="other_syntax")
    except json.JSONDecodeError as error:
        reason = "trailing_after_json" if error.msg == "Extra data" else "other_syntax"
        if error.msg == "Extra data" and not has_structural_tag(raw):
            tail_parsed = parse_object_with_allowed_tail(raw, max_extra_braces=1, strict=True)
            if (
                tail_parsed.ok and tail_parsed.obj is not None and tail_parsed.tail_kind == "extra_braces"
                and "arguments" not in tail_parsed.obj
            ):
                tail_str = raw.lstrip(" \t\r\n")[tail_parsed.end_pos:]
                lifted = lift_flat_envelope(tail_parsed.obj, tail_str, tool_schemas)
                if lifted is not None:
                    return _flat_lift_verdict(lifted)
        return _reject(invalid, reason, telemetry_class=reason)
    except (ValueError, RecursionError):
        return _reject(invalid, "other_syntax", telemetry_class="other_syntax")
    if not isinstance(parsed, dict):
        return _reject(EnvelopeKind.NON_OBJECT_JSON, "root_not_object")
    obj = cast("dict[str, object]", parsed)
    return _classify_object(obj, tool_schemas, hoist_enabled, conflict_guard_enabled)
