from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.stdio_drivers.muse_driver import MuseMspDriver
from adapters.stdio_drivers.muse_session_lifecycle import MuseRetainingDriver
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.mcp_capture_server import (
    TurnMcpSessionSpec,
    TurnWireSessionScope,
)
from core.stdio_resident.slot_mcp_gateway import (
    SlotMcpGatewayRegistry,
    build_or_reuse_turn_mcp_context,
)


class FakeHandle:
    generation: int = 1
    ephemeral: bool = False
    slot_id: str = "slot-1"
    pid: int = 12345

    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.responses: deque[str] = deque()

    def write(self, data: bytes) -> None:
        for line in data.splitlines():
            message = cast(dict[str, object], json.loads(line))
            self.sent.append(message)
            if message.get("method") in {"session/start", "session/leave"}:
                params = cast(dict[str, object], message.get("params", {}))
                self.responses.append(json.dumps({
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"sessionId": params.get("sessionId")},
                }) + "\n")

    def read_line(self, timeout_s: float = 5.0) -> str | None:
        del timeout_s
        return self.responses.popleft() if self.responses else None


def _spec(url: str, digest: str, persistent: bool) -> TurnMcpSessionSpec:
    return TurnMcpSessionSpec(
        mcp_url=url,
        bearer_token="test-bearer-token",
        server_name="bridge",
        suppress_host_tools=False,
        emulate_tools=True,
        clean_cli_home=False,
        allowed_tool_names=frozenset({"alpha"}),
        tool_schemas_digest=digest,
        persistent_gateway=persistent,
        gateway_kind="persistent" if persistent else "ephemeral",
        gateway_epoch=1,
    )


def _context(action: str = "full", fallback: str = "FULL_T1") -> dict[str, Any]:
    return {
        "conversation_key": "persistent-mcp-conversation",
        "principal_hash": "persistent-mcp-principal",
        "review_profile": "standard",
        "cwd": "/tmp/muse-ws",
        "tracker_action": action,
        "_full_prompt_fallback": fallback,
    }


def _wire(data: bytes) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(data))


def _prepare(
    driver: MuseRetainingDriver,
    handle: FakeHandle,
    context: dict[str, Any],
) -> str:
    assert driver.prepare_turn(cast(Any, handle), context, timeout_s=5.0)
    message = _wire(driver.encode_turn("PROBE", context))
    assert message["method"] == "turn/start"
    sid = message["params"]["sessionId"]
    assert isinstance(sid, str) and sid
    return sid


def _assert_cancel(payload: bytes | None, sid: str, turn_id: str) -> None:
    assert payload is not None, "each retained turn must bind its cancel builder"
    message = _wire(payload)
    assert message["jsonrpc"] == "2.0"
    assert message["method"] == "turn/cancel"
    assert message["params"]["sessionId"] == sid
    assert message["params"]["turnId"] == turn_id


def _commit(
    driver: MuseRetainingDriver,
    handle: FakeHandle,
    context: dict[str, Any],
) -> None:
    context["_turn_ok"] = True
    assert driver.perform_turn_teardown(cast(Any, handle), context, timeout_s=2.0)


def _starts(handle: FakeHandle) -> list[dict[str, object]]:
    return [item for item in handle.sent if item.get("method") == "session/start"]


def _envelope() -> Any:
    return SimpleNamespace(
        exec_plan=SimpleNamespace(execution_mode="local"),
        emulate_tools=True,
        tool_schemas={
            "alpha": {
                "type": "function",
                "function": {
                    "name": "alpha",
                    "description": "a",
                    "parameters": {
                        "type": "object", "properties": {}, "required": [],
                    },
                },
            },
        },
        tool_choice="auto",
        is_zero_canon=False,
        review_profile="standard",
    )


def _unbind(registry: SlotMcpGatewayRegistry, handle: FakeHandle, seq: int) -> None:
    registry.unbind_turn(cast(Any, handle), seq, 2.0)


def test_retained_muse_turn_rebinds_cancel_builder_on_t2_and_t3() -> None:
    driver = MuseRetainingDriver()
    assert isinstance(driver, MuseMspDriver)
    handle = FakeHandle()
    spec = _spec("http://127.0.0.1:41001/mcp", "digest-v1", True)
    ctx1 = _context()
    with TurnWireSessionScope.bind(spec) as scope1:
        sid1 = _prepare(driver, handle, ctx1)
        _assert_cancel(scope1.build_cancel_payload({"turn_id": "turn-1"}), sid1, "turn-1")
        _commit(driver, handle, ctx1)
    ctx2 = _context("delta", "FULL_T2")
    with TurnWireSessionScope.bind(spec) as scope2:
        sid2 = _prepare(driver, handle, ctx2)
        assert sid2 == sid1
        _assert_cancel(scope2.build_cancel_payload({"turn_id": "turn-2"}), sid1, "turn-2")
        _commit(driver, handle, ctx2)
    ctx3 = _context("delta", "FULL_T3")
    with TurnWireSessionScope.bind(spec) as scope3:
        sid3 = _prepare(driver, handle, ctx3)
        assert sid3 == sid1
        _assert_cancel(scope3.build_cancel_payload({"turn_id": "turn-3"}), sid1, "turn-3")
        _commit(driver, handle, ctx3)
    assert len(_starts(handle)) == 1


def test_ephemeral_listener_never_reuses_stale_url() -> None:
    driver = MuseRetainingDriver()
    handle = FakeHandle()
    ctx1 = _context()
    with TurnWireSessionScope.bind(
        _spec("http://127.0.0.1:41001/mcp", "digest-v1", False)
    ):
        sid1 = _prepare(driver, handle, ctx1)
        _commit(driver, handle, ctx1)
    ctx2 = _context("delta", "FULL_T2")
    with TurnWireSessionScope.bind(
        _spec("http://127.0.0.1:41002/mcp", "digest-v1", False)
    ):
        sid2 = _prepare(driver, handle, ctx2)
        assert sid2 != sid1, "a replaced ephemeral listener requires a fresh session"
        starts = _starts(handle)
        assert len(starts) == 2, "T2 must send a second session/start"
        assert starts[1]["params"] != starts[0]["params"]
        assert "FULL_T2" in driver.encode_turn("DELTA_T2", ctx2).decode()
        _commit(driver, handle, ctx2)


def test_tool_schemas_digest_change_forces_fresh_session_and_full_replay() -> None:
    driver = MuseRetainingDriver()
    handle = FakeHandle()
    ctx1 = _context()
    with TurnWireSessionScope.bind(
        _spec("http://127.0.0.1:41003/mcp", "digest-v1", True)
    ):
        sid1 = _prepare(driver, handle, ctx1)
        _commit(driver, handle, ctx1)
    ctx2 = _context("delta", "FULL_AFTER_DIGEST")
    with TurnWireSessionScope.bind(
        _spec("http://127.0.0.1:41003/mcp", "digest-v2", True)
    ):
        sid2 = _prepare(driver, handle, ctx2)
        assert sid2 != sid1, "changed tool schemas require a fresh session"
        assert len(_starts(handle)) == 2, "digest changes must send session/start"
        assert "FULL_AFTER_DIGEST" in driver.encode_turn("DELTA_T2", ctx2).decode()
        _commit(driver, handle, ctx2)


def test_frozen_config_false_does_not_suppress_live_persistent_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv("BRIDGE_STDIO_PERSISTENT_MCP_GATEWAY_ENABLED", "1")
    cfg = StdioPoolConfig(
        mcp_tool_capture_enabled=True, persistent_mcp_gateway_enabled=False,
    )
    registry = SlotMcpGatewayRegistry()
    handle = FakeHandle()
    envelope = _envelope()
    context = {"mcp_config": cfg}
    srv1 = srv2 = None
    seq1 = seq2 = None
    try:
        srv1, _, spec1, seq1 = build_or_reuse_turn_mcp_context(
            envelope, context, cast(Any, handle), registry,
        )
        assert spec1 is not None
        if seq1 is not None:
            _unbind(registry, handle, seq1)
        srv2, _, spec2, seq2 = build_or_reuse_turn_mcp_context(
            envelope, context, cast(Any, handle), registry,
        )
        assert spec1.persistent_gateway is True, "the live flag must override frozen False"
        assert seq1 == 1
        assert srv1 is not None
        assert srv2 is srv1
        assert spec2 is not None and spec2.persistent_gateway is True
        assert seq2 == 2
    finally:
        registry.close_for_handle(cast(Any, handle))
        if srv1 is not None and seq1 is None:
            srv1.close()
        if srv2 is not None and seq2 is None and srv2 is not srv1:
            srv2.close()
