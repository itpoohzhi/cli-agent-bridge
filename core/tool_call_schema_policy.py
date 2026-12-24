"""Чистая доменная политика схем, канонизации, лимитов и ошибок tool_calls."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal, TypeAlias, cast, final, override

from core.tool_turn_taxonomy import (
    ToolTurnErrorKind as ToolTurnErrorKind,
    ToolTurnErrorSpec as ToolTurnErrorSpec,
    build_tool_turn_error_body as build_tool_turn_error_body,
    classify_tool_turn_error as classify_tool_turn_error,
    classify_tool_turn_taxonomy as classify_tool_turn_taxonomy,
)

JsonMap: TypeAlias = Mapping[str, object]
MutableJsonMap: TypeAlias = dict[str, object]
LimitKind: TypeAlias = Literal["calls", "bytes"]

EXEC_SYNONYMS: frozenset[str] = frozenset(
    {"execute", "run_command", "shell", "terminal"}
)
EXEC_TOOL_FAMILY: frozenset[str] = EXEC_SYNONYMS | {"bash"}
_SHELL_METADATA_TOOLS: frozenset[str] = frozenset({"bash", "pwsh"})
_COMMAND_ALIASES: tuple[str, ...] = ("cmd", "CommandLine", "script")
_LEGACY_META_KEYS: tuple[str, ...] = ("summary", "toolSummary", "description")
_INTERNAL_SUMMARY_KEYS: tuple[str, ...] = ("summary", "toolSummary")
_UNRESOLVABLE_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "$ref",
        "anyOf",
        "oneOf",
        "allOf",
        "if",
        "then",
        "else",
        "dependentRequired",
        "dependentSchemas",
    }
)


@final
class ToolCallLimitExceededError(Exception):
    """Превышение лимита количества вызовов или байтового бюджета шага."""

    __slots__ = ("limit", "limit_kind", "observed")

    limit_kind: LimitKind
    observed: int
    limit: int

    @override
    def __init__(
        self,
        limit_kind: LimitKind,
        observed: int,
        limit: int,
        message: str = "",
    ) -> None:
        self.limit_kind = limit_kind
        self.observed = observed
        self.limit = limit
        text = message or (
            f"tool call limit exceeded ({limit_kind}): "
            f"observed {observed}, limit {limit}"
        )
        super().__init__(text)


def _as_map(value: object) -> JsonMap | None:
    return cast("JsonMap", value) if isinstance(value, Mapping) else None


def _as_stripped_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def resolve_parameters_schema(
    tool_name: str, tool_schemas: JsonMap | None
) -> MutableJsonMap | None:
    """Извлекает разрешимую JSON-схему ``parameters`` инструмента либо ``None``."""
    schemas = _as_map(tool_schemas)
    if not tool_name or schemas is None:
        return None
    schema_map = _as_map(schemas.get(tool_name))
    if schema_map is None:
        return None
    fn_map = _as_map(schema_map.get("function"))
    holder = fn_map if fn_map is not None else schema_map
    params_map = _as_map(holder.get("parameters"))
    if params_map is None or any(k in params_map for k in _UNRESOLVABLE_SCHEMA_KEYS):
        return None
    return dict(params_map)


def _declared_parameter_names(params: JsonMap) -> set[str]:
    declared: set[str] = set()
    props = _as_map(params.get("properties"))
    if props is not None:
        declared.update(props.keys())
    required = params.get("required")
    if isinstance(required, Sequence) and not isinstance(
        required, (str, bytes, bytearray)
    ):
        declared.update(item for item in required if isinstance(item, str))
    return declared


def _promote_summary_to_description(args: MutableJsonMap) -> None:
    current = args.get("description")
    if isinstance(current, str) and current.strip():
        return
    for key in ("toolSummary", "summary"):
        candidate = args.get(key)
        if isinstance(candidate, str) and candidate.strip():
            args["description"] = candidate
            return


def _has_tool_schema(schemas: JsonMap, target: str) -> bool:
    target_cf = target.casefold()
    return target in schemas or any(
        isinstance(cast("object", k), str) and k.casefold() == target_cf for k in schemas
    )


def _is_required_parameter(params: JsonMap, name: str) -> bool:
    req = params.get("required")
    return (
        isinstance(req, Sequence)
        and not isinstance(req, (str, bytes, bytearray))
        and name in req
    )


def _synthesize_command_description(args: JsonMap) -> str:
    command = _as_stripped_str(args.get("command"))
    first_line = (
        next((ln.strip() for ln in command.splitlines() if ln.strip()), "")
        if command
        else ""
    )
    normalized = " ".join(first_line.split())
    if not normalized:
        return "Execute shell command"
    return f"Run: {normalized[:69].rstrip() + '...' if len(normalized) > 72 else normalized}"


def strip_undeclared_bash_metadata(
    args: MutableJsonMap,
    tool_schemas: JsonMap | None,
    tool_name: str = "bash",
    *,
    synthesize_required_description: bool = False,
) -> None:
    """Применяет контракт F5 к ``summary``/``toolSummary``/``description`` (fail-conservative)."""
    params = None if tool_schemas is None else resolve_parameters_schema(tool_name, tool_schemas)
    if params is None or ("properties" not in params and "required" not in params):
        _promote_summary_to_description(args)
        for internal_key in _INTERNAL_SUMMARY_KEYS:
            _ = args.pop(internal_key, None)
        return
    declared = _declared_parameter_names(params)
    if "description" in declared:
        _promote_summary_to_description(args)
        if (
            synthesize_required_description
            and _is_required_parameter(params, "description")
            and not _as_stripped_str(args.get("description"))
        ):
            args["description"] = _synthesize_command_description(args)
    else:
        _ = args.pop("description", None)
    for internal_key in _INTERNAL_SUMMARY_KEYS:
        if internal_key not in declared:
            _ = args.pop(internal_key, None)


def resolve_exec_tool_name(
    name: str, schemas: JsonMap | None, *, fallback_to_bash_without_schema: bool = True
) -> str:
    """Сводит имя exec-семейства к объявленному клиентом (при неоднозначности не меняет)."""
    if name.casefold() not in EXEC_TOOL_FAMILY:
        return name
    if schemas is None:
        if fallback_to_bash_without_schema and name.casefold() in EXEC_SYNONYMS:
            return "bash"
        return name
    if _has_tool_schema(schemas, name):
        return name
    if _has_tool_schema(schemas, "bash"):
        return "bash"
    matches = [key for key in schemas if key.casefold() in EXEC_SYNONYMS]
    return matches[0] if len(matches) == 1 else name


def _promote_command_alias(args: MutableJsonMap) -> None:
    """Переносит первый присутствующий alias в ``command`` и удаляет все alias."""
    if "command" not in args:
        for alias in _COMMAND_ALIASES:
            if alias in args:
                args["command"] = args.pop(alias)
                break
    for alias in _COMMAND_ALIASES:
        _ = args.pop(alias, None)


def _normalize_renamed_exec_args(
    args: MutableJsonMap,
    schemas: JsonMap,
    tool_name: str,
    *,
    synthesize_required_description: bool,
) -> None:
    """Приводит аргументы переименованного exec-вызова к объявленному ``command``."""
    params = resolve_parameters_schema(tool_name, schemas)
    if params is None or "command" not in _declared_parameter_names(params):
        return
    _promote_command_alias(args)
    strip_undeclared_bash_metadata(
        args,
        schemas,
        tool_name,
        synthesize_required_description=synthesize_required_description,
    )


def canonicalize_tool_invocation(
    name: str,
    arguments: JsonMap,
    tool_schemas: JsonMap | None = None,
    *,
    synthesize_required_description: bool = False,
) -> tuple[str, MutableJsonMap]:
    """Канонизирует имя и аргументы вызова инструмента без мутации входа."""
    clean_name = _as_stripped_str(name)
    arg_map = _as_map(arguments)
    args: MutableJsonMap = dict(arg_map) if arg_map is not None else {}
    schemas = _as_map(tool_schemas)
    requested_name = clean_name
    if clean_name.casefold() in EXEC_TOOL_FAMILY:
        clean_name = resolve_exec_tool_name(clean_name, schemas)
    if clean_name.casefold() not in _SHELL_METADATA_TOOLS:
        if schemas is not None and clean_name != requested_name:
            _normalize_renamed_exec_args(
                args, schemas, clean_name,
                synthesize_required_description=synthesize_required_description,
            )
        return clean_name, args
    if clean_name in _SHELL_METADATA_TOOLS or schemas is not None:
        _promote_command_alias(args)
    strip_undeclared_bash_metadata(
        args,
        tool_schemas,
        clean_name,
        synthesize_required_description=synthesize_required_description,
    )
    return clean_name, args


def _parse_positive_int(raw: object) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text or "_" in text:
            return None
        try:
            parsed = int(text, 10)
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None


def resolve_positive_limit(env_raw: object, config_raw: object, default: int) -> int:
    """Возвращает первый валидный положительный лимит: env -> config -> default."""
    for candidate in (env_raw, config_raw):
        parsed = _parse_positive_int(candidate)
        if parsed is not None:
            return parsed
    fallback = _parse_positive_int(default)
    return fallback if fallback is not None else 1
