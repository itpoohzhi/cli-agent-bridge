"""Совместимость промпта с выключенной политикой комментариев."""

from __future__ import annotations

from hashlib import sha256

import pytest

from core.exec_profile_codex_context import _thread_event
from core.stdio_resident.codex_commentary_policy import (
    COMMENTARY_NO_STOP_DIRECTIVE,
    COMMENTARY_POLICY_ENV,
)
from core.stdio_resident.codex_tool_suppression import (
    SUPPRESSION_DEVELOPER_INSTRUCTIONS,
    resolve_suppression_developer_instructions,
)


@pytest.mark.parametrize("raw", [None, "OFF", "invalid"])
def test_off_preserves_suppression_prompt_bytes(
    monkeypatch: pytest.MonkeyPatch, raw: str | None
) -> None:
    if raw is None:
        monkeypatch.delenv(COMMENTARY_POLICY_ENV, raising=False)
    else:
        monkeypatch.setenv(COMMENTARY_POLICY_ENV, raw)
    base = SUPPRESSION_DEVELOPER_INSTRUCTIONS.encode("utf-8")
    assert (
        sha256(base).hexdigest()
        == "a9396fcf4c24100fe90ffd3d8e4ceaf1fcafeb106a58da836467675d81d433fc"
    )
    assert resolve_suppression_developer_instructions().encode("utf-8") == base
    assert _thread_event({"suppress_builtin_tools": True}, False).payload[
        "developer_instructions"
    ] == (SUPPRESSION_DEVELOPER_INSTRUCTIONS)


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_enabled_modes_add_only_tag_free_directive(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, mode)
    assert "<" not in COMMENTARY_NO_STOP_DIRECTIVE
    assert ">" not in COMMENTARY_NO_STOP_DIRECTIVE
    expected = f"{SUPPRESSION_DEVELOPER_INSTRUCTIONS} {COMMENTARY_NO_STOP_DIRECTIVE}"
    assert (
        resolve_suppression_developer_instructions({COMMENTARY_POLICY_ENV: mode})
        == expected
    )
    assert resolve_suppression_developer_instructions() == expected
    assert (
        _thread_event({"suppress_builtin_tools": True}, False).payload[
            "developer_instructions"
        ]
        == expected
    )
    assert (
        "developer_instructions"
        not in _thread_event({"suppress_builtin_tools": False}, False).payload
    )
