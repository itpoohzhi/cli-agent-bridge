from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, call, create_autospec, patch

import pytest

from adapters import agy_resume_config_io as config_io
from adapters import agy_turn_resume as tr
from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_reasoning_runner import AgyReasoningRunner, RunnerConfig
from adapters.agy_runtime import _Delivery, _eligible_dir, _read_anchor
from adapters.agy_turn_stream import AgyTurnStream, TurnStreamOptions
from core import agy_conversation_store as cs
from core.agy_clean_home import AgyTurnIsolation
from core.agy_reasoning_fsm import EmitReasoningDelta
from core.backend_adapter import BackendProtocolError, TurnContext, TurnResult, Usage
from core.lossless_turn_delivery import TurnFramePlan
from core.stdio_resident.disconnect_guard import CLIENT_DISCONNECTED_CODE

LOGGER = "adapters.agy_turn_resume"
RESULT = '{"type":"result","conversation_id":"cid"}'
NEXT = "p\n\n[assistant]\necho\n\n[user]\nnext"
FOREIGN = NEXT.replace("echo", "foreign")
KEY = ("sid", "fp")
GOOD = TurnResult(state="done", rc=0, text="echo", usage=Usage(input_tokens=10))


def _config(path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", raising=False)
    monkeypatch.delenv("AGY_SQLITE_REASONING_ENABLED", raising=False)
    config = path / "agy.json"
    config.write_text('{"SQLITE_REASONING_ENABLED": true}')
    return config


def _process(code: int = 0) -> Mock:
    return Mock(wait=lambda timeout: code)


def _target(store: cs.AgyConversationStore) -> tr.CommitTarget:
    return tr.CommitTarget(store, KEY, "fp", "p", 0, 0, False, lambda: True, 1.0)


def _attempt(target: tr.CommitTarget, *lines: str) -> tr.ResumeAttempt:
    attempt = _request("p").attempt("cold", target)
    assert list(attempt.guard.wrap(iter(lines))) == list(lines)
    return attempt


def _request(prompt: str, *, zero_canon: bool = False) -> tr.ResumeRequest:
    identity = SimpleNamespace(scoped_session_id="sid", ephemeral=False)
    ctx = TurnContext("m", "e", prompt, emulate_tools=True, resident_identity=identity)
    ctx = replace(ctx, conversation_ephemeral=False)
    return tr.ResumeRequest(ctx, prompt, ".", zero_canon)


def _seeded() -> tuple[cs.AgyConversationStore, tr.AgyTurnResume]:
    store = cs.AgyConversationStore()
    resume = tr.AgyTurnResume(store, enabled=lambda: True)
    attempt = resume._prepare(_request("p"))
    assert list(attempt.guard.wrap(iter([RESULT]))) == [RESULT]
    assert attempt.settle(_process(), GOOD) is GOOD and store.size() == 1
    return store, resume


def test_read_anchor_requires_cid_and_directory(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    columns = "idx INTEGER PRIMARY KEY, step_type INT, status INT, step_payload BLOB"
    for name in (".db", "cid.db"):
        with closing(sqlite3.connect(root / name)) as conn, conn:
            conn.execute(f"CREATE TABLE steps ({columns})")
            conn.execute("INSERT INTO steps VALUES (4, 15, 3, x'')")
    assert _read_anchor("cid", root) == 5
    assert _read_anchor("", root) is None
    assert _read_anchor("cid", None) is None


def test_eligible_dir_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snap = AgyConfigSnapshot(1, _config(tmp_path, monkeypatch), None)
    no_path = replace(snap, dynamic_config_path=cast("Path", cast("object", None)))
    iso = AgyTurnIsolation({"HOME": str(tmp_path)}, None, (), False, False)
    ctx = TurnContext("m", "e", "p", conversation_ephemeral=False)
    launch = tr.AgyLaunch(snap, cast("TurnFramePlan", object()), iso, None)
    expected = tmp_path / ".gemini/antigravity-cli/conversations"
    assert _eligible_dir(ctx, launch) == expected
    zero_canon = replace(launch, iso=replace(iso, is_zero_canon=True))
    assert _eligible_dir(ctx, zero_canon) is None
    assert _eligible_dir(ctx, replace(launch, snap=no_path)) is None
    assert _eligible_dir(replace(ctx, conversation_ephemeral=True), launch) is None


def test_post_ack_without_db_cancels_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    root = tmp_path.resolve()
    snap = AgyConfigSnapshot(1, _config(root, monkeypatch), None)
    delivery = _Delivery(_request("p").attempt("cold", None), snap, None, root)
    runner = AgyReasoningRunner(RunnerConfig(), Mock(), None, delivery.policy)
    delivery.runner = runner
    try:
        delivery.bind("cid", 0, 1)
        assert delivery.cid == "cid" and not runner.metrics().stopped
        with patch.object(runner, "cancel", wraps=runner.cancel) as cancel:
            delivery.post_ack()
        cancel.assert_called_once_with("ack_anchor_failed")
        assert runner.metrics().stopped
        assert delivery.attempt.anchor_idx is None
    finally:
        assert runner.stop_and_drain(allow_final_drain=False)


@pytest.mark.parametrize("exited", [True, False])
def test_unfinished_drain_is_retried_once(exited: bool) -> None:
    runner = create_autospec(AgyReasoningRunner, instance=True)
    runner.stop_and_drain.side_effect = [exited, True]
    stream = AgyTurnStream(TurnContext("m", "e", "p"), None)
    stream.attach_runner(runner)
    stream._close_reasoning_lane()
    calls = [call(allow_final_drain=True), call(allow_final_drain=False)]
    assert runner.stop_and_drain.call_args_list == calls[: 1 if exited else 2]


def test_client_gone_veto_precedes_reasoning_write() -> None:
    log: list[str] = []
    ctx = TurnContext("m", "e", "p", client_gone=lambda: True, on_activity=log.append)
    options = TurnStreamOptions(sqlite_lane=True)
    stream = AgyTurnStream(ctx, lambda _, text: log.append(text), options=options)
    assert stream._veto() == CLIENT_DISCONNECTED_CODE
    stream.handle_runner_effects((EmitReasoningDelta(0, "late", 0, True),))
    assert log == []


def test_foreign_protocol_error_is_not_a_disconnect() -> None:
    writer = Mock(side_effect=BackendProtocolError("other"))
    stream = AgyTurnStream(TurnContext("m", "e", "p"), writer)
    with pytest.raises(BackendProtocolError, match="^other$"):
        stream._write_reasoning("thought")
    assert stream.finish().reasoning == ""


def test_forward_without_writer_until_disconnect() -> None:
    stream = AgyTurnStream(TurnContext("m", "e", "p"), None)
    assert stream._forward("content", "x") is True
    stream.cancel_hard()
    with pytest.raises(BackendProtocolError, match=CLIENT_DISCONNECTED_CODE):
        stream._forward("content", "x")


def test_commit_target_reports_exact_outcome() -> None:
    store = cs.AgyConversationStore()
    checkpoint = cs.PromptCheckpoint(1, "d", ("text:echo",))
    record = cs.ConversationRecord("cid", checkpoint, 10)
    target = _target(store)
    assert target.commit(_process(1), record) == "exit_nonzero"
    assert replace(target, expected_epoch=1).commit(_process(), record) == "epoch_stale"
    disabled = replace(target, enabled=lambda: False)
    assert disabled.commit(_process(), record) == "flag_off_inflight"
    assert store.size() == 0
    assert target.commit(_process(), record) == ""
    assert store.peek(KEY) == record


@pytest.mark.parametrize(
    ("reason", "result", "lines", "changes"),
    [
        ("committed", GOOD, (RESULT,), {}),
        ("committed", GOOD, (RESULT,), {"is_resume": True, "prev_input_tokens": 10}),
        ("turn_failed", replace(GOOD, rc=1), (RESULT,), {}),
        ("turn_failed", replace(GOOD, err="boom"), (RESULT,), {}),
        ("turn_failed", replace(GOOD, state="tool_calls"), (RESULT,), {}),
        ("guard_rejected", GOOD, ('{"type":"result"}',), {}),
        ("guard_rejected", GOOD, (RESULT, '{"type":"step_update"}'), {}),
        ("guard_rejected", GOOD, (RESULT, RESULT.replace("cid", "other")), {}),
        ("empty_echo", replace(GOOD, text=" "), (RESULT,), {}),
        ("context_shrunk", GOOD, (RESULT,), {"is_resume": True, "prev_input_tokens": 11}),
        ("checkpoint_failed", GOOD, (RESULT,), {"fingerprint": ""}),
        ("epoch_stale", GOOD, (RESULT,), {"expected_epoch": 7}),
    ],
)  # fmt: skip
def test_settle_logs_exact_reason(
    caplog: pytest.LogCaptureFixture, reason: str, result: TurnResult, lines: tuple[str, ...], changes: dict[str, object]
) -> None:  # fmt: skip
    caplog.set_level(logging.INFO, logger=LOGGER)
    store = cs.AgyConversationStore()
    attempt = _attempt(replace(_target(store), **changes), *lines)
    assert attempt.settle(_process(), result) is result
    committed = reason == "committed"
    prefix = f"action={'commit' if committed else 'skip'} reason={reason} model=m "
    assert len(caplog.messages) == 1 and prefix in caplog.messages[0]
    assert store.size() == int(committed)


@pytest.mark.parametrize(("digest", "echo"), [("", ("text:echo",)), ("d", ())])
def test_incomplete_checkpoint_is_not_stored(digest: str, echo: tuple[str, ...]) -> None:  # fmt: skip
    store = cs.AgyConversationStore()
    target = _target(store)
    broken = cs.PromptCheckpoint(1, digest, echo)
    with patch.object(tr.plan, "make_checkpoint", return_value=broken):
        reason = _attempt(target, RESULT)._commit(target, _process(), GOOD)
    assert reason == "checkpoint_failed" and store.size() == 0


@pytest.mark.parametrize("enabled", [True, False])
def test_zero_canon_logs_only_when_enabled(caplog: pytest.LogCaptureFixture, enabled: bool) -> None:  # fmt: skip
    caplog.set_level(logging.INFO, logger=LOGGER)
    resume = tr.AgyTurnResume(cs.AgyConversationStore(), enabled=lambda: enabled)
    attempt = resume._prepare(_request("p", zero_canon=True))
    assert attempt._reason == "zero_canon" and attempt._target is None
    assert len(caplog.messages) == int(enabled)
    assert all("action=bypass reason=zero_canon" in m for m in caplog.messages)


@pytest.mark.parametrize(
    ("prompt", "reason"),
    [("other", "prompt_rewritten"), ("p", "empty_delta"), (FOREIGN, "echo_mismatch")],
)
def test_unusable_record_replays_full_prompt(prompt: str, reason: str) -> None:
    store, resume = _seeded()
    attempt = resume._prepare(_request(prompt))
    assert attempt._reason == reason and attempt._target is not None
    assert (attempt.is_resume, attempt.prompt, store.size()) == (False, prompt, 1)


def test_lost_claim_replays_full_prompt() -> None:
    store, resume = _seeded()
    peek = store.peek

    def racing_peek(key: tuple[str, str]) -> cs.ConversationRecord | None:
        record = peek(key)
        assert record is not None and store.claim(key, record) is not None
        return record

    with patch.object(store, "peek", racing_peek):
        attempt = resume._prepare(_request(NEXT))
    assert attempt._reason == "claim_lost" and attempt._target is not None
    assert not attempt.is_resume and attempt.prompt == NEXT


def test_resume_one_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    monkeypatch.setenv("BRIDGE_AGY_CONVERSATION_RESUME_ENABLED", "1")
    a, b = b'{"mode":1}', b'{"mode":2}'
    _ = path.write_bytes(a)
    store, _ = _seeded()
    resume = tr.AgyTurnResume(store)
    read = config_io._read_config

    def swap_after_read() -> bytes | None:
        raw = read()
        _ = path.write_bytes(b)
        return raw

    with patch.object(config_io, "_read_config", side_effect=swap_after_read) as spy:
        assert resume._sync_enabled() == (True, False)
    spy.assert_called_once_with()
    assert resume._config_sha == sha256(a).hexdigest()
    assert resume._config_v2 == config_io.agy_resume_config_v2_sha256(a)
    _ = path.write_bytes(a)
    assert resume._sync_enabled() == (True, False)
    assert store.size() == 1
    _ = path.write_bytes(b)
    assert resume._sync_enabled() == (True, True)
    assert store.size() == 0
    attempt = resume._prepare(_request("p"))
    assert list(attempt.guard.wrap(iter([RESULT]))) == [RESULT]
    assert attempt.settle(_process(), GOOD) is GOOD
    _ = path.write_bytes(b'{"mode":2,"SQLITE_REASONING_ENABLED":true}')
    assert resume._prepare(_request(NEXT)).ctx.conversation_id == "cid"
    with patch.object(config_io, "_read_config", return_value=None) as missing:
        assert resume._sync_enabled() == (True, True)
    missing.assert_called_once_with()
    assert (resume._config_sha, resume._config_v2) == ("", "")


def test_resume_custom_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "dynamic_config.json"
    _ = path.write_text('{"BRIDGE_AGY_CONVERSATION_RESUME_ENABLED":true}')
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
    store, _ = _seeded()
    resume = tr.AgyTurnResume(store)
    with (
        patch.object(tr, "agy_resume_config_sha256", side_effect=["a", "b"]),
        patch.object(config_io, "_read_config", wraps=config_io._read_config) as read,
    ):
        assert resume._sync_enabled() == (True, False)
        assert resume._sync_enabled() == (True, True)
    assert store.size() == 0 and resume._config_v2 == ""
    read.assert_not_called()
