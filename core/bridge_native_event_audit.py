"""Post-turn audit of native CLI tool events under tool emulation.

Native write events are reported even when the turn also produced text or
emulated tool calls, so a side effect cannot hide behind a normal answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

NativeEventClass = Literal[
    "clean",
    "allowed_attachment",
    "empty_write",
    "text_plus_write",
    "call_plus_write",
    "auto_denied",
    "unknown_native_event",
]

WRITE_NATIVE_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "edit_file",
        "write_file",
        "run_command",
        "bash",
        "execute_command",
        "shell",
        "delete_file",
    }
)
ALLOWED_ATTACHMENT_TOOLS: Final[frozenset[str]] = frozenset(
    {"view_file", "read_file"}
)


@dataclass(frozen=True, slots=True)
class NativeAuditInput:
    """Facts about a finished turn that the audit needs."""

    emulate_tools: bool
    has_attachments: bool = False
    zero_canon: bool = False
    text: str = ""
    tool_calls_count: int = 0
    tool_events: int = 0
    native_tool_names: tuple[str, ...] = ()
    auto_denied_marker: bool = False
    request_id: str = ""


@dataclass(frozen=True, slots=True)
class NativeAuditVerdict:
    """Audit decision for one turn."""

    slipped: bool
    event_class: NativeEventClass
    disallowed_tools: tuple[str, ...] = ()
    request_id: str = ""
    reason_code: str = ""

    def to_log_fields(self) -> dict[str, object]:
        """Return JSON-friendly fields; turn text is never included."""
        return {
            "slipped": self.slipped,
            "event_class": self.event_class,
            "disallowed_tools": list(self.disallowed_tools),
            "request_id": self.request_id,
            "reason_code": self.reason_code,
        }


def _normalize_names(names: tuple[str, ...]) -> tuple[str, ...]:
    """Lowercase, trim and de-duplicate names, preserving their order."""
    normalized = (name.strip().lower() for name in names)
    return tuple(dict.fromkeys(name for name in normalized if name))


def _passed(
    inp: NativeAuditInput, event_class: NativeEventClass
) -> NativeAuditVerdict:
    return NativeAuditVerdict(
        slipped=False, event_class=event_class, request_id=inp.request_id
    )


def _slipped(
    inp: NativeAuditInput,
    event_class: NativeEventClass,
    reason_code: str,
    tools: tuple[str, ...] = (),
) -> NativeAuditVerdict:
    return NativeAuditVerdict(
        slipped=True,
        event_class=event_class,
        disallowed_tools=tools,
        request_id=inp.request_id,
        reason_code=reason_code,
    )


def _write_verdict(
    inp: NativeAuditInput, writes: tuple[str, ...]
) -> NativeAuditVerdict:
    """Classify a native write by what else the turn produced."""
    if inp.tool_calls_count > 0:
        return _slipped(
            inp, "call_plus_write", "native_call_plus_write", writes
        )
    if inp.text.strip():
        return _slipped(
            inp, "text_plus_write", "native_text_plus_write", writes
        )
    return _slipped(inp, "empty_write", "native_empty_write", writes)


def _tool_verdict(inp: NativeAuditInput) -> NativeAuditVerdict:
    """Classify a turn that reported native tool activity."""
    names = _normalize_names(inp.native_tool_names)
    writes = tuple(name for name in names if name in WRITE_NATIVE_TOOLS)
    if writes:
        return _write_verdict(inp, writes)
    allowed = ALLOWED_ATTACHMENT_TOOLS if inp.has_attachments else frozenset[str]()
    unknown = tuple(name for name in names if name not in allowed)
    if inp.tool_events > 0 and unknown:
        return _slipped(
            inp,
            "unknown_native_event",
            "native_unknown_tool_event",
            unknown,
        )
    return _passed(
        inp, "allowed_attachment" if inp.has_attachments else "clean"
    )


def audit_native_events(
    inp: NativeAuditInput, *, strict_enabled: bool = False
) -> NativeAuditVerdict:
    """Decide whether native tool activity slipped past tool emulation."""
    if not strict_enabled or not inp.emulate_tools or inp.zero_canon:
        return _passed(inp, "clean")
    if inp.auto_denied_marker:
        return _slipped(inp, "auto_denied", "native_auto_denied")
    if inp.tool_events <= 0 and not inp.native_tool_names:
        return _passed(inp, "clean")
    return _tool_verdict(inp)
