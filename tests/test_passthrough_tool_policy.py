"""RED tests for core.passthrough_tool_policy (T-11 / AD-010 / QA-005)."""

import ast
import inspect
import json

import pytest

from core import passthrough_tool_policy
from core.passthrough_response_text import (
    NormalizerModeSpec,
    ToolMode,
    ToollessTagPolicy,
)
from core.passthrough_tool_policy import (
    allows_prose_tags,
    reject_native_tool_calls,
    strict_live_for_mode,
    tool_policy_fingerprint,
)

_FORBIDDEN_IO_MODULES = frozenset(
    {
        "asyncio",
        "http",
        "httpx",
        "io",
        "logging",
        "os",
        "pathlib",
        "requests",
        "socket",
        "subprocess",
        "threading",
        "urllib",
    }
)


def _imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def test_passthrough_tool_policy_module_is_pure_without_io() -> None:
    source = inspect.getsource(passthrough_tool_policy)
    tree = ast.parse(source)
    assert _imported_roots(tree).isdisjoint(_FORBIDDEN_IO_MODULES)
    called_names = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert called_names.isdisjoint({"open", "print"})


@pytest.mark.parametrize(
    ("mode", "policy", "expected_allows", "expected_strict"),
    [
        (ToolMode.FORBID, ToollessTagPolicy.TEXT, True, False),
        (ToolMode.OFF, ToollessTagPolicy.TEXT, True, False),
        (ToolMode.FORBID, ToollessTagPolicy.ERROR, False, True),
        (ToolMode.OFF, ToollessTagPolicy.ERROR, False, True),
        (ToolMode.EMULATE, ToollessTagPolicy.TEXT, False, True),
        (ToolMode.EMULATE, ToollessTagPolicy.ERROR, False, True),
    ],
)
def test_prose_tag_allowance_and_strict_live_matrix(
    mode: ToolMode,
    policy: ToollessTagPolicy,
    expected_allows: bool,
    expected_strict: bool,
) -> None:
    spec = NormalizerModeSpec(mode, policy)
    assert allows_prose_tags(spec) is expected_allows
    assert strict_live_for_mode(spec) is expected_strict
    assert strict_live_for_mode(spec) is (not allows_prose_tags(spec))


@pytest.mark.parametrize(
    "policy",
    [ToollessTagPolicy.TEXT, ToollessTagPolicy.ERROR],
)
def test_reject_native_tool_calls_always_true_for_forbid(
    policy: ToollessTagPolicy,
) -> None:
    forbid_spec = NormalizerModeSpec(ToolMode.FORBID, policy)
    emulate_spec = NormalizerModeSpec(ToolMode.EMULATE, policy)
    assert reject_native_tool_calls(forbid_spec) is True
    assert reject_native_tool_calls(emulate_spec) is False


def test_tool_policy_fingerprint_contains_only_sanitized_fields() -> None:
    spec = NormalizerModeSpec(ToolMode.FORBID, ToollessTagPolicy.TEXT)
    fp = tool_policy_fingerprint(
        spec,
        stream=True,
        schema_count=0,
        fail_class="prose_allowed",
    )
    assert set(fp.keys()) == {
        "mode",
        "policy",
        "stream",
        "schema_count",
        "fail_class",
    }
    assert fp == {
        "mode": spec.mode.value,
        "policy": spec.policy.value,
        "stream": True,
        "schema_count": 0,
        "fail_class": "prose_allowed",
    }
    default_fp = tool_policy_fingerprint(spec, stream=False, schema_count=2)
    assert default_fp["fail_class"] == ""
    assert default_fp["stream"] is False
    assert default_fp["schema_count"] == 2
    assert json.loads(json.dumps(fp)) == fp
