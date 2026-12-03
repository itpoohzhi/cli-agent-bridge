from __future__ import annotations

# Пропагация reasoning effort в тело loopback proxy: приоритет, фильтрация, allowlist.

import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from core.native_turn_context import NativeTurnPayload
from core.stdio_resident.bridge_proxy_payload import (
    BridgeProxyOptions,
    build_bridge_proxy_body,
)

ALLOWED = {
    "model",
    "messages",
    "stream",
    "prompt_cache_key",
    "reasoning_effort",
    "tools",
    "tool_choice",
    "stream_options",
}


class _Native:
    """Duck-typed stub NativeTurnPayload."""

    def __init__(self, effort: object = None, reasoning: object = None) -> None:
        self.reasoning_effort = effort
        self.reasoning = reasoning
        self.prompt_cache_key = "ck"

    def to_messages_list(self) -> list[dict[str, object]]:
        return [{"role": "user", "content": "native"}]

    def to_tools_list(self) -> list[dict[str, object]]:
        return [{"type": "function", "function": {"name": "f"}}]

    def to_tool_choice(self) -> object:
        return "auto"

    def to_stream_options(self) -> dict[str, object]:
        return {"include_usage": True}


def _body(
    opt: str | None = None, native: object = None, *, stream: bool = False
) -> dict[str, object]:
    payload = cast(NativeTurnPayload, native) if native is not None else None
    opts = BridgeProxyOptions(reasoning_effort=opt, native_payload=payload)
    return build_bridge_proxy_body("m", "p", opts, stream=stream)


@pytest.mark.parametrize(
    ("opt", "attr", "nested", "expected"),
    [
        ("o", "a", "n", "o"),
        (None, "a", "n", "a"),
        (None, None, "n", "n"),
        (None, None, None, None),
        ("   ", "a", "n", "a"),
        ("", "   ", "n", "n"),
        ("   ", "\t", " ", None),
        (" high ", None, None, "high"),
    ],
)
def test_precedence_table(
    opt: str | None, attr: str | None, nested: str | None, expected: str | None
) -> None:
    reasoning = {"effort": nested} if nested is not None else None
    body = _body(opt, _Native(attr, reasoning))
    assert body.get("reasoning_effort") == expected


def test_options_without_native_payload() -> None:
    assert _body("low")["reasoning_effort"] == "low"
    assert "reasoning_effort" not in _body()
    assert "reasoning_effort" not in _body("   ")


@pytest.mark.parametrize("bad", [5, 1.5, True, ["high"], {"a": 1}, b"high", object()])
def test_non_string_attr_ignored(bad: object) -> None:
    assert "reasoning_effort" not in _body(None, _Native(bad, None))
    fallback = _body(None, _Native(bad, {"effort": "n"}))
    assert fallback["reasoning_effort"] == "n"


@pytest.mark.parametrize(
    "bad",
    [None, "high", ["effort"], {"effort": 3}, {"effort": None}, {"other": "x"}, {"effort": "  "}],
)
def test_invalid_reasoning_container_ignored(bad: object) -> None:
    assert "reasoning_effort" not in _body(None, _Native(None, bad))


@pytest.mark.parametrize("stream", [False, True])
def test_body_keys_subset_of_allowlist(stream: bool) -> None:
    reasoning = {"effort": "low", "summary": "auto"}
    body = _body(None, _Native(None, reasoning), stream=stream)
    assert body["reasoning_effort"] == "low"
    assert set(body) <= ALLOWED
    assert "reasoning" not in body
    assert "summary" not in body


def test_full_allowlist_with_all_sources() -> None:
    body = _body("high", _Native("mid", {"effort": "low"}))
    assert set(body) == ALLOWED
    assert body["reasoning_effort"] == "high"


def test_existing_payload_tests_pass_unmodified() -> None:
    target = Path(__file__).with_name("test_stdio_resident_bridge_proxy_payload.py")
    assert target.is_file()
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
