from __future__ import annotations

import builtins
import hashlib
import json
import logging
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, cast
from unittest.mock import patch

import pytest

from adapters import agy_resume_decision_log as dlog
from adapters.agy_turn_resume import AgyTurnResume, ResumeAttempt, ResumeRequest
from core import agy_echo_projection, agy_resume_plan
from core.agy_conversation_store import AgyConversationStore
from core.agy_echo_projection import EchoPolicy
from core.agy_tool_guard_flags import AgyFlagSnapshotStore, AgyToolGuardFlags
from core.backend_adapter import ToolCall, ToolFunction, TurnContext, TurnResult, Usage
from core.request_id import current_request_id
from core.telemetry_log_wiring import configure_info_logger
from core.tool_block_telemetry import resolve_head_sha

_LOGGER_NAME = "adapters.agy_turn_resume"
_PROMPT_CANARY = "CANARY_PROMPT_SECRET_9f8e7d"
_ARGS_CANARY = "CANARY_TOOL_ARG_4c3b2a"
_CID_CANARY = "CANARY_CID_VALUE_7a6b5c"
_SNIPPET_CANARY = "CANARY_SNIPPET_RAW_1d2e3f"
_REQ_ID = "req_trace_w16_01"
_LINE_RE = re.compile(
    r"\Aagy_resume_decision action=(?P<action>\S+) reason=(?P<reason>\S+) "
    r"model=(?P<model>\S*) prompt_len=(?P<prompt_len>\d+) delta_len=(?P<delta_len>\d+) "
    r"cid_sha8=(?P<cid_sha8>[0-9a-f]{0,8}) req_id=(?P<req_id>\S+) head_sha=(?P<head_sha>\S+) "
    r"dropped=(?P<dropped>\d+) dedup_candidate=(?P<dedup_candidate>true|false) "
    r"exact_result_mismatch=(?P<exact_result_mismatch>true|false) "
    r"prepare_ms=(?P<prepare_ms>\d+\.\d{2}) select_delta_ms=(?P<select_delta_ms>\d+\.\d{2}) "
    r"snippet_sha8=(?P<snippet_sha8>-|[0-9a-f]{8})\Z"
)

@dataclass(frozen=True)
class _Identity:
    scoped_session_id: str
    ephemeral: bool = False

class _FakeProc:
    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0

def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]

@contextmanager
def _capture_info_sink() -> Iterator[list[str]]:
    emitted: list[str] = []
    raw_logger, root_logger = logging.getLogger(_LOGGER_NAME), logging.getLogger()
    prev = (raw_logger.level, raw_logger.propagate, list(raw_logger.handlers), root_logger.level)
    try:
        root_logger.setLevel(logging.WARNING)
        configure_info_logger(_LOGGER_NAME, emitted.append)
        yield emitted
    finally:
        for handler in list(raw_logger.handlers):
            raw_logger.removeHandler(handler)
        for handler in prev[2]:
            raw_logger.addHandler(handler)
        raw_logger.setLevel(prev[0])
        raw_logger.propagate = prev[1]
        root_logger.setLevel(prev[3])

def _write_flag_config(tmp_path: Path, dedup: str = "off", exact: str = "off") -> Path:
    cfg = tmp_path / "agy_dynamic.json"
    cfg.write_text(json.dumps({"BRIDGE_AGY_ECHO_DEDUP_MODE": dedup, "BRIDGE_AGY_EXACT_TOOL_RESULT_MODE": exact}), encoding="utf-8")
    return cfg

def _ctx(prompt: str, ident: _Identity) -> TurnContext:
    return TurnContext(
        model="gemini-test", effort="high", prompt=prompt, emulate_tools=True,
        resident_identity=cast("Any", ident), owner_hash="owner", conversation_ephemeral=False,
    )

def _feed_terminal(attempt: ResumeAttempt, cid: str) -> None:
    lines = [f'{{"type":"assistant","conversation_id":"{cid}","delta":"ok"}}', f'{{"type":"result","conversation_id":"{cid}"}}']
    list(attempt.guard.wrap(iter(lines)))

def _seed_tool_turn(resume: AgyTurnResume, ident: _Identity, prompt: str, *, dup: bool = False) -> None:
    args = json.dumps({"secret": _ARGS_CANARY})
    calls = [ToolCall(index=0, id="tc-1", function=ToolFunction(name="read_file", arguments=args))]
    if dup:
        calls.append(ToolCall(index=1, id="tc-2", function=ToolFunction(name="read_file", arguments=args)))

    def execute(attempt: ResumeAttempt) -> TurnResult:
        _feed_terminal(attempt, _CID_CANARY)
        return attempt.settle(cast("Any", _FakeProc()), TurnResult(state="done", rc=0, text="ok", tool_calls=tuple(calls), usage=Usage(input_tokens=10)))

    resume.run(ResumeRequest(ctx=_ctx(prompt, ident), prompt=prompt, cwd="repo", is_zero_canon=False), execute)

def test_log_resume_decision_format_vcs_head_sha_and_no_canary_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_GIT_HEAD_SHA", "a1b2c3d4" + "9" * 32)
    token = current_request_id.set(_REQ_ID)
    try:
        with _capture_info_sink() as emitted:
            dlog.log_resume_decision(
                "resume", "resumed",
                dlog.DecisionLogEvent(
                    model="gemini-test", prompt_len=len(_PROMPT_CANARY), delta_len=42, cid=_CID_CANARY,
                    meta=dlog.DecisionLogMeta(
                        dropped=2, dedup_candidate=True, exact_result_mismatch=False,
                        prepare_ms=1.25, select_delta_ms=0.5, snippet_sha8=_SNIPPET_CANARY,
                    ),
                ),
            )
    finally:
        current_request_id.reset(token)
    assert len(emitted) == 1
    match = _LINE_RE.match(emitted[0])
    assert match is not None, emitted[0]
    fields = match.groupdict()
    assert fields["action"] == "resume" and fields["reason"] == "resumed" and fields["model"] == "gemini-test"
    assert fields["prompt_len"] == str(len(_PROMPT_CANARY)) and fields["delta_len"] == "42"
    assert fields["cid_sha8"] == _sha8(_CID_CANARY) and fields["req_id"] == _REQ_ID and fields["head_sha"] == "a1b2c3d4"
    assert fields["dropped"] == "2" and fields["dedup_candidate"] == "true" and fields["exact_result_mismatch"] == "false"
    assert fields["snippet_sha8"] == _sha8(_SNIPPET_CANARY)
    assert all(canary not in emitted[0] for canary in (_PROMPT_CANARY, _ARGS_CANARY, _CID_CANARY, _SNIPPET_CANARY))

def test_turn_resume_info_capture_uses_vcs_sha_and_redacts_canaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_GIT_HEAD_SHA", raising=False)
    expected_head_sha = resolve_head_sha()
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    ident, p1 = _Identity("scoped-log"), f"user {_PROMPT_CANARY}"
    tc_json = json.dumps({"arguments": {"secret": _ARGS_CANARY}, "id": "tc-1", "name": "read_file"})
    p2 = f"{p1}\n\n[assistant]\nok\n<tool_call>{tc_json}</tool_call>\n\n[tool result tc-1]\ndone\n\n[user]\nnext"
    token = current_request_id.set(_REQ_ID)
    try:
        with _capture_info_sink() as emitted:
            _seed_tool_turn(resume, ident, p1)
            fp = agy_resume_plan.shape_fingerprint(agy_resume_plan.TurnShape("gemini-test", "high", "repo", True, (None, None)))
            record = store.peek((ident.scoped_session_id, fp))
            assert record is not None

            def execute_t2(attempt: ResumeAttempt) -> TurnResult:
                assert attempt.is_resume is True
                _feed_terminal(attempt, _CID_CANARY)
                return attempt.settle(cast("Any", _FakeProc()), TurnResult(state="done", rc=0, text="ok2", usage=Usage(input_tokens=20)))

            resume.run(ResumeRequest(ctx=_ctx(p2, ident), prompt=p2, cwd="repo", is_zero_canon=False), execute_t2)
    finally:
        current_request_id.reset(token)
    assert len(emitted) == 4
    for line in emitted:
        match = _LINE_RE.match(line)
        assert match is not None, line
        assert match.group("req_id") == _REQ_ID and match.group("head_sha") == expected_head_sha
        assert match.group("head_sha") != record.checkpoint.digest[:8]
        assert all(canary not in line for canary in (_PROMPT_CANARY, _ARGS_CANARY, _CID_CANARY))
    assert f"cid_sha8={_sha8(_CID_CANARY)}" in emitted[-1]

@pytest.mark.parametrize("mode", ["none", "both_off"])
def test_no_shadow_or_dedup_work_when_flag_store_none_or_off(tmp_path: Path, mode: str) -> None:
    cfg = _write_flag_config(tmp_path, dedup="off", exact="off")
    flag_store = None if mode == "none" else AgyFlagSnapshotStore(env={"AGY_FLAG_CACHE_TTL_S": "60"}, default_path=cfg)
    resume = AgyTurnResume(AgyConversationStore(), enabled=lambda: True, flag_store=flag_store)
    ident, p1 = _Identity(f"scoped-{mode}"), "user start"
    _seed_tool_turn(resume, ident, p1, dup=True)
    tc_json = json.dumps({"arguments": {"secret": _ARGS_CANARY}, "id": "tc-1", "name": "read_file"})
    p2 = f"{p1}\n\n[assistant]\nok\n<tool_call>{tc_json}</tool_call>\n\n[tool result tc-1]\ndone\n\n[user]\nnext"
    seen_resume: list[bool] = []
    with (
        patch.object(agy_resume_plan, "project_late_duplicates", wraps=agy_resume_plan.project_late_duplicates) as s1,
        patch.object(agy_echo_projection, "project_late_duplicates", wraps=agy_echo_projection.project_late_duplicates) as s2,
        patch.object(dlog, "build_echo_policy", wraps=dlog.build_echo_policy) as policy_spy,
    ):
        resume.run(
            ResumeRequest(ctx=_ctx(p2, ident), prompt=p2, cwd="repo", is_zero_canon=False),
            lambda a: (seen_resume.append(a.is_resume), TurnResult(state="done", rc=0, text="replayed", usage=Usage(input_tokens=15)))[1],
        )
    assert seen_resume == [False] and s1.call_count == 0 and s2.call_count == 0
    assert policy_spy.call_count == (0 if mode == "none" else 1)

@contextmanager
def _spy_turn_io(cfg: Path) -> Iterator[tuple[list[str], list[str]]]:
    opens: list[str] = []
    flag_stats: list[str] = []
    real_open, real_stat, real_bopen = os.open, os.stat, builtins.open

    def wrap_open(label: str, fn: Any) -> Any:
        def _wrap(*a: Any, **k: Any) -> Any:
            opens.append(f"{label}:{a[0] if a else ''}")
            return fn(*a, **k)
        return _wrap

    def wrap_stat(path: Any, *a: Any, **k: Any) -> Any:
        # BRIDGE_DYNAMIC_CONFIG_PATH from conftest may be statted by hash_dual_run; agy flag_store must never be.
        if str(cfg) in str(path):
            flag_stats.append(str(path))
        return real_stat(path, *a, **k)

    with (
        patch.object(os, "open", side_effect=wrap_open("os.open", real_open)),
        patch.object(os, "stat", side_effect=wrap_stat),
        patch.object(builtins, "open", side_effect=wrap_open("open", real_bopen)),
    ):
        yield opens, flag_stats

def test_flag_store_hot_path_zero_io_and_close_ownership(tmp_path: Path) -> None:
    _ = resolve_head_sha()
    cfg = _write_flag_config(tmp_path, dedup="off", exact="off")
    flag_store = AgyFlagSnapshotStore(env={"AGY_FLAG_CACHE_TTL_S": "60"}, default_path=cfg)
    assert flag_store.current().selected_path == str(cfg)
    flag_store.start()
    store, ident = AgyConversationStore(), _Identity("scoped-io")
    borrowed = AgyTurnResume(store, enabled=lambda: True, flag_store=flag_store, owns_flag_store=False)
    owned = AgyTurnResume(store, enabled=lambda: True, flag_store=flag_store, owns_flag_store=True)
    try:
        _seed_tool_turn(borrowed, ident, "turn-1")
        p2 = "turn-1\n\n[assistant]\nok\n\n[user]\nturn-2"
        with (
            patch.object(flag_store, "current", wraps=flag_store.current) as cur_spy,
            patch.object(flag_store, "refresh", wraps=flag_store.refresh) as ref_spy,
            _spy_turn_io(cfg) as (opens, flag_stats),
        ):
            borrowed.run(
                ResumeRequest(ctx=_ctx(p2, ident), prompt=p2, cwd="repo", is_zero_canon=False),
                lambda _: TurnResult(state="done", rc=0, text="ok", usage=Usage(input_tokens=12)),
            )
        assert cur_spy.call_count == 1 and ref_spy.call_count == 0 and opens == [] and flag_stats == []
        with patch.object(flag_store, "stop", wraps=flag_store.stop) as stop_spy:
            borrowed.close()
            assert stop_spy.call_count == 0
            owned.close()
            assert stop_spy.call_count == 1
    finally:
        flag_store.stop()

def test_build_echo_policy_stays_conservative_without_allowlist() -> None:
    active = AgyToolGuardFlags(echo_dedup_mode="active", exact_tool_result_mode="shadow")
    schemas = {"read_file": {"repeatable": True, "idempotent": True}}
    assert dlog.build_echo_policy(active, schemas) == EchoPolicy("active", "shadow", frozenset())
    assert dlog.build_echo_policy(active, schemas, repeatable_tool_names="read_file") == EchoPolicy("active", "shadow", frozenset())
    assert dlog.build_echo_policy(active, schemas, repeatable_tool_names=[" read_file ", "", "  "]) == EchoPolicy(
        "active", "shadow", frozenset({"read_file"})
    )
    corrupt = AgyToolGuardFlags(echo_dedup_mode="active", exact_tool_result_mode="active", corrupt=True)
    assert dlog.build_echo_policy(corrupt, schemas, repeatable_tool_names=["read_file"]) == EchoPolicy()


@pytest.mark.parametrize(
    ("prompt", "offset", "max_chars", "expected"),
    [
        ("abcdef", -1, 4, "-"),
        ("abcdef", -1, 256, "-"),
        ("abcdef", len("abcdef"), 4, "-"),
        ("abcdef", 0, 0, "-"),
        ("abcdef", 0, 1, _sha8("a")),
        ("abcdef", 0, 4, _sha8("abcd")),
        ("abcdef", 1, 3, _sha8("bcd")),
    ],
)
def test_hash_snippet_boundaries(prompt: str, offset: int, max_chars: int, expected: str) -> None:
    assert dlog.hash_snippet(prompt, offset, max_chars) == expected
