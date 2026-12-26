"""W14 golden tool-call envelope regressions (CLM-05, VER-002)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import NotRequired, TypedDict, cast

import pytest

from core.tool_call_envelope import EnvelopeKind, EnvelopeVerdict, extract_tool_call_name_strict
from core.tool_schema_subset import JsonSchema, normalize_tool_schemas


class CorpusCase(TypedDict):
    id: str
    raw: str
    kind: str
    reason: str
    kind_disabled: NotRequired[str]
    tools: NotRequired[dict[str, str] | None]
    name: NotRequired[str]
    arguments: NotRequired[dict[str, object]]
    telemetry_class: NotRequired[str]


class ToolBlockCorpus(TypedDict):
    schemas: dict[str, JsonSchema]
    cases: list[CorpusCase]


_CORPUS_PATH = Path(__file__).with_name("fixtures") / "tool_block_corpus.json"
_CORPUS = cast("ToolBlockCorpus", json.loads(_CORPUS_PATH.read_text(encoding="utf-8")))
_SCHEMAS = _CORPUS["schemas"]
_CASES = _CORPUS["cases"]
_ACCEPTED_KINDS = (EnvelopeKind.HOISTED, EnvelopeKind.STANDARD)
_TERMINAL_SCHEMAS = {"terminal": _SCHEMAS["terminal"]}
_OPENAI_TERMINAL = {
    "type": "function",
    "function": {"name": "terminal", "parameters": _SCHEMAS["terminal"]},
}


def _schemas_for(case: CorpusCase) -> dict[str, JsonSchema] | None:
    tools = case.get("tools", {"terminal": "terminal"})
    if tools is None:
        return None
    return {tool: _SCHEMAS[schema] for tool, schema in tools.items()}


def test_corpus_coverage() -> None:
    assert len({case["id"] for case in _CASES}) == len(_CASES) >= 24
    assert sum(case["kind"] not in _ACCEPTED_KINDS for case in _CASES) >= 21
    assert [case["id"] for case in _CASES if case["kind"] == EnvelopeKind.HOISTED] == ["terminal-hoist"]


@pytest.mark.parametrize("case", _CASES, ids=[case["id"] for case in _CASES])
@pytest.mark.parametrize("hoist_enabled", [True, False], ids=["hoist-on", "hoist-off"])
def test_golden_envelope(case: CorpusCase, hoist_enabled: bool) -> None:
    kind = EnvelopeKind(case["kind"] if hoist_enabled else case.get("kind_disabled", case["kind"]))
    reason = case["reason"]
    if not hoist_enabled and kind is EnvelopeKind.WRONG_ENVELOPE_ARGS_ONLY:
        reason = "hoist_disabled"
    accepted = kind in _ACCEPTED_KINDS
    expected = EnvelopeVerdict(
        kind=kind,
        name=case.get("name") if accepted else None,
        arguments=case.get("arguments") if accepted else None,
        reason=reason,
        telemetry_class=case.get("telemetry_class", kind.value),
    )
    verdict = extract_tool_call_name_strict(
        case["raw"], tool_schemas=_schemas_for(case),
        hoist_enabled=hoist_enabled, conflict_guard_enabled=True,
    )
    assert verdict == expected
    if not hoist_enabled:
        assert verdict.kind is not EnvelopeKind.HOISTED


@pytest.mark.parametrize("tool_schemas", [_TERMINAL_SCHEMAS, [_OPENAI_TERMINAL]], ids=["dict", "openai-list"])
def test_supported_schema_forms(tool_schemas: object) -> None:
    assert normalize_tool_schemas(tool_schemas) == _TERMINAL_SCHEMAS
    verdict = extract_tool_call_name_strict(
        '{"arguments":{"name":"terminal","command":"pwd"}}',
        tool_schemas=tool_schemas, hoist_enabled=True,
    )
    assert verdict == EnvelopeVerdict(EnvelopeKind.HOISTED, "terminal", {"command": "pwd"}, "ok", "hoisted")


@pytest.mark.parametrize(
    "tool_schemas",
    [(_OPENAI_TERMINAL,), [_OPENAI_TERMINAL, {}], [_OPENAI_TERMINAL, _OPENAI_TERMINAL]],
    ids=["tuple", "malformed-entry", "duplicate-tool"],
)
def test_unsupported_schema_forms_fail_closed(tool_schemas: object) -> None:
    assert normalize_tool_schemas(tool_schemas) is None
    verdict = extract_tool_call_name_strict(
        '{"arguments":{"name":"terminal","command":"pwd"}}',
        tool_schemas=tool_schemas, hoist_enabled=True,
    )
    assert verdict == EnvelopeVerdict(
        EnvelopeKind.WRONG_ENVELOPE_ARGS_ONLY, None, None, "undeclared_tool", "wrong_envelope_args_only",
    )
