"""Protocol-independent framing for resident stdio processes."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, cast, override, runtime_checkable

from core.turn_usage import UsageUpdate

if TYPE_CHECKING:
    from core.stdio_resident.turn_stream import AssembledStreamDelta


@dataclass(frozen=True)
class DriverCapabilities:
    """Features exposed by a stdio protocol driver."""

    protocol_name: str
    supports_soft_cancel: bool = False
    supports_multi_turn: bool = True


@dataclass
class DecodedChunk:
    """A protocol frame normalized for the resident-process core."""

    text: str = ""
    reasoning: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    is_terminal: bool = False
    is_tool_stop: bool = False
    raw: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    usage: UsageUpdate | None = None
    total_credits: float | None = None
    tool_activity: bool = False
    progress: bool = False


def progress_frame_is_empty(chunk: DecodedChunk, delta: "AssembledStreamDelta") -> bool:
    """True, когда прогресс-чак не несёт полезной нагрузки для клиентского SSE-кадра."""
    return chunk.progress and not (delta.content or delta.reasoning_content or delta.tool_calls or delta.is_terminal or delta.usage is not None or delta.total_credits is not None)


@runtime_checkable
class StdioProtocolDriver(Protocol):
    """Protocol for framing, encoding and decoding stdio communication."""

    @property
    def capabilities(self) -> DriverCapabilities: ...

    def build_argv(
        self, base_argv: list[str], options: Mapping[str, Any]
    ) -> list[str]: ...

    def encode_turn(
        self,
        prompt: str,
        turn_context: Mapping[str, Any] | None = None,
    ) -> bytes: ...

    def decode_line(self, raw_line: str) -> DecodedChunk | None: ...

    def is_terminal(self, raw_line: str, decoded: DecodedChunk | None) -> bool: ...

    def is_tool_stop(self, raw_line: str, decoded: DecodedChunk | None) -> bool: ...

    def build_cancel_payload(self) -> bytes | None: ...

    def compute_fingerprint(self) -> str:
        """Return a unique driver config/version fingerprint for SlotAffinityKey."""
        return ""

    def verify_environment(self) -> tuple[bool, str]:
        """Run fail-closed integrity/drift check before Popen and in qualify()."""
        return (True, "")

    def build_env(
        self, base_env: dict[str, str], turn_sandbox: str | None = None
    ) -> dict[str, str]:
        """Build process environment variables for a resident stdio slot."""
        return dict(base_env)

    def run_handshake(self, handle: Any, timeout_s: float = 10.0) -> bool:
        """Run one-time cold-spawn protocol handshake."""
        return True

    def prepare_turn(
        self, handle: Any, turn_context: Any, timeout_s: float = 5.0
    ) -> bool:
        """Run per-turn pre-flight setup before encode_turn."""
        return True

    def perform_turn_teardown(
        self, handle: Any, turn_context: Any, timeout_s: float = 2.0
    ) -> bool:
        """Run a warm-process turn teardown barrier (e.g. session/leave)."""
        return True

    def build_sandbox_args(self) -> list[str]:
        """Return CLI sandbox arguments required for the resident process."""
        return []


@runtime_checkable
class StdioProbeIsolationProtocol(Protocol):
    """Контракт zero-canon изоляции и разделения слотов для фоновых проб."""

    def build_zero_canon_env(
        self, base_env: Mapping[str, str], root: str
    ) -> dict[str, str]: ...

    def build_zero_canon_argv(
        self, argv: list[str], model: str = "", effort: str = ""
    ) -> list[str]: ...

    def slot_profile_key(self, options: Mapping[str, Any]) -> str: ...


class StreamJsonDriver(StdioProtocolDriver):
    """Newline-delimited JSON driver for streaming turn events."""

    _capabilities: ClassVar[DriverCapabilities] = DriverCapabilities(
        protocol_name="stream-json",
        supports_soft_cancel=True,
        supports_multi_turn=True,
    )

    @property
    @override
    def capabilities(self) -> DriverCapabilities:
        return self._capabilities

    @override
    def build_argv(self, base_argv: list[str], options: Mapping[str, Any]) -> list[str]:
        argv = list(base_argv)
        if any(
            argument == "--output-format" or argument.startswith("--output-format=")
            for argument in argv
        ):
            return argv

        configured_args = options.get("output_format_args")
        if configured_args is not None:
            argv.extend(self._string_list(configured_args))
            return argv

        flag = options.get("output_format_flag", "--output-format")
        value = options.get("output_format", "stream-json")
        argv.extend((str(flag), str(value)))
        return argv

    @override
    def encode_turn(
        self,
        prompt: str,
        turn_context: Mapping[str, Any] | None = None,
    ) -> bytes:
        context = dict(turn_context or {})
        raw_line = context.get("raw_line")
        if raw_line is not None:
            return (str(raw_line).rstrip("\r\n") + "\n").encode()

        payload: dict[str, Any] = {"prompt": prompt}
        payload.update(context)
        return (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode()

    @override
    def decode_line(self, raw_line: str) -> DecodedChunk | None:
        payload = self._parse_object(raw_line)
        if payload is None:
            return None

        event_type = payload.get("type")
        is_tool_stop = event_type == "tool_turn_stop"
        from core.stdio_resident.usage_extract import extract_stream_json_usage

        return DecodedChunk(
            text=self._extract_string(payload, ("content", "delta", "text")),
            reasoning=self._extract_string(payload, ("reasoning", "thought")),
            tool_calls=self._extract_tool_calls(payload),
            is_terminal=(
                event_type in {"done", "tool_turn_stop"} or payload.get("done") is True
            ),
            is_tool_stop=is_tool_stop,
            raw=payload,
            usage=extract_stream_json_usage(payload),
        )

    @override
    def is_terminal(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
        if decoded is not None and decoded.is_terminal:
            return True
        payload = self._parse_object(raw_line)
        if payload is None:
            return False
        return payload.get("type") in {"done", "tool_turn_stop"} or (
            payload.get("done") is True
        )

    @override
    def is_tool_stop(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
        if decoded is not None:
            return decoded.is_tool_stop
        payload = self._parse_object(raw_line)
        return payload is not None and payload.get("type") == "tool_turn_stop"

    @override
    def build_cancel_payload(self) -> bytes | None:
        return b'{"type": "cancel"}\n'

    @staticmethod
    def _parse_object(raw_line: str) -> dict[str, Any] | None:
        line = raw_line.strip()
        if not line or line.startswith(("#", "//")):
            return None
        try:
            payload = cast(object, json.loads(line))
        except (json.JSONDecodeError, TypeError):
            return None
        return cast(dict[str, Any], payload) if isinstance(payload, dict) else None

    @classmethod
    def _extract_string(cls, payload: Mapping[str, Any], keys: tuple[str, ...]) -> str:
        for key in keys:
            value = payload.get(key)
            if isinstance(value, str):
                return value
        for container_key in ("delta", "content"):
            container = payload.get(container_key)
            if isinstance(container, dict):
                nested = cls._extract_string(cast(dict[str, Any], container), keys)
                if nested:
                    return nested
        return ""

    @staticmethod
    def _extract_tool_calls(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        candidates: list[Any] = [payload.get("tool_calls"), payload.get("tool_call")]
        delta = payload.get("delta")
        if isinstance(delta, dict):
            typed_delta = cast(dict[str, Any], delta)
            candidates.extend(
                (typed_delta.get("tool_calls"), typed_delta.get("tool_call"))
            )

        for candidate in candidates:
            if isinstance(candidate, dict):
                return [cast(dict[str, Any], candidate)]
            if isinstance(candidate, list):
                items = cast(list[object], candidate)
                return [
                    cast(dict[str, Any], item)
                    for item in items
                    if isinstance(item, dict)
                ]
        return []

    @staticmethod
    def _string_list(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, list | tuple):
            return [str(item) for item in cast(Sequence[object], value)]
        raise TypeError("output_format_args must be a string or sequence")
