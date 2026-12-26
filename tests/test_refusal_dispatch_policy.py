"""Тесты чистых правил диспетчеризации отказов."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import cast

import pytest

from core.refusal_dispatch_policy import (
    AttemptErrorAction,
    classify_attempt_error,
    effective_recorded_refusal,
    encode_sq_gate_refusal_wire,
    is_sq_outcome_eligible,
    unpack_sq_gate_refusal_message,
)
from core.refusal_error_view import MAX_REFUSAL_ERROR_WIRE_BYTES
from core.refusal_policy import SQGateRefusal
from core.route_attempts import RouteRefusal

_SCAN_BYTES = 512
_MAX_CHAR_WIRE_BYTES = 6
_MAX_MODULE_LINES = 150
_MAX_FUNCTION_LINES = 40
_MAX_ARGS = 5
_MAX_COMPLEXITY = 10
_MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "core" / "refusal_dispatch_policy.py"
)
_ALLOWED_IMPORTS = {
    "__future__",
    "json",
    "enum",
    "core.refusal_error_view",
    "core.refusal_policy",
    "core.route_attempts",
    "core.sq_http_boundary",
}


class _IneligibleError(RuntimeError):
    sq_outcome_eligible: bool = False


def _error_of(wire: bytes) -> dict[str, str]:
    parsed = cast("dict[str, dict[str, str]]", json.loads(wire.decode("utf-8")))
    return parsed["error"]


def test_sq_gate_refusal_is_not_eligible() -> None:
    # Обход конструктора: проверяется только тип объекта
    refusal = SQGateRefusal.__new__(SQGateRefusal)
    assert is_sq_outcome_eligible(refusal) is False


@pytest.mark.parametrize(
    "error",
    [_IneligibleError("local"), RuntimeError("sq_storage_fail_closed")],
)
def test_local_errors_are_neutral(error: BaseException) -> None:
    assert is_sq_outcome_eligible(error) is False
    assert classify_attempt_error(error) is AttemptErrorAction.LOCAL_NEUTRAL


@pytest.mark.parametrize("status", [429, 503])
def test_route_refusal_is_upstream(status: int) -> None:
    error = RouteRefusal(status)
    assert is_sq_outcome_eligible(error) is True
    assert classify_attempt_error(error) is AttemptErrorAction.UPSTREAM_REFUSAL


def test_plain_exception_is_other() -> None:
    error = RuntimeError("boom")
    assert is_sq_outcome_eligible(error) is True
    assert classify_attempt_error(error) is AttemptErrorAction.OTHER_EXCEPTION


def test_wire_shape_and_key_order() -> None:
    wire = encode_sq_gate_refusal_wire("penalized")
    error = _error_of(wire)
    assert list(error) == ["code", "type", "message"]
    assert error["code"] == error["type"] == "model_penalized"
    assert wire == (
        b'{"error":{"code":"model_penalized",'
        b'"type":"model_penalized","message":"penalized"}}'
    )


@pytest.mark.parametrize(
    "message",
    ["a" * 10_000, '"\\\n' + "я" * 3000, "\x00" * 10_000, "🙂" * 5000],
    ids=["ascii", "cyrillic", "control", "emoji"],
)
def test_long_message_is_truncated_safely(message: str) -> None:
    wire = encode_sq_gate_refusal_wire(message)
    error = _error_of(wire)
    assert len(wire) <= MAX_REFUSAL_ERROR_WIRE_BYTES
    assert b'"code":"model_penalized"' in wire[:_SCAN_BYTES]
    assert message.startswith(error["message"])
    if error["message"] != message:
        assert len(wire) > MAX_REFUSAL_ERROR_WIRE_BYTES - _MAX_CHAR_WIRE_BYTES


def test_empty_message_and_custom_code() -> None:
    error = _error_of(encode_sq_gate_refusal_wire("", "custom_code"))
    assert error == {"code": "custom_code", "type": "custom_code", "message": ""}


def test_lone_surrogate_is_replaced() -> None:
    error = _error_of(encode_sq_gate_refusal_wire("a\ud800b"))
    assert error["message"] == "a?b"


def test_oversized_error_code_is_rejected() -> None:
    code = "x" * MAX_REFUSAL_ERROR_WIRE_BYTES
    with pytest.raises(ValueError, match="does not fit"):
        _ = encode_sq_gate_refusal_wire("message", code)


@pytest.mark.parametrize("message", ["", 'Отказ: "quoted"\n\\tail', '{"a":1}'])
def test_unpack_round_trip(message: str) -> None:
    wire = encode_sq_gate_refusal_wire(message)
    assert unpack_sq_gate_refusal_message(wire) == message
    assert unpack_sq_gate_refusal_message(bytearray(wire)) == message
    assert unpack_sq_gate_refusal_message(wire.decode("utf-8")) == message


@pytest.mark.parametrize(
    "raw",
    [
        "plain text",
        "{broken",
        "[1]",
        '"string"',
        '{"message":"top"}',
        '{"error":"flat"}',
        '{"error":{}}',
        '{"error":{"message":5}}',
    ],
)
def test_unpack_falls_back_to_raw(raw: str) -> None:
    encoded = raw.encode("utf-8")
    assert unpack_sq_gate_refusal_message(raw) == raw
    assert unpack_sq_gate_refusal_message(encoded) == raw
    assert unpack_sq_gate_refusal_message(bytearray(encoded)) == raw


def test_unpack_ignores_invalid_utf8() -> None:
    assert unpack_sq_gate_refusal_message(b"ab\xffcd") == "abcd"


def test_effective_refusal_keeps_raw() -> None:
    raw = RuntimeError("boom")
    assert effective_recorded_refusal(raw, None) is raw


def test_effective_refusal_prefers_recorded() -> None:
    raw = RuntimeError("boom")
    recorded = RouteRefusal(429)
    assert effective_recorded_refusal(raw, recorded) is recorded
    assert raw.args == ("boom",)
    assert vars(raw) == {}
    assert raw.__cause__ is None
    assert raw.__context__ is None


def _complexity(function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    branches = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.Assert)
    score = 1
    for node in ast.walk(function):
        if isinstance(node, (*branches, ast.ExceptHandler, ast.match_case)):
            score += 1
        elif isinstance(node, ast.BoolOp):
            score += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            score += 1 + len(node.ifs)
    return score


def _arg_count(args: ast.arguments) -> int:
    named = len(args.posonlyargs) + len(args.args) + len(args.kwonlyargs)
    return named + (args.vararg is not None) + (args.kwarg is not None)


def test_module_budgets() -> None:
    source = _MODULE_PATH.read_text(encoding="utf-8")
    assert len(source.splitlines()) <= _MAX_MODULE_LINES
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        length = (node.end_lineno or node.lineno) - node.lineno + 1
        assert length <= _MAX_FUNCTION_LINES, node.name
        assert _arg_count(node.args) <= _MAX_ARGS, node.name
        assert _complexity(node) <= _MAX_COMPLEXITY, node.name


def test_encode_rejects_oversized_error_code_before_serialization() -> None:
    import pytest

    from core import refusal_dispatch_policy as policy

    def fail_dumps(*args: object, **kwargs: object) -> str:
        raise AssertionError("json.dumps must not run")

    oversized = "e" * (policy.MAX_REFUSAL_ERROR_WIRE_BYTES + 1)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(policy.json, "dumps", fail_dumps)
        with pytest.raises(ValueError, match="does not fit"):
            policy.encode_sq_gate_refusal_wire("message", oversized)


def test_unpack_skips_json_loads_for_oversized_body() -> None:
    import pytest

    from core import refusal_dispatch_policy as policy

    def fail_loads(*args: object, **kwargs: object) -> object:
        raise AssertionError("json.loads must not run")

    limit = policy.MAX_REFUSAL_ERROR_WIRE_BYTES
    text = '{"error": {"message": "' + "m" * limit + '"}}'
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(policy.json, "loads", fail_loads)
        for body in (text, text.encode("utf-8"), bytearray(text, "utf-8")):
            assert policy.unpack_sq_gate_refusal_message(body) == text[:limit]


def test_module_imports_are_allowed() -> None:
    imported: set[str] = set()
    for node in ast.walk(ast.parse(_MODULE_PATH.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= _ALLOWED_IMPORTS
