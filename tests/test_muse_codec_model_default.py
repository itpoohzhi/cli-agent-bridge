# pyright: reportAny=false, reportExplicitAny=false
"""Tests for the Muse codec session/start model default removal (AD-001)."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any, cast

import pytest

from adapters.stdio_drivers import muse_codec
from adapters.stdio_drivers.muse_codec import build_session_start_msg

_SID = "01a207b5-1059-769b-811d-f883fc588969"
_CMD = "01a207b5-1059-769b-811d-f883fc588970"
_BLOCKED = "muse-wonder-" + "1.0"


def _decode(raw: bytes) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(raw))


def test_explicit_model_is_passed_through() -> None:
    msg = _decode(build_session_start_msg(_SID, "muse-ember-1.0", command_id=_CMD))
    assert msg["params"]["modelId"] == "muse-ember-1.0"


@pytest.mark.parametrize("model", [None, ""])
def test_falsy_model_omits_model_id(model: str | None) -> None:
    msg = _decode(build_session_start_msg(_SID, model, command_id=_CMD))
    assert "modelId" not in msg["params"]


def test_model_defaults_to_none_when_omitted() -> None:
    default = inspect.signature(build_session_start_msg).parameters["model_id"].default
    assert default is None
    msg = _decode(build_session_start_msg(_SID, command_id=_CMD))
    assert "modelId" not in msg["params"]


@pytest.mark.parametrize("model", [None, "muse-ember-1.0"])
def test_other_session_start_params_unchanged(model: str | None) -> None:
    msg = _decode(build_session_start_msg(_SID, model, "allowAll", command_id=_CMD, request_id=7))
    assert msg["jsonrpc"] == "2.0"
    assert msg["method"] == "session/start"
    assert msg["id"] == 7
    params = msg["params"]
    assert params["commandId"] == _CMD
    assert params["sessionId"] == _SID
    assert params["approvalMode"] == "allowAll"
    assert "config" not in params
    assert set(params) - {"modelId"} == {"commandId", "sessionId", "approvalMode"}


def test_default_approval_mode_and_request_id_unchanged() -> None:
    msg = _decode(build_session_start_msg(_SID, "muse-ember-1.0"))
    assert msg["id"] == 2
    assert msg["params"]["approvalMode"] == "denyUnmatched"
    assert msg["params"]["commandId"]


def test_clear_developer_prompt_still_applied() -> None:
    msg = _decode(build_session_start_msg(_SID, None, clear_developer_prompt=True))
    assert msg["params"]["config"] == {"developerPrompt": None}
    assert "modelId" not in msg["params"]


def test_blocked_model_literal_absent_from_codec_source() -> None:
    source = Path(inspect.getfile(muse_codec)).read_text(encoding="utf-8")
    assert _BLOCKED not in source
    assert len(source.splitlines()) <= 299
