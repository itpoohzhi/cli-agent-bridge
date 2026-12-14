"""Чистый реестр инструментов и подготовка совместимых запросов OpenAI."""

# pyright: strict

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Final, cast

TOOL_READ_FILE: Final[str] = "read_file"
TOOL_LIST_DIR: Final[str] = "list_directory"
TOOL_WRITE_FILE: Final[str] = "write_file"
TOOL_APPLY_PATCH: Final[str] = "apply_patch"
TOOL_BASH: Final[str] = "bash"
RO_TOOLS: Final = frozenset({TOOL_READ_FILE, TOOL_LIST_DIR})
CODER_FS_TOOLS: Final = RO_TOOLS | frozenset({TOOL_WRITE_FILE, TOOL_APPLY_PATCH})
ALL_TOOLS: Final = CODER_FS_TOOLS | frozenset({TOOL_BASH})
ALLOWED_ROLES: Final = frozenset({"system", "developer", "user", "assistant", "tool"})
SAFE_REQUEST_SCALARS: Final = frozenset({
    "temperature", "top_p", "max_tokens", "max_completion_tokens",
    "reasoning_effort", "stop", "seed",
})
SAFE_FORWARD_HEADERS: Final = frozenset({
    "content-type", "x-subagent-id", "x-request-id", "x-trace-id", "x-chat-id",
    "x-timeout-seconds", "x-watchdog-cap-seconds",
})
_TOOL_SPECS: Final[tuple[tuple[str, str, tuple[str, ...], tuple[tuple[str, str], ...]], ...]] = (
    (TOOL_READ_FILE, "Прочитать файл.", ("path",),
     (("path", "string"), ("start_line", "integer"), ("end_line", "integer"))),
    (TOOL_LIST_DIR, "Просмотреть каталог.", (),
     (("path", "string"), ("max_entries", "integer"))),
    (TOOL_WRITE_FILE, "Записать файл.", ("path", "content"),
     (("path", "string"), ("content", "string"))),
    (TOOL_APPLY_PATCH, "Заменить текст в файле.", ("path", "target", "replacement"),
     (("path", "string"), ("target", "string"), ("replacement", "string"),
      ("replace_all", "boolean"))),
    (TOOL_BASH, "Выполнить команду.", ("command",),
     (("command", "string"), ("timeout_s", "number"))),
)


def allowed_tool_names(profile: str, *, unrestricted_coder: bool) -> frozenset[str]:
    """Выбрать инструменты согласно явному профилю доступа."""
    if profile == "ro":
        return RO_TOOLS
    if profile == "coder":
        return ALL_TOOLS if unrestricted_coder else CODER_FS_TOOLS
    return ALL_TOOLS if profile == "direct-full" else frozenset()


def build_tool_schemas_for_profile(
    profile: str, *, unrestricted_coder: bool,
) -> list[dict[str, object]]:
    """Построить независимые схемы только разрешённых инструментов."""
    allowed = allowed_tool_names(profile, unrestricted_coder=unrestricted_coder)
    return [
        {"type": "function", "function": {
            "name": name, "description": description, "parameters": {
                "type": "object", "properties": {
                    key: {"type": kind} for key, kind in fields
                }, "required": list(required), "additionalProperties": False,
            },
        }}
        for name, description, required, fields in _TOOL_SPECS if name in allowed
    ]


def _matches_type(value: object, kind: str) -> bool:
    """Проверить тип JSON без смешивания логических и числовых значений."""
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return type(value) is int
    if type(value) is int:
        return True
    return type(value) is float and -float("inf") < value < float("inf")


def _validate_arguments(name: str, arguments: dict[str, object]) -> str | None:
    """Проверить обязательные поля, неизвестные ключи и типы значений."""
    for tool, _, required, fields in _TOOL_SPECS:
        if tool != name:
            continue
        kinds = dict(fields)
        if any(key not in arguments for key in required):
            return "missing_required_argument"
        for key, value in arguments.items():
            if key not in kinds:
                return "unknown_argument"
            if not _matches_type(value, kinds[key]):
                return "invalid_argument_type"
        return None
    return "unknown_tool"


def parse_tool_arguments(
    name: str, arguments_json: str, *, max_arg_bytes: int,
) -> tuple[dict[str, object] | None, str | None]:
    """Разобрать ограниченный по байтам объект аргументов без исключений JSON."""
    try:
        if len(arguments_json.encode("utf-8")) > max_arg_bytes:
            return None, "arguments_too_large"
        source = "{}" if arguments_json == "" and name == TOOL_LIST_DIR else arguments_json
        parsed = cast(object, json.loads(source))
    except (ValueError, UnicodeError, RecursionError):
        return None, "invalid_json"
    if not isinstance(parsed, dict):
        return None, "arguments_must_be_object"
    arguments = cast(dict[str, object], parsed)
    error = _validate_arguments(name, arguments)
    return (None, error) if error else (arguments, None)


def _fresh_value(value: object) -> object:
    """Рекурсивно скопировать контейнеры JSON, включая произвольные Mapping."""
    if isinstance(value, Mapping):
        entries = cast(Mapping[str, object], value)
        return {key: _fresh_value(item) for key, item in entries.items()}
    if isinstance(value, (list, tuple)):
        return [_fresh_value(item) for item in cast(Sequence[object], value)]
    return value


def _sanitize_tool_call(value: object) -> dict[str, object] | None:
    """Оставить только корректный вызов функции в формате OpenAI."""
    if not isinstance(value, Mapping):
        return None
    call = cast(Mapping[str, object], value)
    function = call.get("function")
    if not isinstance(function, Mapping) or call.get("type", "function") != "function":
        return None
    fields = cast(Mapping[str, object], function)
    call_id, name, arguments = call.get("id"), fields.get("name"), fields.get("arguments")
    if not all(isinstance(item, str) for item in (call_id, name, arguments)):
        return None
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": arguments,
    }}


def _sanitize_tool_calls(calls: Sequence[object]) -> list[dict[str, object]]:
    """Нормализовать последовательность вызовов, отбрасывая повреждённые."""
    return [cleaned for item in calls
            if (cleaned := _sanitize_tool_call(item)) is not None]


def sanitize_message(message: Mapping[str, object]) -> dict[str, object] | None:
    """Создать новое сообщение без служебных расширений шлюза."""
    role = message.get("role")
    if not isinstance(role, str) or role not in ALLOWED_ROLES:
        return None
    result: dict[str, object] = {"role": role}
    if "content" in message:
        content = message["content"]
        if content is None or isinstance(content, (str, list)):
            result["content"] = _fresh_value(cast(object, content))
    for key in ("tool_call_id", "name"):
        if isinstance(message.get(key), str):
            result[key] = message[key]
    calls = message.get("tool_calls")
    if isinstance(calls, (list, tuple)):
        result["tool_calls"] = _sanitize_tool_calls(cast(Sequence[object], calls))
    return result


def build_sanitized_upstream_request(
    base_request: Mapping[str, object], messages: Sequence[Mapping[str, object]],
    tools: Sequence[Mapping[str, object]], *, model_id: str,
) -> dict[str, object]:
    """Собрать новый запрос исключительно из разрешённых полей."""
    result: dict[str, object] = {
        "model": model_id,
        "messages": [cleaned for message in messages
                     if (cleaned := sanitize_message(message)) is not None],
        "tools": [_fresh_value(tool) for tool in tools],
        "tool_choice": "auto", "parallel_tool_calls": False, "stream": True,
    }
    for key in SAFE_REQUEST_SCALARS:
        if key in base_request and base_request[key] is not None:
            result[key] = _fresh_value(base_request[key])
    return result


def build_sanitized_upstream_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Исключить секреты и управляющие заголовки, задать тип тела JSON."""
    result = {key.lower(): value for key, value in headers.items()
              if key.lower() in SAFE_FORWARD_HEADERS and key.lower() != "content-type"}
    result["Content-Type"] = "application/json"
    return result
