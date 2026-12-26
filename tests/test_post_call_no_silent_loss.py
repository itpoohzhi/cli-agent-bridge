"""L1: инвариант B-05 — вызов после пост-вызовного отсечения не теряется молча."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from itertools import product

import pytest

from core.tool_emulation import LiveParserError, StreamNormalizer
from core.tool_post_call_policy import (
    EchoPolicyMode,
    PostCallAction,
    PostCallContext,
    PostCallDecision,
    PostCallEvent,
    PostCallFSM,
    PostCallPolicy,
    PostCallState,
)

_S, _E, _A = PostCallState, PostCallEvent, PostCallAction
_REOPEN_PAIR = (_S.POST_CALL_SUPPRESSED, _E.TOOL_OPEN)
_CONTINUE = (_S.ACTIVE, (_A.CONTINUE,), "")
_FAIL = (_S.FAILED, (_A.RAISE_PARSE_ERROR,), "")
_CUTOFF = (
    _S.POST_CALL_SUPPRESSED,
    (_A.LOG_CUTOFF_ONCE, _A.CLEAR_TAIL_BUF, _A.DROP_SILENTLY),
    "post_call_orphan_tool_close",
)
_DROP = (_S.POST_CALL_SUPPRESSED, (_A.DROP_SILENTLY,), "")

# Ожидания ACTIVE заданы для strict-контекста с одним выданным вызовом и cutoff.
_ACTIVE_EXPECTED = {
    _E.TEXT_CHUNK: _CONTINUE,
    _E.TOOL_OPEN: _CONTINUE,
    _E.TOOL_CALL_EMITTED: _CONTINUE,
    _E.ORPHAN_TOOL_CLOSE: _CUTOFF,
    _E.ORPHAN_REASONING_CLOSE: _CUTOFF,
    _E.ORPHAN_OTHER_SERVICE_TAG: _FAIL,
    _E.UNCLOSED_AT_EOF: _FAIL,
    _E.EOF: _CONTINUE,
}


def _expected(state: PostCallState, event: PostCallEvent, tail_scan: bool):
    if state is _S.ACTIVE:
        return _ACTIVE_EXPECTED[event]
    if state is _S.FAILED:
        return _FAIL
    if event is _E.TOOL_OPEN:
        if tail_scan:
            return (_S.ACTIVE, (_A.CONTINUE,), "post_call_tail_scan_reopen")
        return (_S.FAILED, (_A.RAISE_PARSE_ERROR,), "post_call_tool_open_without_tail_scan")
    if event is _E.EOF:
        return (_S.POST_CALL_SUPPRESSED, (_A.FINISH_CLEAN,), "")
    return _DROP


def _decide(state: PostCallState, event: PostCallEvent, tail_scan: bool) -> PostCallDecision:
    ctx = PostCallContext(True, True, False, False, 1, tail_scan_enabled=tail_scan)
    return PostCallFSM.decide(state, event, ctx)


@pytest.mark.parametrize("tail_scan", [False, True])
@pytest.mark.parametrize("event", list(PostCallEvent))
@pytest.mark.parametrize("state", list(PostCallState))
def test_every_transition_with_and_without_tail_scan(
    state: PostCallState, event: PostCallEvent, tail_scan: bool
) -> None:
    decision = _decide(state, event, tail_scan)
    assert (decision.next_state, decision.actions, decision.reason) == _expected(
        state, event, tail_scan
    )
    if event is _E.TOOL_OPEN:
        assert decision.drop_silently is False
    if (state, event) != _REOPEN_PAIR:
        assert decision == _decide(state, event, not tail_scan)


def test_reopen_depends_only_on_tail_scan_flag() -> None:
    for cutoff, strict, reject, has_open, calls in product(
        (False, True), (False, True), (False, True), (False, True), (0, 1, 7)
    ):
        for tail_scan in (False, True):
            ctx = PostCallContext(cutoff, strict, reject, has_open, calls, tail_scan)
            decision = PostCallFSM.decide(*_REOPEN_PAIR, ctx)
            assert decision.raise_parse_error is not tail_scan
            assert decision.next_state is (_S.ACTIVE if tail_scan else _S.FAILED)


def test_legacy_context_without_tail_scan_is_fail_closed() -> None:
    positional = PostCallContext(True, True, False, False, 1)
    keyword = PostCallContext(
        cutoff_enabled=True, strict_live=True, reject_tools=False,
        has_open_block=False, calls_count=1,
    )
    for ctx in (positional, keyword):
        assert ctx.tail_scan_enabled is False
        decision = PostCallFSM.decide(*_REOPEN_PAIR, ctx)
        assert decision.next_state is _S.FAILED
        assert decision.raise_parse_error is True


def test_policy_safe_defaults_and_legacy_constructor() -> None:
    default = PostCallPolicy()
    assert default.cutoff_enabled is False
    assert default.tail_scan_enabled is False
    assert default.json_repair_enabled is False
    assert default.envelope_normalization_enabled is False
    assert default.envelope_conflict_guard_enabled is True
    assert default.echo_dedup_mode is EchoPolicyMode.OFF
    legacy = PostCallPolicy(True, 64, 512, True)
    assert (legacy.cutoff_enabled, legacy.diagnostic_window_chars) == (True, 64)
    assert (legacy.diagnostic_redact_margin_chars, legacy.json_repair_enabled) == (512, True)
    assert legacy.tail_scan_enabled is False
    with pytest.raises(FrozenInstanceError):
        setattr(default, "tail_scan_enabled", True)


def _block(command: str) -> str:
    return f'<tool_call>{{"name":"bash","arguments":{{"command":"{command}"}}}}</tool_call>'


_SCENARIO = _block("first") + "</tool_call>" + _block("second")


def _run_scenario(cutoff: bool, step: int) -> tuple[StreamNormalizer, LiveParserError | None]:
    """Прогоняет `[call, orphan </tool_call>, call]` кусками по `step` символов."""
    normalizer = StreamNormalizer(strict_live=True)
    normalizer.configure_post_call_policy(PostCallPolicy(cutoff_enabled=cutoff))
    try:
        for start in range(0, len(_SCENARIO), step):
            normalizer.feed_text(_SCENARIO[start : start + step])
        normalizer.finish()
    except LiveParserError as exc:
        return normalizer, exc
    return normalizer, None


def _commands(normalizer: StreamNormalizer) -> list[str]:
    return [str(call["arguments"]) for call in normalizer.tool_calls]


@pytest.mark.parametrize("step", [1, len(_SCENARIO)])
def test_orphan_close_without_cutoff_is_fail_closed(step: int) -> None:
    normalizer, error = _run_scenario(cutoff=False, step=step)
    assert error is not None
    assert len(normalizer.tool_calls) == 1


@pytest.mark.parametrize("step", [1, len(_SCENARIO)])
def test_orphan_close_with_cutoff_keeps_first_call(step: int) -> None:
    normalizer, _error = _run_scenario(cutoff=True, step=step)
    assert "first" in _commands(normalizer)[0]
    assert "</tool_call>" not in normalizer.content


@pytest.mark.parametrize("step", [1, len(_SCENARIO)])
def test_second_call_is_delivered_or_refused(step: int) -> None:
    normalizer, error = _run_scenario(cutoff=True, step=step)
    assert error is not None or any("second" in item for item in _commands(normalizer))
