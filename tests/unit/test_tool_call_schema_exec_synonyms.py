"""Двусторонняя канонизация exec-синонимов по объявленным схемам."""

from __future__ import annotations

import pytest

from core.tool_call_schema_policy import canonicalize_tool_invocation, resolve_exec_tool_name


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


@pytest.mark.parametrize("called", ["bash", "terminal"])
def test_dual_declared_exec_names_are_preserved(called: str) -> None:
    result = canonicalize_tool_invocation(called, {"command": "id"}, _schemas(("bash", "terminal")))
    assert result == (called, {"command": "id"})


@pytest.mark.parametrize("alias", ["cmd", "CommandLine", "script"])
def test_renamed_exec_tool_normalizes_command_alias(alias: str) -> None:
    arguments: dict[str, object] = {alias: "id", "description": "d"}
    result = canonicalize_tool_invocation("bash", arguments, _schemas(("terminal",)))
    assert result == ("terminal", {"command": "id"})
    assert arguments == {alias: "id", "description": "d"}


@pytest.mark.parametrize(
    ("called", "declared", "expected"),
    [
        ("bash", ("terminal",), "terminal"),
        ("terminal", ("bash",), "bash"),
        ("bash", ("terminal", "execute"), "bash"),
        ("terminal", None, "bash"),
    ],
)
def test_resolve_exec_tool_name_parity(
    called: str, declared: tuple[str, ...] | None, expected: str
) -> None:
    schemas = None if declared is None else _schemas(declared)
    assert resolve_exec_tool_name(called, schemas) == expected
    assert canonicalize_tool_invocation(called, {}, schemas)[0] == expected


@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "id", "cmd": "pwd", "description": "d"},
        {"command": "id", "description": "d"},
    ],
)
def test_renamed_exec_tool_drops_extras_when_command_present(
    arguments: dict[str, object],
) -> None:
    original = dict(arguments)
    result = canonicalize_tool_invocation("bash", arguments, _schemas(("terminal",)))
    assert result == ("terminal", {"command": "id"})
    assert arguments == original


def test_resolve_exec_tool_name_keeps_non_exec_tool() -> None:
    assert resolve_exec_tool_name("read_file", _schemas(("terminal",))) == "read_file"
    assert resolve_exec_tool_name("read_file", None) == "read_file"


def test_resolve_exec_tool_name_without_bash_fallback() -> None:
    resolved = resolve_exec_tool_name("terminal", None, fallback_to_bash_without_schema=False)
    assert resolved == "terminal"
