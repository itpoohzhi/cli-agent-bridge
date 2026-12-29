"""UT-W4: L1 retention, dependency isolation, logging and Seatbelt boundaries."""

import ast
import os
from dataclasses import replace
from importlib import import_module
from itertools import product
from pathlib import Path
from unittest.mock import patch

import pytest

from core import seatbelt_cwd_guard as guard
from core.stdio_resident import retention_contract as rc
from core.stdio_resident.resident_reason_chain import (
    classify_release_retire_reason,
    is_chunking_allowed,
)
from core.stdio_resident.retention_contract import (
    Capability, Check, Disposition, Integrity, LifecycleStop, Outcome,
    Presence, ProofKind, Reason, RetentionPolicy, SyncProof, Termination,
)

ROOT = Path(__file__).resolve().parents[2]
RESIDENT = ROOT / 'core' / 'stdio_resident'
FLAG = guard.SEATBELT_DENY_CWD_WRITE_FLAG
TURN = rc.TurnRef(epoch=3, seq=7)
THINKING = rc.TurnRetentionFacts(
    turn=TURN, visible=Presence.ABSENT, tools=Presence.ABSENT,
    reasoning=Presence.PRESENT, termination=Termination.CLEAN,
    integrity=Integrity.COMPLETE, transport=Check.OK, isolation=Check.OK,
    auxiliary_lane=Check.OK, output_tokens=4096, non_answer_streak=2,
)
ANSWER = replace(THINKING, visible=Presence.PRESENT)
TOOLS = replace(ANSWER, tools=Presence.PRESENT)
EMPTY = replace(THINKING, reasoning=Presence.ABSENT)
LEGACY = SyncProof(ProofKind.LEGACY_CURRENT, TURN)
CURSOR = SyncProof(ProofKind.CURRENT_CURSOR, TURN, 'opaque-digest')
RESET = SyncProof(ProofKind.RESET_ACK, TURN)
ENABLED = RetentionPolicy(
    allow_thinking_only=True, max_output_tokens=4096, max_non_answer_streak=2,
)
RESUMABLE = replace(ENABLED, capabilities=frozenset({Capability.RESUMABLE_CURSOR}))
FRESH = replace(ENABLED, capabilities=frozenset({Capability.FRESH_RESET}))


@pytest.mark.parametrize('filename', ['retention_contract.py', 'resident_reason_chain.py'])
def test_clm01_l1_import_isolation(filename):
    path = RESIDENT / filename
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    # Closed dependency set excludes adapters, policy and all vendor/model modules.
    allowed = {'__future__', 'dataclasses', 'enum', 'typing', 'core.turn_outcome_contract'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allowed, (filename, node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, (filename, node.lineno, node.module)
            assert node.module in allowed, (filename, node.lineno, node.module)
            if node.module == 'core.turn_outcome_contract':
                assert {alias.name for alias in node.names} == {'TurnOutcomeKind'}


def test_clm01_retention_source_is_model_agnostic():
    source = (RESIDENT / 'retention_contract.py').read_text(encoding='utf-8').casefold()
    forbidden = ('gemini', 'helium', 'claude', 'codex', 'muse')
    assert not [name for name in forbidden if name in source]


@pytest.mark.parametrize('integrity', list(Integrity))
@pytest.mark.parametrize('tools,visible,reasoning', product(Presence, repeat=3))
def test_classify_turn_matrix(tools, visible, reasoning, integrity):
    facts = replace(THINKING, tools=tools, visible=visible, reasoning=reasoning,
                    integrity=integrity)
    expected = Outcome.UNKNOWN
    if tools is Presence.PRESENT:
        expected = Outcome.TOOL_CALLS
    elif visible is Presence.PRESENT:
        expected = Outcome.ANSWER
    elif (tools, visible, integrity) == (Presence.ABSENT, Presence.ABSENT, Integrity.COMPLETE):
        expected = {
            Presence.PRESENT: Outcome.THINKING_ONLY,
            Presence.ABSENT: Outcome.EMPTY,
            Presence.UNKNOWN: Outcome.UNKNOWN,
        }[reasoning]
    assert rc.classify_turn(facts) is expected


@pytest.mark.parametrize('stop', list(LifecycleStop))
@pytest.mark.parametrize('facts,proof', [
    (ANSWER, LEGACY),
    (THINKING, CURSOR),
    (replace(ANSWER, termination=Termination.TRUNCATED, integrity=Integrity.DROPPED,
             transport=Check.BAD, isolation=Check.BAD, auxiliary_lane=Check.BAD),
     replace(LEGACY, turn=rc.TurnRef(3, 6))),
])
def test_lifecycle_stop_always_wins(stop, facts, proof):
    decision = rc.decide_retention(replace(facts, lifecycle_stop=stop), RESUMABLE, proof)
    assert decision.disposition is Disposition.RETIRE
    assert decision.reason is Reason(stop.value)
    if facts.termination is Termination.TRUNCATED:
        assert Reason.TRUNCATED in decision.additional_reasons
        assert Reason.STALE_PROOF in decision.additional_reasons


@pytest.mark.parametrize('facts,proof,reason', [
    (replace(ANSWER, termination=Termination.TRUNCATED), LEGACY, Reason.TRUNCATED),
    (replace(ANSWER, termination=Termination.RUNAWAY), LEGACY, Reason.RUNAWAY),
    (replace(ANSWER, termination=Termination.FAILED), LEGACY, Reason.FAILED),
    (replace(ANSWER, integrity=Integrity.MALFORMED), LEGACY, Reason.MALFORMED),
    (replace(ANSWER, integrity=Integrity.DROPPED), LEGACY, Reason.DROPPED),
    (replace(ANSWER, transport=Check.BAD), LEGACY, Reason.TRANSPORT_BAD),
    (replace(ANSWER, isolation=Check.BAD), LEGACY, Reason.ISOLATION_BAD),
    (replace(ANSWER, auxiliary_lane=Check.BAD), LEGACY, Reason.LANE_POISONED),
    (EMPTY, LEGACY, Reason.EMPTY),
    (ANSWER, replace(LEGACY, turn=rc.TurnRef(3, 6)), Reason.STALE_PROOF),
    (ANSWER, replace(LEGACY, turn=rc.TurnRef(2, 7)), Reason.STALE_PROOF),
    (THINKING, replace(CURSOR, turn=None), Reason.STALE_PROOF),
])
def test_defects_force_retirement(facts, proof, reason):
    decision = rc.decide_retention(facts, RESUMABLE, proof)
    assert decision.disposition is Disposition.RETIRE
    assert decision.reason is reason


@pytest.mark.parametrize('facts,outcome', [(ANSWER, Outcome.ANSWER), (TOOLS, Outcome.TOOL_CALLS)])
def test_legacy_current_keeps_resumable(facts, outcome):
    decision = rc.decide_retention(facts, RetentionPolicy(), LEGACY)
    assert decision == rc.RetentionDecision(
        outcome, Disposition.KEEP_RESUMABLE, Reason.LEGACY_CHECKPOINT,
    )


@pytest.mark.parametrize('facts,policy,proof,disposition,reason', [
    (THINKING, RetentionPolicy(), CURSOR, Disposition.RETIRE, Reason.EXTENSION_DISABLED),
    (replace(THINKING, output_tokens=62098), RESUMABLE, CURSOR,
     Disposition.RETIRE, Reason.LIMIT_EXCEEDED),
    (replace(THINKING, output_tokens=4097), RESUMABLE, CURSOR,
     Disposition.RETIRE, Reason.LIMIT_EXCEEDED),
    (replace(THINKING, non_answer_streak=3), RESUMABLE, CURSOR,
     Disposition.RETIRE, Reason.LIMIT_EXCEEDED),
    (THINKING, ENABLED, CURSOR, Disposition.RETIRE, Reason.CAPABILITY_UNPROVEN),
    (THINKING, ENABLED, RESET, Disposition.RETIRE, Reason.CAPABILITY_UNPROVEN),
    (THINKING, FRESH, CURSOR, Disposition.RETIRE, Reason.CAPABILITY_UNPROVEN),
    (THINKING, RESUMABLE, RESET, Disposition.RETIRE, Reason.CAPABILITY_UNPROVEN),
    (THINKING, RESUMABLE, LEGACY, Disposition.RETIRE, Reason.NO_CHECKPOINT),
    (THINKING, RESUMABLE, CURSOR, Disposition.KEEP_RESUMABLE, Reason.CURRENT_CURSOR),
    (THINKING, FRESH, RESET, Disposition.KEEP_FRESH_ONLY, Reason.RESET_ACK),
])
def test_thinking_only_retention(facts, policy, proof, disposition, reason):
    decision = rc.decide_retention(facts, policy, proof)
    assert decision == rc.RetentionDecision(Outcome.THINKING_ONLY, disposition, reason)


@pytest.mark.parametrize('facts,policy', [
    (replace(THINKING, output_tokens=None), RESUMABLE),
    (replace(THINKING, output_tokens=-1), RESUMABLE),
    (replace(THINKING, non_answer_streak=0), RESUMABLE),
    (replace(THINKING, termination=Termination.UNKNOWN), RESUMABLE),
    (replace(THINKING, transport=Check.UNKNOWN), RESUMABLE),
    (replace(THINKING, isolation=Check.UNKNOWN), RESUMABLE),
    (replace(THINKING, auxiliary_lane=Check.UNKNOWN), RESUMABLE),
    (THINKING, replace(RESUMABLE, max_output_tokens=None)),
    (THINKING, replace(RESUMABLE, max_non_answer_streak=None)),
])
def test_thinking_only_incomplete_evidence(facts, policy):
    decision = rc.decide_retention(facts, policy, CURSOR)
    assert decision.disposition is Disposition.RETIRE
    assert decision.reason is Reason.INCOMPLETE_EVIDENCE


def test_telemetry_exact_allowlist():
    facts = replace(THINKING, lifecycle_stop=LifecycleStop.DRAINING, transport=Check.BAD)
    decision = rc.decide_retention(facts, RESUMABLE, CURSOR)
    event = rc.build_turn_telemetry_event(decision, facts, correlation_id='turn-7')
    assert event == {
        'correlation_id': 'turn-7', 'epoch': 3, 'seq': 7,
        'outcome': 'thinking_only', 'disposition': 'retire', 'reason': 'draining',
        'additional_reasons': ['transport_bad'], 'output_tokens': 4096,
        'non_answer_streak': 2,
    }
    assert {'text', 'reasoning'}.isdisjoint(event)


def test_chunking_hard_disable():
    assert is_chunking_allowed(True) is False
    assert is_chunking_allowed(True, hard_disabled=False) is True
    assert is_chunking_allowed(False, hard_disabled=False) is False


@pytest.mark.parametrize('fallback,primary,secondary', [
    ('draining', 'draining', ('thinking_only_output', 'no_checkpoint')),
    ('no_checkpoint', 'thinking_only_output', ('no_checkpoint',)),
])
def test_release_retire_reason_precedence(fallback, primary, secondary):
    chain = classify_release_retire_reason(
        text='', reasoning='nonempty', tool_calls_count=0,
        has_checkpoint=False, fallback_reason=fallback,
    )
    assert chain.primary == primary
    assert chain.secondary == secondary


def test_compactor_info_logger():
    (path,) = (ROOT / 'core').rglob('telemetry_log_wiring.py')
    wiring = import_module('.'.join(path.relative_to(ROOT).with_suffix('').parts))
    assert 'core.agy_prompt_tool_compactor' in wiring.RESIDENT_INFO_LOGGERS


@pytest.mark.parametrize('raw,expected', [
    ('true', True), ('0', False), ('maybe', None), ('', None), (123, None),
])
def test_parse_strict_bool(raw, expected):
    assert guard.parse_strict_bool(raw) is expected


@pytest.mark.parametrize('snapshot,env,expected', [
    (None, {}, False), ({}, {}, False),
    ({FLAG: 'maybe'}, {FLAG: 'true'}, None),
    ({FLAG: ''}, {FLAG: 'true'}, None),
    ({}, {FLAG: 'maybe'}, None),
    ({FLAG: '0'}, {FLAG: 'true'}, False),
    ({FLAG: True}, {FLAG: '0'}, True),
    ({FLAG: 'true'}, {FLAG: 'invalid'}, True),
])
def test_seatbelt_resolution(snapshot, env, expected):
    assert guard.resolve_seatbelt_deny_cwd_write_enabled(snapshot, env) is expected


def test_missing_snapshot_uses_env(tmp_path):
    path = tmp_path / 'missing.json'
    assert guard.load_seatbelt_deny_cwd_write_enabled(path, env={FLAG: 'true'}) is True


def test_corrupt_snapshot_rejects_env_fallback(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text('{broken', encoding='utf-8')
    assert guard.load_seatbelt_deny_cwd_write_enabled(path, env={FLAG: 'true'}) is None


def test_snapshot_symlink_fails_closed(tmp_path):
    target = tmp_path / 'target.json'
    target.write_text('{}', encoding='utf-8')
    link = tmp_path / 'config.json'
    link.symlink_to(target)
    assert guard.load_seatbelt_deny_cwd_write_enabled(link, env={FLAG: 'true'}) is None


@pytest.mark.parametrize('env', [{}, {FLAG: 'true'}, {FLAG: '0'}])
def test_lstat_permission_error_fails_closed(tmp_path, env):
    path = tmp_path / 'config.json'
    path.write_text('{}', encoding='utf-8')
    with patch.object(guard, 'os', wraps=os) as filesystem:
        filesystem.lstat.side_effect = PermissionError('denied')
        result = guard.load_seatbelt_deny_cwd_write_enabled(path, env=env)
        filesystem.lstat.assert_called_once()
    assert result is None
