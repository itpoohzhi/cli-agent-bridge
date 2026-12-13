"""String-aware schema-constrained восстановление `key=value` внутри top-level `arguments`."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final, cast

from core.tool_tail_contract import parse_object_with_allowed_tail

_WS: Final[str] = " \t\r\n"
_SCALAR_DELIMS: Final[str] = ",} \t\r\n"
_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMBER_RE: Final[re.Pattern[str]] = re.compile(
    r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?"
)
_LITERAL_RE: Final[re.Pattern[str]] = re.compile(r"true|false|null")

__all__ = [
    "SchemaRescueResult",
    "rescue_unquoted_arg_kv",
]


@dataclass(frozen=True, slots=True)
class SchemaRescueResult:
    """Результат попытки восстановления неквотированных аргументов `key=value`."""

    rescued: bool
    text: str | None
    rescued_keys: tuple[str, ...]
    reason: str


@dataclass(slots=True)
class _ScanState:
    """Состояние однопроходного string-aware сканера top-level `arguments`."""

    text: str
    allowed_keys: frozenset[str]
    pos: int = 0
    brace_depth: int = 0
    bracket_depth: int = 0
    in_args: bool = False
    expect_top_key: bool = False
    expect_arg_key: bool = False
    out: list[str] = field(default_factory=list)
    rescued_keys: list[str] = field(default_factory=list)
    error_reason: str | None = None


def _skip_ws(text: str, pos: int) -> int:
    """Пропускает пробельные символы JSON, начиная с индекса `pos`."""
    n = len(text)
    while pos < n and text[pos] in _WS:
        pos += 1
    return pos


def _scan_json_string(text: str, start: int) -> int:
    """Возвращает индекс сразу после закрывающей кавычки JSON-строки или -1."""
    n = len(text)
    pos = start + 1
    escaped = False
    while pos < n:
        ch = text[pos]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            return pos + 1
        pos += 1
    return -1


def _scan_json_scalar(text: str, start: int) -> int:
    """Возвращает конец строгого JSON-скаляра с допустимым разделителем или -1."""
    n = len(text)
    if start >= n:
        return -1
    if text[start] == '"':
        end = _scan_json_string(text, start)
    else:
        match = _NUMBER_RE.match(text, start) or _LITERAL_RE.match(text, start)
        end = match.end() if match is not None else -1
    if end == -1 or end >= n or text[end] not in _SCALAR_DELIMS:
        return -1
    return end


def _copy_json_string(state: _ScanState) -> str | None:
    """Копирует JSON-строку целиком и возвращает её срез либо None при обрыве."""
    end = _scan_json_string(state.text, state.pos)
    if end == -1:
        state.out.append(state.text[state.pos :])
        state.pos = len(state.text)
        return None
    token = state.text[state.pos : end]
    state.out.append(token)
    state.pos = end
    return token


def _try_enter_arguments(state: _ScanState) -> None:
    """Проверяет `:` и `{` после ключа `"arguments"` на глубине 1 и входит в объект."""
    text = state.text
    n = len(text)
    colon_pos = _skip_ws(text, state.pos)
    if colon_pos >= n or text[colon_pos] != ":":
        return
    brace_pos = _skip_ws(text, colon_pos + 1)
    if brace_pos >= n or text[brace_pos] != "{":
        return
    state.out.append(text[state.pos : brace_pos + 1])
    state.pos = brace_pos + 1
    state.brace_depth = 2
    state.in_args = True
    state.expect_arg_key = True
    state.expect_top_key = False


def _try_rescue_arg_kv(state: _ScanState) -> bool:
    """Заменяет неквотированное `key=value` на `"key": value` в текущей позиции."""
    text = state.text
    match = _IDENT_RE.match(text, state.pos)
    if match is None:
        return False
    eq_pos = _skip_ws(text, match.end())
    if eq_pos >= len(text) or text[eq_pos] != "=":
        return False
    key = match.group(0)
    if key not in state.allowed_keys:
        state.error_reason = "unknown_key"
        return True
    val_start = _skip_ws(text, eq_pos + 1)
    val_end = _scan_json_scalar(text, val_start)
    if val_end == -1:
        state.error_reason = "invalid_scalar_value"
        return True
    state.out.append(f'"{key}": {text[val_start:val_end]}')
    state.rescued_keys.append(key)
    state.pos = val_end
    state.expect_arg_key = False
    return True


def _step_quote(state: _ScanState) -> None:
    """Обрабатывает JSON-строку и распознаёт ключ `"arguments"` на глубине 1."""
    is_top_key = state.brace_depth == 1 and state.bracket_depth == 0 and state.expect_top_key
    token = _copy_json_string(state)
    if is_top_key:
        state.expect_top_key = False
        if token == '"arguments"':
            _try_enter_arguments(state)


def _step_open_brace(state: _ScanState) -> None:
    """Обновляет глубину и состояние ожидания ключа при открытии `{`."""
    if state.bracket_depth == 0:
        state.expect_top_key = state.brace_depth == 0
    state.brace_depth += 1


def _step_close_brace(state: _ScanState) -> None:
    """Обновляет глубину и выход из `arguments` при закрытии `}`."""
    state.brace_depth = max(0, state.brace_depth - 1)
    if state.in_args and state.brace_depth < 2:
        state.in_args = False
        state.expect_arg_key = False
    if state.brace_depth == 0:
        state.expect_top_key = False


def _step_comma(state: _ScanState) -> None:
    """Переключает ожидание ключа после запятой на уровне 1 или top-level `arguments`."""
    if state.in_args and state.brace_depth == 2:
        state.expect_arg_key = True
    elif state.brace_depth == 1:
        state.expect_top_key = True


def _step_structural(state: _ScanState) -> None:
    """Обрабатывает один структурный символ или строку вне позиции ключа `arguments`."""
    ch = state.text[state.pos]
    if ch == '"':
        _step_quote(state)
        return
    state.out.append(ch)
    state.pos += 1
    if ch == "{":
        _step_open_brace(state)
    elif ch == "}":
        _step_close_brace(state)
    elif ch == "[":
        state.bracket_depth += 1
    elif ch == "]":
        state.bracket_depth = max(0, state.bracket_depth - 1)
    elif ch == "," and state.bracket_depth == 0:
        _step_comma(state)
    elif ch == ":" and state.brace_depth == 1 and state.bracket_depth == 0:
        state.expect_top_key = False


def _step_at_args_top(state: _ScanState) -> None:
    """Обрабатывает один токен на top-level внутри объекта `arguments`."""
    ch = state.text[state.pos]
    if ch in _WS:
        state.out.append(ch)
        state.pos += 1
        return
    if state.expect_arg_key:
        if ch == '"':
            _ = _copy_json_string(state)
            state.expect_arg_key = False
            return
        if _try_rescue_arg_kv(state):
            return
        if ch != "}":
            state.expect_arg_key = False
    _step_structural(state)


def _run_scan(state: _ScanState) -> None:
    """Выполняет один линейный проход сканера по исходной строке."""
    n = len(state.text)
    while state.pos < n and state.error_reason is None:
        if state.in_args and state.brace_depth == 2 and state.bracket_depth == 0:
            _step_at_args_top(state)
        else:
            _step_structural(state)


def _verify_rescued_candidate(
    candidate: str,
    allowed_arg_keys: frozenset[str],
    required_arg_keys: frozenset[str] | None,
) -> tuple[bool, str]:
    """Выполняет строгую пост-проверку кандидата по JSON-контракту и схеме аргументов."""
    parsed = parse_object_with_allowed_tail(candidate)
    if not parsed.ok or parsed.obj is None:
        return False, parsed.reason
    args = parsed.obj.get("arguments")
    if not isinstance(args, dict):
        return False, "arguments_not_dict"
    arg_keys = cast("dict[str, object]", args).keys()
    if not all(key in allowed_arg_keys for key in arg_keys):
        return False, "disallowed_arg_key"
    if required_arg_keys and not required_arg_keys.issubset(arg_keys):
        return False, "missing_required_keys"
    return True, "rescued"


def rescue_unquoted_arg_kv(
    text: str,
    *,
    allowed_arg_keys: frozenset[str] | None,
    required_arg_keys: frozenset[str] | None = None,
) -> SchemaRescueResult:
    """Восстанавливает неквотированные `key=value` внутри top-level `arguments` по схеме."""
    if not allowed_arg_keys:
        return SchemaRescueResult(False, None, (), "disabled_no_allowed_keys")
    state = _ScanState(text=text, allowed_keys=allowed_arg_keys)
    _run_scan(state)
    if state.error_reason is not None:
        return SchemaRescueResult(False, None, (), state.error_reason)
    if not state.rescued_keys:
        return SchemaRescueResult(False, None, (), "no_kv_found")
    candidate = "".join(state.out)
    ok, reason = _verify_rescued_candidate(candidate, allowed_arg_keys, required_arg_keys)
    if not ok:
        return SchemaRescueResult(False, None, (), reason)
    return SchemaRescueResult(True, candidate, tuple(state.rescued_keys), reason)
