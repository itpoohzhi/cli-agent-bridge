"""L2 тесты изоляции: ZC, autonomy=high, RO-префиксы, OPEN-05 hardlink, FSM и split-SSE."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from core.exec_loop_events import BoundedSseFramer
from core.exec_loop_fsm import ExecLoopEvent, ExecLoopFsm, ExecLoopState
from core.exec_loop_paths import atomic_write_text
from core.exec_profile_http import build_exec_request
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_types import (
    ALLOWED_EXEC_PROFILES,
    BackendExecCapabilities,
    CwdFacts,
    ExecGrant,
    ExecPolicyInput,
)


def _caps() -> BackendExecCapabilities:
    return BackendExecCapabilities(
        adapter_kind="agy",
        protocol="agy-stream-json",
        supported_profiles=ALLOWED_EXEC_PROFILES,
        supports_server_native=True,
        supports_client_tools=True,
        translator_id="exec-server-loop",
        capability_fingerprint="server-loop:test",
    )


@pytest.mark.parametrize("raw_headers", [{"X-Exec-Profile": "coder"}, {"X-Exec-Profile": "bogus"}])
def test_zero_canon_rejects_any_explicit_exec_header(raw_headers: dict[str, str]) -> None:
    """Zero-Canon + любой X-Exec-Profile (включая невалидный) даёт 400 zero_canon_capability_forbidden."""
    req = build_exec_request(raw_headers, {}, review_profile_zc=True)
    decision = resolve_exec_plan(
        ExecPolicyInput(
            request=req, feature_enabled=True, snapshot_valid=True, config_generation=1,
            principal_id="p1", grant=ExecGrant("g1", ALLOWED_EXEC_PROFILES, ("/work",)),
            capabilities=_caps(),
            cwd_facts=CwdFacts(True, True, "/work/a", True),
        )
    )
    assert decision.reject is not None
    assert decision.reject.http_status == 400
    assert decision.reject.code == "zero_canon_capability_forbidden"


@pytest.mark.parametrize(
    "grant",
    [
        None,
        ExecGrant("ro", frozenset({"ro"}), ("/work",)),
        ExecGrant("coder", ALLOWED_EXEC_PROFILES, ("/work",)),
    ],
)
def test_autonomy_high_forbidden_for_all_three_grant_states(grant: ExecGrant | None) -> None:
    """OPEN-06: autonomy='high' безусловно отклоняется 403 при отсутствии, ro и coder грантах."""
    req = build_exec_request({"X-Exec-Profile": "coder"}, {"autonomy": "high"}, review_profile_zc=False)
    decision = resolve_exec_plan(
        ExecPolicyInput(
            request=req, feature_enabled=True, snapshot_valid=True, config_generation=1,
            principal_id="p1" if grant else None, grant=grant, capabilities=_caps(),
            cwd_facts=CwdFacts(True, True, "/work/a", True),
        )
    )
    assert decision.reject is not None
    assert decision.reject.http_status == 403
    assert decision.reject.code == "exec_profile_forbidden"


@pytest.mark.parametrize(
    "subagent",
    [
        "answer-review-1",
        "panel-judge-k1",
        "brief-review-1",
        "judge-2",
        "reviewer-1",
        "skeptic-a3",
        "architect-1",
        "analyst-1",
    ],
)
def test_readonly_subagent_prefixes_never_get_coder(subagent: str) -> None:
    """Все read-only роли и составные префиксы сужаются до ro без cwd lock."""
    req = build_exec_request(
        {"X-Exec-Profile": "coder", "X-Subagent-Id": subagent}, {}, review_profile_zc=False
    )
    assert req.subagent_readonly is True
    decision = resolve_exec_plan(
        ExecPolicyInput(
            request=req, feature_enabled=True, snapshot_valid=True, config_generation=1,
            principal_id="p1", grant=ExecGrant("g1", ALLOWED_EXEC_PROFILES, ("/work",)),
            capabilities=_caps(),
            cwd_facts=CwdFacts(True, True, "/work/a", True),
        )
    )
    assert decision.allowed and decision.plan is not None
    assert decision.plan.effective_profile == "ro"
    assert decision.plan.requires_cwd_lock is False


def test_atomic_write_refuses_hardlink_without_touching_inode(tmp_path: Path) -> None:
    """W05: атомарная запись отклоняет hardlink-цель, не изменяя связанный инод."""
    original = tmp_path / "orig.txt"
    linked = tmp_path / "link.txt"
    original.write_text("secret", encoding="utf-8")
    os.link(original, linked)
    with pytest.raises(ValueError, match="hardlink_target_forbidden"):
        atomic_write_text(linked, "overwritten")
    assert original.read_text(encoding="utf-8") == "secret"


@pytest.mark.parametrize(
    "event",
    [
        ExecLoopEvent.HTTP_502,
        ExecLoopEvent.HTTP_504,
        ExecLoopEvent.EOF,
        ExecLoopEvent.SSE_OVERFLOW,
        ExecLoopEvent.LIVE_INVALIDATED,
        ExecLoopEvent.CANCEL_AFTER_EFFECT,
        ExecLoopEvent.REVOKE,
    ],
)
def test_fsm_possible_effect_transitions_to_unknown_without_retry(event: ExecLoopEvent) -> None:
    """GRAFT-05: любой сбой или отзыв после POSSIBLE_EFFECT даёт UNKNOWN, 0 retry/failover."""
    fsm = ExecLoopFsm("lease-1", epoch=1)
    assert fsm.advance("lease-1", 1, ExecLoopEvent.START_EFFECT).state == ExecLoopState.POSSIBLE_EFFECT
    res = fsm.advance("lease-1", 1, event)
    assert res.accepted is True
    assert res.state == ExecLoopState.UNKNOWN
    assert res.retry_allowed is False
    assert res.failover_allowed is False
    assert res.invalidate_slot is True
    assert res.cleanup_required is True
    # Старая эпоха отклоняется
    stale = fsm.advance("lease-1", 1, ExecLoopEvent.COMPLETE)
    assert stale.accepted is False and stale.reason == "stale_epoch"


@pytest.mark.parametrize("chunk_size", [1, 64, 1024])
def test_sse_framer_invariant_to_chunk_splits(chunk_size: int) -> None:
    """Разбиение SSE-потока по 1/64/1024 байта даёт идентичный результат."""
    stream = (
        b'data: {"delta":"<tool_call>{\\"name\\":\\"read_file\\"}"}\n\n'
        b'data: {"delta":"</tool_call>"}\n\n'
        b"data: [DONE]\n\n"
    )
    framer = BoundedSseFramer()
    for idx in range(0, len(stream), chunk_size):
        framer.feed(stream[idx : idx + chunk_size])
    summary = framer.finish()
    assert summary.saw_done is True
    assert summary.overflow is False
    assert summary.unclosed_tool_call is False
    assert summary.tool_call_count == 1
    assert len(summary.events) == 2


def test_sse_framer_detects_overflow_and_unclosed_tool_call() -> None:
    """Переполнение буфера и незакрытый <tool_call> не допускают исполнения инструмента."""
    overflow_framer = BoundedSseFramer(max_buffer_bytes=32)
    overflow_framer.feed(b"data: " + b"x" * 64)
    assert overflow_framer.finish().overflow is True

    unclosed = BoundedSseFramer()
    unclosed.feed(b'data: {"delta":"<tool_call>{\\"name\\":\\"bash\\"}"}\n\ndata: [DONE]\n\n')
    summary = unclosed.finish()
    assert summary.unclosed_tool_call is True
    assert summary.tool_call_count == 0
