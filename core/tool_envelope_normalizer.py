"""Schema-driven нормализация конвертов вызова инструментов (без I/O, O(N))."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TypeAlias, cast

from core.tool_schema_subset import normalize_tool_schemas, validate_schema_subset

JsonSchema: TypeAlias = Mapping[str, object]

OPERATIONS_LEGACY_NAME_ENV = "BRIDGE_OPERATIONS_LEGACY_NAME_ENABLED"
FLAT_LIFT_ENV = "BRIDGE_TOOL_FLAT_LIFT_ENABLED"
OPERATIONS_MAX_BRANCHES_ENV = "BRIDGE_OPERATIONS_UNION_MAX_BRANCHES"

_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_ALLOWED_ITEMS_META: frozenset[str] = frozenset({"description", "title", "$comment"})
_DEFAULT_MAX_BRANCHES = 32
_MAX_BRANCHES_LIMIT = 256
_STRUCTURAL_TAGS: tuple[str, ...] = ("</tool>", "<tool_call>", "</tool_call>")


def _flag_enabled(key: str, env: Mapping[str, str] | None) -> bool:
    """Флаг включён по умолчанию; любое неизвестное непустое значение выключает его (fail-closed)."""
    source: Mapping[str, str] = os.environ if env is None else env
    raw = source.get(key, "").strip().lower()
    return raw == "" or raw in _TRUTHY


def is_operations_legacy_name_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Разрешено ли legacy-поле `name` рядом со схемой `operations`."""
    return _flag_enabled(OPERATIONS_LEGACY_NAME_ENV, env)


def is_flat_lift_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Разрешён ли подъём плоского конверта в `arguments`."""
    return _flag_enabled(FLAT_LIFT_ENV, env)


def get_operations_union_max_branches(env: Mapping[str, str] | None = None) -> int:
    """Лимит веток union в `operations.items`, зажатый в [1, 256]."""
    source: Mapping[str, str] = os.environ if env is None else env
    try:
        value = int(source.get(OPERATIONS_MAX_BRANCHES_ENV, "").strip())
    except ValueError:
        return _DEFAULT_MAX_BRANCHES
    return max(1, min(_MAX_BRANCHES_LIMIT, value))


def _has_unsafe_name_chars(value: str) -> bool:
    """Есть ли в имени разделители путей, угловые скобки или управляющие символы."""
    return (
        any(ch in "/\\<>" or ord(ch) < 32 for ch in value)
        or value.strip() in {".", ".."}
    )


def has_structural_tag(raw: str) -> bool:
    """Ищет структурные теги вне JSON-строк за один проход."""
    in_string = False
    escaped = False
    for index, ch in enumerate(raw):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "<" and raw.startswith(_STRUCTURAL_TAGS, index):
            return True
    return False


def _as_mapping(value: object) -> Mapping[str, object] | None:
    """Сужает произвольное значение до отображения."""
    if isinstance(value, Mapping):
        return cast("Mapping[str, object]", value)
    return None


def _has_nested_tool_envelope(
    args: Mapping[str, object], schemas: Mapping[str, JsonSchema]
) -> bool:
    """Похожи ли аргументы на вложенный конверт вызова инструмента."""
    if "arguments" in args:
        return True
    for value in args.values():
        if isinstance(value, dict):
            inner = cast("dict[str, object]", value)
            name = inner.get("name")
            if "arguments" in inner and isinstance(name, str) and name in schemas:
                return True
    return False


def allows_operations_nested_name(
    top_name: str,
    arguments: Mapping[str, object],
    tool_schemas: object,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Допустимо ли поле `name` в аргументах по веткам `operations.items`."""
    if not is_operations_legacy_name_enabled(env):
        return False
    schemas = normalize_tool_schemas(tool_schemas)
    if schemas is None or top_name not in schemas:
        return False
    if "name" not in arguments or "arguments" in arguments or "operations" in arguments:
        return False
    nested = arguments["name"]
    if not isinstance(nested, str) or not nested.strip():
        return False
    if nested in schemas or nested.strip() in schemas or _has_unsafe_name_chars(nested):
        return False

    props = _as_mapping(schemas[top_name].get("properties"))
    if props is None or "name" in props:
        return False
    ops = _as_mapping(props.get("operations"))
    if ops is None or ops.get("type") != "array":
        return False
    items = _as_mapping(ops.get("items"))
    if items is None:
        return False
    union_keys = [key for key in ("anyOf", "oneOf") if key in items]
    if len(union_keys) != 1:
        return False
    union_key = union_keys[0]
    if set(items) - {union_key, *_ALLOWED_ITEMS_META}:
        return False
    raw_branches = items[union_key]
    if not isinstance(raw_branches, list):
        return False
    branches = cast("list[object]", raw_branches)
    if not 1 <= len(branches) <= get_operations_union_max_branches(env):
        return False

    is_one_of = union_key == "oneOf"
    matched = 0
    for raw_branch in branches:
        branch = _as_mapping(raw_branch)
        if branch is None or branch.get("type") != "object":
            if is_one_of:
                return False
            continue
        bprops = _as_mapping(branch.get("properties"))
        if bprops is None:
            if is_one_of:
                return False
            continue
        name_prop = _as_mapping(bprops.get("name"))
        if name_prop is None or name_prop.get("type") != "string":
            if is_one_of:
                return False
            continue
        check = validate_schema_subset(
            dict(arguments), cast("dict[str, object]", branch)
        )
        # Для oneOf непроверенная ветка закрывает исключение (fail-closed).
        if not check.supported:
            if is_one_of:
                return False
            continue
        if not set(arguments) <= set(bprops):
            if is_one_of and branch.get("additionalProperties", True) is not False:
                return False
            continue
        if check.valid:
            matched += 1
    return matched >= 1 if not is_one_of else matched == 1


def lift_flat_envelope(
    obj: object,
    tail: str,
    tool_schemas: object,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, object] | None:
    """Переносит плоские поля конверта в `arguments`, если это подтверждает схема."""
    if not is_flat_lift_enabled(env):
        return None
    # Допускается не более одной лишней закрывающей скобки.
    if tail.strip(" \t\r\n") not in ("", "}"):
        return None
    if not isinstance(obj, dict):
        return None
    raw_obj = cast("dict[str, object]", obj)
    if "arguments" in raw_obj or "name" not in raw_obj:
        return None
    name = raw_obj["name"]
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        return None
    if _has_unsafe_name_chars(name):
        return None
    schemas = normalize_tool_schemas(tool_schemas)
    if schemas is None or name not in schemas:
        return None
    schema = schemas[name]
    props = _as_mapping(schema.get("properties"))
    if props is None or "name" in props:
        return None

    args: dict[str, object] = {k: v for k, v in raw_obj.items() if k != "name"}
    call_id: str | None = None
    if "id" in args and "id" not in props:
        raw_id = args.pop("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return None
        call_id = raw_id
    if not args or _has_nested_tool_envelope(args, schemas):
        return None
    if set(args) - set(props):
        return None
    check = validate_schema_subset(args, schema)
    if not (check.supported and check.valid):
        return None
    if call_id is None:
        return {"name": name, "arguments": args}
    return {"id": call_id, "name": name, "arguments": args}
