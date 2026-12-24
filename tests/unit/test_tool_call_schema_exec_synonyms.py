"""Двусторонняя канонизация exec-синонимов по объявленным схемам."""

from __future__ import annotations

import pytest

from core.tool_call_schema_policy import canonicalize_tool_invocation


def _schemas(names: tuple[str, ...]) -> dict[str, object]:
    return {
        name: {
            "type": "function",
            "function": {
                "name": name,
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
            },
        }
        for name in names
    }


@pytest.mark.parametrize(
    ("called", "declared", "expected"),
    [
        ("bash", ("terminal",), "terminal"),
        ("run_command", ("terminal",), "terminal"),
        ("terminal", ("bash",), "bash"),
        ("execute", ("execute",), "execute"),
        ("bash", ("terminal", "execute"), "bash"),
        ("bash", None, "bash"),
    ],
)
def test_exec_synonym_resolution(
    called: str, declared: tuple[str, ...] | None, expected: str
) -> None:
    schemas = None if declared is None else _schemas(declared)
    result = canonicalize_tool_invocation(called, {"command": "id"}, schemas)
    assert result == (expected, {"command": "id"})
