"""Zero-I/O domain policy for Zero-Canon tool requests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

ZC_TOOLS_FORBIDDEN_CODE: Final[str] = "zero_canon_tools_forbidden"
TOOL_REQUEST_KEYS: Final[tuple[str, ...]] = (
    "tools",
    "tool_choice",
    "functions",
    "function_call",
)
_FORBIDDEN_REASON: Final = "Zero-Canon profile forbids active tools on this endpoint"


def _collection_facts(payload: Mapping[str, Any], key: str) -> tuple[bool, bool]:
    raw: Any = payload.get(key)
    if raw is None:
        return (False, False)
    if not isinstance(raw, list):
        return (False, True)
    items: list[Any] = raw
    if any(not isinstance(item, dict) for item in items):
        return (False, True)
    return (bool(items), False)


def _named_tool_choice(mapping: Mapping[str, Any]) -> bool:
    name: Any = mapping.get("name")
    if isinstance(name, str) and name.strip() != "":
        return True
    if mapping.get("type") != "function":
        return False
    function: Any = mapping.get("function")
    if not isinstance(function, dict):
        return False
    inner: Mapping[str, Any] = function
    inner_name: Any = inner.get("name")
    return isinstance(inner_name, str) and inner_name.strip() != ""


def _tool_choice_fact(payload: Mapping[str, Any]) -> str:
    raw: Any = payload.get("tool_choice")
    if raw is None:
        return "absent"
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        return lowered if lowered in ("none", "auto", "required") else "invalid"
    if isinstance(raw, dict):
        mapping: Mapping[str, Any] = raw
        return "named" if _named_tool_choice(mapping) else "invalid"
    return "invalid"


def _function_call_fact(payload: Mapping[str, Any]) -> str:
    raw: Any = payload.get("function_call")
    if raw is None:
        return "absent"
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        return lowered if lowered in ("none", "auto") else "invalid"
    if isinstance(raw, dict):
        mapping: Mapping[str, Any] = raw
        name: Any = mapping.get("name")
        return "named" if isinstance(name, str) and name.strip() else "invalid"
    return "invalid"


@dataclass(frozen=True, slots=True)
class ToolsFacts:
    tools_declared: bool
    tools_invalid: bool
    tool_choice: str
    functions_declared: bool
    functions_invalid: bool
    function_call: str
    present_keys: tuple[str, ...] = ()

    @property
    def tools_active(self) -> bool:
        return (
            self.tools_invalid
            or (self.tools_declared and self.tool_choice != "none")
            or self.tool_choice in ("required", "named", "invalid")
        )

    @property
    def functions_active(self) -> bool:
        return (
            self.functions_invalid
            or (self.functions_declared and self.function_call != "none")
            or self.function_call in ("named", "invalid")
        )

    @property
    def active(self) -> bool:
        return self.tools_active or self.functions_active


@dataclass(frozen=True, slots=True)
class ZcToolsDecision:
    allow: bool
    code: str | None
    strip_keys: tuple[str, ...]
    reason: str


def read_tools_facts(payload: Mapping[str, Any]) -> ToolsFacts:
    tools_declared, tools_invalid = _collection_facts(payload, "tools")
    functions_declared, functions_invalid = _collection_facts(payload, "functions")
    present = tuple(key for key in TOOL_REQUEST_KEYS if key in payload)
    return ToolsFacts(
        tools_declared=tools_declared,
        tools_invalid=tools_invalid,
        tool_choice=_tool_choice_fact(payload),
        functions_declared=functions_declared,
        functions_invalid=functions_invalid,
        function_call=_function_call_fact(payload),
        present_keys=present,
    )


def _strip_keys_from_facts(facts: ToolsFacts) -> tuple[str, ...]:
    if facts.present_keys:
        return facts.present_keys
    keys: list[str] = []
    if facts.tools_declared or facts.tool_choice != "absent":
        keys.append("tools")
    if facts.tool_choice != "absent":
        keys.append("tool_choice")
    if facts.functions_declared or facts.function_call != "absent":
        keys.append("functions")
    if facts.function_call != "absent":
        keys.append("function_call")
    return tuple(keys)


def decide_zc_tools(
    profile_active: bool,
    facts: ToolsFacts,
    payload: Mapping[str, Any] | None = None,
) -> ZcToolsDecision:
    if not profile_active:
        return ZcToolsDecision(True, None, (), "standard_profile")
    if facts.active:
        return ZcToolsDecision(
            False, ZC_TOOLS_FORBIDDEN_CODE, (), _FORBIDDEN_REASON
        )
    if payload is not None:
        strip_keys = tuple(key for key in TOOL_REQUEST_KEYS if key in payload)
    else:
        strip_keys = _strip_keys_from_facts(facts)
    return ZcToolsDecision(True, None, strip_keys, "zero_canon_toolless_allowed")


def sanitize_toolless_payload(
    payload: Mapping[str, Any], strip_keys: tuple[str, ...]
) -> dict[str, Any]:
    forbidden = frozenset(strip_keys)
    return {key: value for key, value in payload.items() if key not in forbidden}
