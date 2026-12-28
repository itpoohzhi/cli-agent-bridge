"""Claude Code CLI stream-json protocol driver for resident stdio processes."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import tempfile
import threading
from collections.abc import Mapping
from typing import Any, ClassVar, cast, override

from core.claude_effort import normalize_claude_cli_effort
from core.claude_zero_canon import (
    build_claude_zero_canon_flags,
    find_forbidden_claude_flags,
)
from core.exec_profile_claude_wire import (
    build_claude_exec_argv,
    build_claude_exec_turn_options,
    build_claude_isolated_env,
    build_exec_env,
    clean_claude_zero_canon_head,
    format_claude_server_tool_progress,
    is_claude_server_exec,
)
from core.stdio_resident.claude_turn_wire import encode_user_turn
from core.stdio_resident.codex_std_home import claude_std_filtered_settings_path
from core.stdio_resident.config import resident_tool_activity_enabled, suppress_builtin_tools_enabled
from core.stdio_resident.protocol_driver import (
    DecodedChunk,
    DriverCapabilities,
    StreamJsonDriver,
)
from core.stdio_resident.usage_extract import extract_claude_usage
from core.zero_canon_fs import should_exclude_dynamic_system_prompt_sections


class ClaudeStreamJsonDriver(StreamJsonDriver):
    """Translate Claude Code stream-json frames to the resident core contract."""

    _capabilities: ClassVar[DriverCapabilities] = DriverCapabilities(
        protocol_name="claude-stream-json",
        supports_soft_cancel=True,
        supports_multi_turn=True,
    )
    FAST_FAIL_STATUSES: ClassVar[frozenset[int]] = frozenset({429})

    def __init__(self) -> None:
        self._turn: threading.local = threading.local()

    @override
    def build_argv(self, base_argv: list[str], options: Mapping[str, Any]) -> list[str]:
        argv = build_claude_exec_argv(
            base_argv,
            options,
            self._has_flag,
            self._should_suppress_builtin_tools(options),
        )
        previous = getattr(self._turn, "home", None)
        if previous is not None:
            previous.cleanup()
            self._turn.home = None
        self._turn.exec_plan = options.get("exec_plan")
        return argv

    @override
    def build_env(self, base_env: dict[str, str], turn_sandbox: str | None = None) -> dict[str, str]:
        """ro получает приватный HOME, принадлежащий текущему потоку."""
        plan: object = getattr(self._turn, "exec_plan", None)
        if not is_claude_server_exec(plan) or plan.effective_profile != "ro":
            return dict(base_env)
        root = tempfile.TemporaryDirectory(prefix="claude-exec-ro-")
        try:
            env = build_exec_env(base_env, plan, root.name)
        except BaseException:
            root.cleanup()
            raise
        self._turn.home = root
        return env

    @override
    def prepare_turn(self, handle: Any, turn_context: Any, timeout_s: float = 5.0) -> bool:
        """Серверный контекст определяет режим декодирования этого потока."""
        self._turn.exec_plan = (
            cast(Mapping[str, Any], turn_context).get("exec_plan") if isinstance(turn_context, Mapping) else None
        )
        return True

    @override
    def perform_turn_teardown(self, handle: Any, turn_context: Any, timeout_s: float = 2.0) -> bool:
        """Сбрасывает режим и удаляет изолированный HOME после хода."""
        self._turn.exec_plan = None
        root = getattr(self._turn, "home", None)
        if root is not None:
            root.cleanup()
            self._turn.home = None
        return True

    @override
    def encode_turn(
        self,
        prompt: str,
        turn_context: Mapping[str, Any] | None = None,
    ) -> bytes:
        return encode_user_turn(prompt, turn_context)

    def build_turn_options(self, base_options: Mapping[str, Any], envelope: Any) -> dict[str, Any]:
        return build_claude_exec_turn_options(base_options, envelope)

    @override
    def decode_line(self, raw_line: str) -> DecodedChunk | None:
        payload = self._parse_object(raw_line)
        if payload is None:
            return None

        text = reasoning = ""
        tool_activity = False
        event = self._mapping(payload.get("event"))
        if payload.get("type") == "stream_event" and event is not None:
            if event.get("type") == "content_block_delta":
                delta = self._mapping(event.get("delta"))
                if delta is not None and delta.get("type") == "text_delta":
                    text = self._string(delta.get("text"))
                elif delta is not None and delta.get("type") == "thinking_delta":
                    reasoning = self._string(delta.get("thinking"))
                elif (
                    delta is not None
                    and delta.get("type") == "input_json_delta"
                    and resident_tool_activity_enabled()
                ):
                    # TOOL-ACTIVITY-001: стриминг аргументов tool_use — живой прогресс tool-фазы.
                    tool_activity = True

        is_terminal = payload.get("type") == "result"
        is_error = payload.get("is_error") is True or payload.get("status") == "error"
        if is_terminal:
            result = payload.get("result")
            text = result if isinstance(result, str) else self._string(payload.get("text"))

        tool_calls = self._extract_claude_tool_calls(payload, event)
        tool_stop = bool(tool_calls) or self._has_tool_stop(payload, event)
        if is_claude_server_exec(getattr(self._turn, "exec_plan", None)):
            reasoning += format_claude_server_tool_progress(payload, event)
            tool_calls, tool_stop = [], False
            if not is_terminal:
                reasoning, text = reasoning + text, ""
        error = self._fast_error(payload, text, is_error)
        return DecodedChunk(
            text=text,
            reasoning=reasoning,
            tool_calls=tool_calls,
            is_terminal=is_terminal,
            is_tool_stop=tool_stop,
            tool_activity=tool_activity,
            raw=payload if is_error or error else {},
            error=error,
            usage=extract_claude_usage(payload),
        )

    @classmethod
    def _fast_error(cls, payload: Mapping[str, Any], text: str, is_error: bool) -> str | None:
        """Fail-fast: итоговая ошибка или api_retry с 429, без ожидания idle-таймаута."""
        status = payload.get("api_error_status", payload.get("error_status"))
        retry = payload.get("type") == "system" and payload.get("subtype") == "api_retry"
        if retry and status not in cls.FAST_FAIL_STATUSES:
            return None
        if not (is_error or retry):
            return None
        detail = text or cls._string(payload.get("error")) or "claude error"
        return f"claude_error status={status}: {detail}" if status else f"claude_error: {detail}"

    def build_zero_canon_env(self, base_env: Mapping[str, str], root: str) -> dict[str, str]:
        """Изолированные HOME/CLAUDE_CONFIG_DIR с отфильтрованными settings.json/.claude.json."""
        from pathlib import Path

        from core.stdio_resident.claude_settings_proxy import sync_claude_settings_file_proxy

        env = build_claude_isolated_env(base_env, root)
        _ = sync_claude_settings_file_proxy(Path(root) / ".claude" / "settings.json", base_env)
        return env

    def build_zero_canon_argv(self, argv: list[str], model: str = "", effort: str = "") -> list[str]:
        """Fail-closed: отвергает запрещённые флаги (вкл. -c/-r) и вставляет Zero-Canon до `--`."""
        from core.stdio_resident.codex_std_home import claude_std_proxy_overlay_path

        zc_flags = build_claude_zero_canon_flags(
            exclude_dynamic_system_prompt_sections=should_exclude_dynamic_system_prompt_sections()
        )
        split_idx = argv.index("--") if "--" in argv else len(argv)
        cleaned = clean_claude_zero_canon_head(argv[:split_idx], claude_std_filtered_settings_path())
        cleaned = clean_claude_zero_canon_head(cleaned, claude_std_proxy_overlay_path())
        tail = argv[split_idx:]
        forbidden = find_forbidden_claude_flags(cleaned)
        if forbidden:
            raise ValueError(f"forbidden_claude_zero_canon_flags:{','.join(forbidden)}")
        cleaned.extend(zc_flags)
        if effort.strip().lower() in ("off", "none"):
            effort = normalize_claude_cli_effort(effort, model)
        for flag, value in (("--model", model), ("--effort", effort)):
            if value and value != "default" and not self._has_flag(cleaned, flag):
                cleaned.extend((flag, value))
        return [*cleaned, *tail]

    @override
    def is_terminal(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
        if decoded is not None and decoded.is_terminal:
            return True
        payload = self._parse_object(raw_line)
        return payload is not None and payload.get("type") == "result"

    @override
    def is_tool_stop(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
        if is_claude_server_exec(getattr(self._turn, "exec_plan", None)):
            return False
        if decoded is not None:
            return decoded.is_tool_stop
        payload = self._parse_object(raw_line)
        if payload is None:
            return False
        event = self._mapping(payload.get("event"))
        return bool(self._extract_claude_tool_calls(payload, event)) or self._has_tool_stop(payload, event)

    @override
    def build_cancel_payload(self) -> bytes | None:
        return b'{"type": "cancel"}\n'

    def handshake(self, handle: Any, timeout_s: float = 10.0) -> bool:
        """Confirm that the resident Claude process is still alive."""
        _ = timeout_s
        return bool(handle.is_alive())

    def slot_profile_key(self, options: Mapping[str, Any]) -> str:
        """Keep `--tools ""` slots separate from default slots in the resident pool."""
        plan = options.get("exec_plan")
        if is_claude_server_exec(plan):
            return f"exec:{plan.effective_profile}:{plan.authorization_scope}"
        return "tools-suppressed" if self._should_suppress_builtin_tools(options) else "default"

    @staticmethod
    def _should_suppress_builtin_tools(options: Mapping[str, Any]) -> bool:
        """Explicit per-call override wins; otherwise emulate_tools + env flag (default off)."""
        if "suppress_builtin_tools" in options:
            return bool(options["suppress_builtin_tools"])
        return bool(options.get("emulate_tools")) and suppress_builtin_tools_enabled()

    @staticmethod
    def _has_flag(argv: list[str], flag: str) -> bool:
        return any(item == flag or item.startswith(f"{flag}=") for item in argv)

    @staticmethod
    def _mapping(value: Any) -> dict[str, Any] | None:
        return cast(dict[str, Any], value) if isinstance(value, dict) else None

    @staticmethod
    def _string(value: Any) -> str:
        return value if isinstance(value, str) else ""

    @classmethod
    def _extract_claude_tool_calls(
        cls,
        payload: Mapping[str, Any],
        event: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        calls = cls._extract_tool_calls(payload)
        if event is not None:
            calls.extend(cls._extract_tool_calls(event))
            if event.get("type") == "content_block_start":
                content_block = cls._mapping(event.get("content_block"))
                if content_block is not None and content_block.get("type") == "tool_use":
                    calls.append(content_block)
        return calls

    @classmethod
    def _has_tool_stop(
        cls,
        payload: Mapping[str, Any],
        event: Mapping[str, Any] | None,
    ) -> bool:
        containers = [payload]
        if event is not None:
            containers.append(event)
            delta = cls._mapping(event.get("delta"))
            if delta is not None:
                containers.append(delta)
        return any(item.get("type") == "tool_turn_stop" or item.get("stop_reason") == "tool_use" for item in containers)
