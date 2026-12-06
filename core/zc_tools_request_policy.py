"""Чистая доменная политика инструментов и возможностей Zero-Canon."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, cast

ZC_TOOLS_FORBIDDEN_CODE: Final[str] = "zero_canon_tools_forbidden"
ZC_CAPABILITY_FORBIDDEN_CODE: Final[str] = "zero_canon_capability_forbidden"
_CAPABILITY_KEYS: Final = ("agent_tools", "emulate_tools", "autonomy", "cwd")
TOOL_REQUEST_KEYS: Final[tuple[str, ...]] = (
    "tools",
    "tool_choice",
    "functions",
    "function_call",
)
_FORBIDDEN_REASON: Final = "Zero-Canon profile forbids active tools on this endpoint"


def _collection_facts(payload: Mapping[str, object], key: str) -> tuple[bool, bool]:
    raw: object = payload.get(key)
    if raw is None:
        return (False, False)
    if not isinstance(raw, list):
        return (False, True)
    items = cast(list[object], raw)
    if any(not isinstance(item, dict) for item in items):
        return (False, True)
    return (bool(items), False)


def _named_tool_choice(mapping: Mapping[str, object]) -> bool:
    name: object = mapping.get("name")
    if isinstance(name, str) and name.strip() != "":
        return True
    if mapping.get("type") != "function":
        return False
    function: object = mapping.get("function")
    if not isinstance(function, dict):
        return False
    inner = cast(Mapping[str, object], function)
    inner_name: object = inner.get("name")
    return isinstance(inner_name, str) and inner_name.strip() != ""


def _tool_choice_fact(payload: Mapping[str, object]) -> str:
    raw: object = payload.get("tool_choice")
    if raw is None:
        return "absent"
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        return lowered if lowered in ("none", "auto", "required") else "invalid"
    if isinstance(raw, dict):
        mapping = cast(Mapping[str, object], raw)
        return "named" if _named_tool_choice(mapping) else "invalid"
    return "invalid"


def _function_call_fact(payload: Mapping[str, object]) -> str:
    raw: object = payload.get("function_call")
    if raw is None:
        return "absent"
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        return lowered if lowered in ("none", "auto") else "invalid"
    if isinstance(raw, dict):
        mapping = cast(Mapping[str, object], raw)
        name: object = mapping.get("name")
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
    capability_forbidden: bool = False
    exec_profile_header_present: bool = False
    capability_keys: tuple[str, ...] = ()
    strip_extra_body_keys: tuple[str, ...] = ()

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
    strip_extra_body_keys: tuple[str, ...] = ()


def _review_conflicts(payload: Mapping[str, object]) -> bool:
    if "review_profile" not in payload:
        return False
    value: object = payload["review_profile"]
    return not isinstance(value, str) or value.strip().lower() != "zero-canon"


def _mapping_capability_forbidden(mapping: Mapping[str, object]) -> bool:
    if any(
        mapping.get(key) is not None and mapping[key] is not False
        for key in ("agent_tools", "emulate_tools")
    ):
        return True
    autonomy: object = mapping.get("autonomy")
    if autonomy is not None and (
        not isinstance(autonomy, str) or autonomy.strip().lower() != "off"
    ):
        return True
    return _review_conflicts(mapping)


def _nested_tools_active(nested: Mapping[str, object]) -> bool:
    tools_declared, tools_invalid = _collection_facts(nested, "tools")
    functions_declared, functions_invalid = _collection_facts(nested, "functions")
    return ToolsFacts(
        tools_declared, tools_invalid, _tool_choice_fact(nested),
        functions_declared, functions_invalid, _function_call_fact(nested),
    ).active


def _capability_forbidden(payload: Mapping[str, object]) -> bool:
    if _mapping_capability_forbidden(payload):
        return True
    extra: object = payload.get("extra_body")
    if extra is not None and not isinstance(extra, dict):
        return True
    if isinstance(extra, dict):
        nested = cast(Mapping[str, object], extra)
        return _mapping_capability_forbidden(nested) or _nested_tools_active(nested)
    return False


def _exec_header_present(
    headers: Mapping[str, object] | Sequence[tuple[str, str]] | None,
) -> bool:
    if headers is None:
        return False
    names = (k for k, _ in headers) if isinstance(headers, Sequence) else headers.keys()
    return any(name.lower() == "x-exec-profile" for name in names)


def read_tools_facts(
    payload: Mapping[str, object],
    headers: Mapping[str, object] | Sequence[tuple[str, str]] | None = None,
) -> ToolsFacts:
    tools_declared, tools_invalid = _collection_facts(payload, "tools")
    functions_declared, functions_invalid = _collection_facts(payload, "functions")
    present = tuple(key for key in TOOL_REQUEST_KEYS if key in payload)
    extra: object = payload.get("extra_body")
    return ToolsFacts(
        tools_declared=tools_declared,
        tools_invalid=tools_invalid,
        tool_choice=_tool_choice_fact(payload),
        functions_declared=functions_declared,
        functions_invalid=functions_invalid,
        function_call=_function_call_fact(payload),
        present_keys=present,
        capability_forbidden=_capability_forbidden(payload),
        exec_profile_header_present=_exec_header_present(headers),
        capability_keys=tuple(key for key in _CAPABILITY_KEYS if key in payload),
        strip_extra_body_keys=tuple(
            key for key in (*TOOL_REQUEST_KEYS, *_CAPABILITY_KEYS) if key in extra
        )
        if isinstance(extra, dict)
        else (),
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
    payload: Mapping[str, object] | None = None,
) -> ZcToolsDecision:
    if not profile_active:
        return ZcToolsDecision(True, None, (), "standard_profile")
    current = read_tools_facts(payload) if payload is not None else facts
    if facts.active or current.active:
        return ZcToolsDecision(False, ZC_TOOLS_FORBIDDEN_CODE, (), _FORBIDDEN_REASON)
    if (
        facts.capability_forbidden
        or current.capability_forbidden
        or facts.exec_profile_header_present
    ):
        return ZcToolsDecision(
            False,
            ZC_CAPABILITY_FORBIDDEN_CODE,
            (),
            "Zero-Canon profile forbids execution capabilities on this endpoint",
        )
    strip_keys = _strip_keys_from_facts(current) + current.capability_keys
    return ZcToolsDecision(
        True,
        None,
        strip_keys,
        "zero_canon_toolless_allowed",
        current.strip_extra_body_keys,
    )


def sanitize_toolless_payload(
    payload: Mapping[str, object],
    strip_keys: tuple[str, ...],
    strip_extra_body_keys: tuple[str, ...] = (),
) -> dict[str, object]:
    forbidden = frozenset(strip_keys)
    cleaned = {key: value for key, value in payload.items() if key not in forbidden}
    extra: object = cleaned.get("extra_body")
    if isinstance(extra, Mapping):
        nested = cast(Mapping[str, object], extra)
        cleaned["extra_body"] = {
            key: value
            for key, value in nested.items()
            if key not in strip_extra_body_keys
        }
    return cleaned
