"""Политика обнаружения срыва эмуляции на нативные инструменты CLI."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import re
from typing import Final, Literal

from core.agy_flag_config import read_agy_flag_bool

__all__ = (
    "FLAG_AGY_NATIVE_TOOLS_SLIP_GUARD", "DEFAULT_SLIP_MAX_RETRIES",
    "SLIP_ERROR_MESSAGE", "SlipReason", "SlipInput", "SlipVerdict",
    "is_native_tools_slip_guard_enabled", "has_auto_denied_permission_marker",
    "evaluate_native_tools_slip", "reinforce_emulate_prompt",
    "build_slip_retry_prompt",
)

FLAG_AGY_NATIVE_TOOLS_SLIP_GUARD: Final[str] = "AGY_NATIVE_TOOLS_SLIP_GUARD_ENABLED"
DEFAULT_SLIP_MAX_RETRIES: Final[int] = 1
SLIP_ERROR_MESSAGE: Final[str] = (
    "native_tools_slip_auto_denied: model attempted disallowed native CLI tool "
    "during DSH tool emulation (HTTP 502)"
)


class SlipReason(str, Enum):
    """Причина отказа пустого хода."""

    NONE = "none"
    AUTO_DENIED_PERMISSION = "auto_denied_permission"
    NATIVE_TOOL_EVENTS_EMPTY_OUTPUT = "native_tool_events_empty_output"


@dataclass(frozen=True, slots=True)
class SlipInput:
    """Наблюдаемые признаки завершённой попытки."""

    emulate_tools: bool
    has_attachments: bool
    zero_canon: bool
    state: str
    rc: int
    text: str
    tool_calls_count: int
    tool_events: int
    err: str
    stderr_tail: str
    stream_committed: bool
    retry_attempt: int = 0


@dataclass(frozen=True, slots=True)
class SlipVerdict:
    """Решение без изменения состояния рантайма."""

    slipped: bool
    reason: SlipReason
    action: Literal["none", "retry_fresh_cid", "fail_closed_error"]
    invalidate_cid: bool
    error_message: str = ""


def is_native_tools_slip_guard_enabled(
    config_path: Path | None = None, env: Mapping[str, str] | None = None,
) -> bool:
    """Перечитать флаг через общий безопасный резолвер без кэша."""
    if config_path is None:
        return read_agy_flag_bool(FLAG_AGY_NATIVE_TOOLS_SLIP_GUARD, default=False, env=env)
    selected_env = dict(env or {})
    if env is None:
        # Пустой снимок извлекает только env, не подмешивая другой конфиг.
        ambient = read_agy_flag_bool(
            FLAG_AGY_NATIVE_TOOLS_SLIP_GUARD, default=False, reader=lambda _path: {},
        )
        selected_env[FLAG_AGY_NATIVE_TOOLS_SLIP_GUARD] = str(ambient)
    selected_env["AGY_BRIDGE_DYNAMIC_CONFIG_PATH"] = str(config_path)
    return read_agy_flag_bool(
        FLAG_AGY_NATIVE_TOOLS_SLIP_GUARD, default=False, env=selected_env,
    )


def has_auto_denied_permission_marker(text: str) -> bool:
    """Распознать диагностические маркеры отказа headless CLI."""
    lowered = text.lower()
    markers = (
        "jetski: no output produced", "headless mode cannot prompt for",
        "so it was auto-denied",
    )
    return any(marker in lowered for marker in markers) or bool(
        re.search(r'required\s+the\s+"[^"]+"\s+permission', text, re.IGNORECASE)
    )


def evaluate_native_tools_slip(
    inp: SlipInput, *, enabled: bool, max_retries: int = DEFAULT_SLIP_MAX_RETRIES,
) -> SlipVerdict:
    """Отказать только пустому ходу с доказательствами нативного вызова."""
    clean = SlipVerdict(False, SlipReason.NONE, "none", False, "")
    if any((not enabled, not inp.emulate_tools, inp.zero_canon, inp.state == "client_gone")):
        return clean
    if inp.text.strip() or inp.tool_calls_count > 0:
        return clean
    auto_denied = has_auto_denied_permission_marker(f"{inp.err}\n{inp.stderr_tail}")
    if auto_denied:
        reason = SlipReason.AUTO_DENIED_PERMISSION
    elif not inp.has_attachments and inp.tool_events > 0:
        reason = SlipReason.NATIVE_TOOL_EVENTS_EMPTY_OUTPUT
    else:
        return clean
    if not inp.stream_committed and inp.retry_attempt < max(0, max_retries):
        return SlipVerdict(True, reason, "retry_fresh_cid", True)
    return SlipVerdict(True, reason, "fail_closed_error", True, SLIP_ERROR_MESSAGE)


def _native_tools_directive(has_attachments: bool) -> str:
    """Сформировать ограничение с узким исключением для вложений."""
    attachment_rule = (
        " Native view_file is allowed ONLY for files listed in [attachments]."
        if has_attachments else " Native view_file is also prohibited."
    )
    return (
        "Never invoke native host CLI tools, including run_command, read_file, "
        + "write_to_file, grep_search, list_dir. Use ONLY DSH \\<tool_call> blocks "
        + "for tool calls." + attachment_rule
    )


def reinforce_emulate_prompt(
    prompt: str, *, emulate_tools: bool, has_attachments: bool,
    zero_canon: bool, enabled: bool,
) -> str:
    """Идемпотентно дополнить инструкцию активной эмуляции."""
    if not enabled or not emulate_tools or zero_canon:
        return prompt
    marker = "[DSH_NATIVE_TOOLS_PROHIBITION]"
    if marker in prompt:
        return prompt
    return f"{prompt}\n\n{marker}\n{_native_tools_directive(has_attachments)}"


def build_slip_retry_prompt(
    full_prompt: str, *, has_attachments: bool, reason: SlipReason,
) -> str:
    """Восстановить полный запрос для новой беседы после срыва."""
    return (
        f"[DSH_SLIP_RECOVERY reason={reason.value}]\n"
        "The previous attempt used a disallowed native CLI tool. Retry the "
        "original task using DSH tool emulation. "
        f"{_native_tools_directive(has_attachments)}\n\n{full_prompt}"
    )
