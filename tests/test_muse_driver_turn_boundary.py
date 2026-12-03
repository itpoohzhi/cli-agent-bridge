"""Turn-boundary reset, fail-closed model and serve-args tests for the Muse driver (AD-001)."""

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterable
from typing import Any

import pytest

from adapters.stdio_drivers.muse_driver import _MUSE_SERVE_ARGS, MuseMspDriver
from adapters.stdio_drivers.muse_session_start import (
    SUPPORTED_MUSE_SERVE_FLAGS,
    unsupported_serve_flags,
)
from core.turn_usage import UsageUpdate

_LATE: dict[str, Any] = {
    "jsonrpc": "2.0",
    "method": "session/tokenUsage",
    "params": {"inputTokens": 21752, "outputTokens": 10, "cachedTokens": 16000, "cacheWriteTokens": 120},
}


class _EchoHandle:
    """Fake handle: records writes and acks every request that carries an id."""

    def __init__(self, lines: Iterable[str] = ()) -> None:
        self._lines: list[str] = list(lines)
        self.written: list[bytes] = []

    def write(self, payload: bytes) -> None:
        self.written.append(payload)
        msg = json.loads(payload)
        if msg.get("id") is not None:
            self._lines.append(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}))

    def read_line(self, timeout_s: float = 0.0) -> str | None:
        _ = timeout_s
        return self._lines.pop(0) if self._lines else None


def _stale() -> UsageUpdate:
    return UsageUpdate(1, 2, source="stale")


def test_prepare_turn_clears_late_usage() -> None:
    drv = MuseMspDriver()
    drv.last_late_usage = _stale()
    handle = _EchoHandle()
    assert drv.prepare_turn(handle, {"model": "muse-test-1"}, timeout_s=1.0) is True
    assert drv.last_late_usage is None
    assert len(handle.written) == 1


def test_prepare_turn_clears_late_usage_even_when_ack_fails() -> None:
    drv = MuseMspDriver()
    drv.last_late_usage = _stale()
    err_handle = _EchoHandle([json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "err"}})])
    assert drv.prepare_turn(err_handle, {"model": "muse-test-1"}, timeout_s=1.0) is False
    assert drv.last_late_usage is None


def test_encode_turn_clears_late_usage() -> None:
    drv = MuseMspDriver()
    drv.last_late_usage = _stale()
    line = drv.encode_turn("hello", {})
    assert json.loads(line)["method"] == "turn/start"
    assert drv.last_late_usage is None


def test_teardown_ack_still_captures_late_usage_and_keeps_it() -> None:
    drv = MuseMspDriver()
    handle = _EchoHandle([json.dumps(_LATE)])
    assert drv.perform_turn_teardown(handle, {}, timeout_s=1.0) is True
    got = drv.last_late_usage
    assert got is not None
    assert (got.input_tokens, got.cache_read_tokens, got.cache_creation_tokens) == (21752, 16000, 120)
    assert handle._lines == []


def test_late_usage_from_leave_is_cleared_by_next_turn() -> None:
    drv = MuseMspDriver()
    assert drv.perform_turn_teardown(_EchoHandle([json.dumps(_LATE)]), {}, timeout_s=1.0) is True
    assert drv.last_late_usage is not None
    _ = drv.encode_turn("next", {})
    assert drv.last_late_usage is None


@pytest.mark.parametrize("ctx", [None, {}, {"model": "   "}, {"model_id": ""}])
def test_prepare_turn_without_model_omits_model_id_and_never_uses_legacy_default(ctx: dict[str, Any] | None) -> None:
    drv = MuseMspDriver()
    handle = _EchoHandle()
    assert drv.prepare_turn(handle, ctx, timeout_s=1.0) is True
    assert len(handle.written) == 1
    sent = json.loads(handle.written[0])
    assert sent["method"] == "session/start"
    assert "modelId" not in sent["params"]
    assert b"muse-wonder" not in handle.written[0]


def test_prepare_turn_uses_configured_model_without_legacy_default() -> None:
    drv = MuseMspDriver({"model": "muse-cfg-1"})
    handle = _EchoHandle()
    assert drv.prepare_turn(handle, {}, timeout_s=1.0) is True
    assert len(handle.written) == 1
    sent = json.loads(handle.written[0])
    assert sent["method"] == "session/start"
    assert sent["params"]["modelId"] == "muse-cfg-1"
    assert b"muse-wonder" not in handle.written[0]


def test_prepare_turn_context_model_overrides_config() -> None:
    drv = MuseMspDriver({"model": "muse-cfg-1"})
    handle = _EchoHandle()
    assert drv.prepare_turn(handle, {"model_id": "muse-ctx-2"}, timeout_s=1.0) is True
    assert json.loads(handle.written[0])["params"]["modelId"] == "muse-ctx-2"


def test_serve_args_use_only_supported_flags() -> None:
    assert unsupported_serve_flags(_MUSE_SERVE_ARGS) == ()
    assert unsupported_serve_flags((*_MUSE_SERVE_ARGS, "--bogus")) == ("--bogus",)


@pytest.mark.skipif(not os.environ.get("MUSE_BIN_PATH"), reason="MUSE_BIN_PATH not set")
def test_live_muse_serve_help_lists_every_serve_flag() -> None:
    binary = os.environ["MUSE_BIN_PATH"]
    proc = subprocess.run(
        [binary, "serve", "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    help_text = proc.stdout + proc.stderr
    flags = [a for a in _MUSE_SERVE_ARGS if a.startswith("--")]
    assert set(flags) <= SUPPORTED_MUSE_SERVE_FLAGS
    missing = [flag for flag in flags if flag not in help_text]
    assert missing == []
