from __future__ import annotations

import io
import json
import re
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from core.legacy_history_divergence import (
    compute_legacy_history_snapshot,
    evaluate_legacy_history_divergence,
)
from test_dsh_agentic_resume_e2e import CID, _Harness, e2e as e2e
from agy_runtime.legacy_session_helpers import (
    LegacyLoadSpec,
    atomic_write_sessions_json,
    load_sessions_json_entries,
    session_entry_from_json,
)


def _history(count: int) -> list[dict[str, Any]]:
    return [
        dict(role="user" if i % 2 == 0 else "assistant", content=f"message {i}")
        for i in range(count)
    ]


@pytest.mark.parametrize("count,digest", [(0, ""), (-1, "abc"), (1, "")])
async def test_no_baseline(count: int, digest: str) -> None:
    """AC1: legacy entries without a baseline never supersede."""
    decision = evaluate_legacy_history_divergence(_history(1), count, digest)
    assert (decision.diverged, decision.reason) == (False, "no_baseline")


async def test_snapshot_is_canonical_and_ignores_system() -> None:
    """AC1: system/developer changes and mapping order do not alter the digest."""
    messages = _history(2)
    snap = compute_legacy_history_snapshot(messages)
    changed = [
        {"role": "system", "content": "dynamic"},
        *messages,
        {"role": "developer", "content": "new"},
    ]
    assert compute_legacy_history_snapshot(changed) == snap
    assert (
        compute_legacy_history_snapshot(
            [dict(reversed(list(m.items()))) for m in messages]
        )
        == snap
    )
    assert snap.non_system_count == 2 and re.fullmatch(r"[0-9a-f]{64}", snap.digest)
    assert compute_legacy_history_snapshot([]).non_system_count == 0


@pytest.mark.parametrize(
    "current,diverged,reason",
    [
        (_history(12), False, "append_only_match"),
        (
            [{"role": "system", "content": "changed"}, *_history(12)],
            False,
            "append_only_match",
        ),
        (
            [{"role": "user", "content": "summary"}, *_history(2)],
            True,
            "history_shrunk",
        ),
        (
            [{"role": "user", "content": "edited"}, *_history(11)],
            True,
            "prefix_diverged",
        ),
        (
            [{"role": "user", "content": "edited"}, *_history(9)],
            True,
            "history_rewritten",
        ),
        (_history(10), True, "history_not_advanced"),
    ],
)
async def test_divergence_reasons(
    current: list[dict[str, Any]], diverged: bool, reason: str
) -> None:
    """AC1: distinguish compaction, edits, replay and normal append-only turns."""
    snap = compute_legacy_history_snapshot(_history(10))
    decision = evaluate_legacy_history_divergence(
        current, snap.non_system_count, snap.digest
    )
    assert (decision.diverged, decision.reason) == (diverged, reason)


@pytest.mark.parametrize(
    "field", ["content", "name", "tool_call_id", "tool_calls", "role"]
)
async def test_protocol_fields_affect_digest(field: str) -> None:
    """AC1: the canonical projection retains all protocol identity fields."""
    original = [{"role": "assistant", "content": "answer"}]
    changed = [
        {
            **original[0],
            field: [{"id": "call", "function": {"name": "read"}}]
            if field == "tool_calls"
            else "changed",
        }
    ]
    assert (
        compute_legacy_history_snapshot(original).digest
        != compute_legacy_history_snapshot(changed).digest
    )


async def test_persistence_and_old_records(tmp_path: Path) -> None:
    """AC3: baseline survives disk roundtrip; old records retain their shape."""
    key = ("chat", "model", "", "high")
    old: dict[str, Any] = dict(
        cid=CID, created=100.0, last_used=100.0, turns=1, tools_fp=""
    )
    snap = compute_legacy_history_snapshot(_history(10))
    entry = dict(old, hist_len=snap.non_system_count, hist_digest=snap.digest)
    target = tmp_path / "sessions.json"
    spec = LegacyLoadSpec(1, 100.0, re.compile(r"[0-9a-f-]{36}"), lambda _e, _n: False)
    logs: list[str] = []
    for record in (entry, old):
        atomic_write_sessions_json(target, 1, {key: record}, logs.append)
        assert load_sessions_json_entries(target, spec, logs.append)[key] == record
    assert not logs
    for bad in (True, "10", -1, None):
        loaded = session_entry_from_json(
            dict(entry, hist_len=bad), 100, spec.cid_re, spec.is_expired
        )
        assert loaded is not None and loaded.get("hist_len", 0) == 0
    for bad in (True, 123, [], None):
        loaded = session_entry_from_json(
            dict(entry, hist_digest=bad), 100, spec.cid_re, spec.is_expired
        )
        assert loaded is not None and loaded.get("hist_digest", "") == ""


def _post(harness: _Harness, messages: list[dict[str, Any]]) -> dict[str, Any]:
    srv = harness.server
    body = json.dumps(
        {
            "model": srv.MODEL_ID,
            "reasoning_effort": "high",
            "messages": messages,
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "read", "parameters": {"type": "object"}},
                }
            ],
        }
    ).encode()
    headers = Message()
    headers["Content-Length"] = str(len(body))
    headers["X-Dsh-Chat-Id"] = "legacy-divergence"
    handler = srv.Handler.__new__(srv.Handler)
    handler.path, handler.headers = "/v1/chat/completions", headers
    handler.rfile, handler.client_address = io.BytesIO(body), ("127.0.0.1", 7777)
    handler.close_connection = False
    handler._send = lambda code, payload, **_kw: harness.sent.append((code, payload))
    before = len(harness.contexts)
    handler.do_POST()
    assert len(harness.contexts) == before + 1, harness.sent
    return harness.contexts[-1]


@pytest.mark.parametrize("enabled", [False, True])
async def test_agentic_legacy_compaction_and_growth(
    e2e: _Harness, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """AC2/3: real HTTP handler selects full prompt or resume and supports live kill-switch."""
    srv = e2e.server
    cfg = Path(srv.DYNAMIC_CONFIG_PATH)
    config = json.loads(cfg.read_text())
    config["legacy_history_divergence_enabled"] = enabled
    cfg.write_text(json.dumps(config))
    monkeypatch.delenv("AGY_LEGACY_HISTORY_DIVERGENCE_ENABLED", raising=False)
    monkeypatch.setattr(srv, "_cfg_checked_at", None)

    def serve(_handler: object, ctx: dict[str, Any]) -> None:
        cid = str(
            ctx["conversation_id"]
            or (CID if not e2e.contexts else "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        )
        srv._session_commit(
            ctx["sess_key"], cid, ctx["tools_fp"], ctx["hist_len"], ctx["hist_digest"]
        )
        srv._cid_release(cid, ctx["turn_id"])
        srv._in_flight_cids.discard(cid)
        e2e.contexts.append(dict(ctx, result_cid=cid))

    monkeypatch.setattr(srv.Handler, "_serve_json", serve)
    first = _post(e2e, _history(10))
    assert not first["hot_resumed"]
    grown = _post(e2e, [{"role": "system", "content": "new system"}, *_history(12)])
    assert grown["hot_resumed"] and grown["conversation_id"] == CID
    compacted = _post(e2e, [{"role": "user", "content": "summary"}, *_history(2)])
    assert compacted["hot_resumed"] is (not enabled)
    assert compacted["conversation_id"] == ("" if enabled else CID)
    if enabled:
        assert compacted["result_cid"] != CID
        assert compacted["prompt"] == compacted["full_prompt"]
        assert any(
            "legacy-history-diverged reason=history_shrunk" in line for line in e2e.logs
        )
    config["legacy_history_divergence_enabled"] = False
    cfg.write_text(json.dumps(config))
    monkeypatch.setattr(srv, "_cfg_checked_at", None)
    repeated = _post(e2e, [{"role": "user", "content": "replacement"}])
    assert (
        repeated["hot_resumed"]
        and repeated["conversation_id"] == compacted["result_cid"]
    )


async def test_runtime_flag_env(e2e: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: default off, JSON boolean validation and restartless environment override."""
    srv = e2e.server
    assert srv._parse_runtime_flags("{}").legacy_history_divergence_enabled is False
    with pytest.raises(
        ValueError, match="legacy_history_divergence_enabled is not boolean"
    ):
        srv._parse_runtime_flags('{"legacy_history_divergence_enabled": 1}')
    monkeypatch.setenv("AGY_LEGACY_HISTORY_DIVERGENCE_ENABLED", "true")
    assert srv._new_flag("legacy_history_divergence_enabled")
    monkeypatch.setenv("AGY_LEGACY_HISTORY_DIVERGENCE_ENABLED", "false")
    assert not srv._new_flag("legacy_history_divergence_enabled")
