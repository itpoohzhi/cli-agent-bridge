"""Строгая проверка подмножества JSON Schema для аргументов инструмента."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from typing import cast

type JsonSchema = Mapping[str, object]

_LIMITS = ("minLength", "maxLength", "minItems", "maxItems")
_BOUNDS = ("minimum", "maximum")
_KEYWORDS = {"type", "properties", "required", "enum", "items", "additionalProperties", *_LIMITS, *_BOUNDS}
_TYPES = {"object": Mapping, "string": str, "integer": int, "number": float,
          "boolean": bool, "array": list, "null": type(None)}


@dataclass(frozen=True, slots=True)
class SchemaCheckResult:
    """Поддерживается ли схема и прошло ли значение её проверку."""

    supported: bool
    valid: bool
    reason: str


def _mapping(value: object) -> JsonSchema | None:
    if isinstance(value, Mapping) and all(isinstance(k, str) for k in value):
        return cast("JsonSchema", value)
    return None


def normalize_tool_schemas(raw: object) -> dict[str, JsonSchema] | None:
    """Преобразует каталог схем или список OpenAI tools в отображение имя → parameters."""
    result: dict[str, JsonSchema] = {}
    if isinstance(raw, Mapping):
        entries = cast("Mapping[object, object]", raw).items()
    elif isinstance(raw, list):
        definitions: list[tuple[object, object]] = []
        for item in cast("list[object]", raw):
            tool = _mapping(item)
            if tool is None or tool.get("type") != "function":
                return None
            function = _mapping(tool.get("function"))
            if function is None:
                return None
            definitions.append((function.get("name"), function.get("parameters")))
        entries = definitions
    else:
        return None
    for name, parameters in entries:
        schema = _mapping(parameters)
        if not isinstance(name, str) or not name.strip() or name in result or schema is None:
            return None
        result[name] = schema
    return result


def _number(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _json_value(value: object) -> bool:
    if isinstance(value, Mapping):
        obj = _mapping(value)
        return obj is not None and all(_json_value(item) for item in obj.values())
    if isinstance(value, list):
        return all(_json_value(item) for item in cast("list[object]", value))
    return value is None or isinstance(value, (str, bool)) or _number(value)


def _schema_issue(raw: object) -> str | None:
    schema = _mapping(raw)
    if schema is None:
        return "invalid_schema"
    if schema.keys() - _KEYWORDS:
        return "unsupported_keyword"
    kind, required, choices = schema.get("type"), schema.get("required"), schema.get("enum")
    if "type" in schema and (not isinstance(kind, str) or kind not in _TYPES):
        return "unsupported_type"
    if "required" in schema and (
        not isinstance(required, list) or not all(isinstance(key, str) for key in required)
        or len(set(required)) != len(required)
    ):
        return "invalid_required"
    if "enum" in schema and (not isinstance(choices, list) or not choices or not _json_value(choices)):
        return "invalid_enum"
    for key in schema.keys() & set(_LIMITS):
        bound = schema[key]
        if type(bound) is not int or bound < 0:
            return "invalid_length_bound"
    if any(not _number(schema[key]) for key in schema.keys() & set(_BOUNDS)):
        return "invalid_numeric_bound"
    children: list[object] = []
    if "properties" in schema:
        props = _mapping(schema["properties"])
        if props is None:
            return "invalid_properties"
        children.extend(props.values())
    if "items" in schema:
        children.append(schema["items"])
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        children.append(schema["additionalProperties"])
    return next((issue for child in children if (issue := _schema_issue(child))), None)


def _json_equal(left: object, right: object) -> bool:
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    return left == right


def _matches_type(value: object, kind: str) -> bool:
    if kind == "integer":
        return type(value) is int or (type(value) is float and value.is_integer())
    if kind == "number":
        return _number(value)
    return isinstance(value, _TYPES[kind])


def _in_bounds(value: int | float, schema: JsonSchema, lower: str, upper: str) -> bool:
    return (lower not in schema or value >= cast("int | float", schema[lower])) and (
        upper not in schema or value <= cast("int | float", schema[upper])
    )


def _matches_object(value: JsonSchema, schema: JsonSchema) -> bool:
    if any(key not in value for key in cast("list[str]", schema.get("required", []))):
        return False
    props = cast("Mapping[str, JsonSchema]", schema.get("properties", {}))
    additional = cast("JsonSchema | bool", schema.get("additionalProperties", True))
    for key, item in value.items():
        rule = props.get(key, additional)
        if rule is False or (rule is not True and not _matches(item, rule)):
            return False
    return True


def _matches(value: object, schema: JsonSchema) -> bool:
    if "type" in schema and not _matches_type(value, cast("str", schema["type"])):
        return False
    if "enum" in schema and not any(_json_equal(value, item) for item in cast("list[object]", schema["enum"])):
        return False
    if isinstance(value, Mapping):
        return _matches_object(cast("JsonSchema", value), schema)
    if isinstance(value, list):
        return _in_bounds(len(value), schema, "minItems", "maxItems") and (
            "items" not in schema or all(_matches(item, cast("JsonSchema", schema["items"])) for item in value)
        )
    if isinstance(value, str):
        return _in_bounds(len(value), schema, "minLength", "maxLength")
    return not _number(value) or _in_bounds(cast("int | float", value), schema, "minimum", "maximum")


def validate_schema_subset(value: object, schema: object) -> SchemaCheckResult:
    """Проверяет всё дерево схемы, затем значение по поддержанным ограничениям."""
    try:
        if issue := _schema_issue(schema):
            return SchemaCheckResult(False, False, issue)
        valid = _json_value(value) and _matches(value, cast("JsonSchema", schema))
    except RecursionError:
        return SchemaCheckResult(False, False, "nesting_too_deep")
    return SchemaCheckResult(True, valid, "ok" if valid else "schema_mismatch")
