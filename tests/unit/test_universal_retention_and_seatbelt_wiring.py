"""UT-W4 / UT-R1-T: L1 retention, isolation, teardown, logging and Seatbelt wiring."""

import ast
import logging
import os
import re
from dataclasses import replace
from importlib import import_module
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from adapters.stdio_drivers import agy_slot_factory as slot_factory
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
UNKNOWN = replace(THINKING, reasoning=Presence.UNKNOWN)
LEGACY = SyncProof(ProofKind.LEGACY_CURRENT, TURN)
CURSOR = SyncProof(ProofKind.CURRENT_CURSOR, TURN, 'opaque-digest')
RESET = SyncProof(ProofKind.RESET_ACK, TURN)
ENABLED = RetentionPolicy(allow_thinking_only=True, max_output_tokens=4096, max_non_answer_streak=2)
RESUMABLE = replace(ENABLED, capabilities=frozenset({Capability.RESUMABLE_CURSOR}))
FRESH = replace(ENABLED, capabilities=frozenset({Capability.FRESH_RESET}))
FORBIDDEN_VENDORS = (
    'gemini', 'helium', 'claude', 'codex', 'muse',
    'agy', 'openai', 'anthropic', 'google', 'gpt',
)
_VENDOR_RE = re.compile(
    r'(?<![a-z0-9])(?:' + '|'.join(FORBIDDEN_VENDORS) + r')(?![a-z0-9])', re.IGNORECASE,
)


def _assert_no_vendor_tokens(source: str) -> None:
    hits = sorted({m.group(0).casefold() for m in _VENDOR_RE.finditer(source)})
    assert not hits, hits


@pytest.mark.parametrize('filename', ['retention_contract.py', 'resident_reason_chain.py'])
def test_clm01_l1_import_isolation(filename):
    path = RESIDENT / filename
    source = path.read_text(encoding='utf-8')
    tree = ast.parse(source, filename=str(path))
    allowed = {'__future__', 'dataclasses', 'enum', 'typing', 'core.turn_outcome_contract'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allowed, (filename, node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module in allowed, (filename, node.lineno, node.module)
            if node.module == 'core.turn_outcome_contract':
                assert {alias.name for alias in node.names} == {'TurnOutcomeKind'}
    if filename == 'retention_contract.py':
        _assert_no_vendor_tokens(source)


def test_clm01_retention_source_is_model_agnostic():
    _assert_no_vendor_tokens((RESIDENT / 'retention_contract.py').read_text(encoding='utf-8'))


@pytest.mark.parametrize('integrity', list(Integrity))
@pytest.mark.parametrize('tools,visible,reasoning', product(Presence, repeat=3))
def test_classify_turn_matrix(tools, visible, reasoning, integrity):
    facts = replace(THINKING, tools=tools, visible=visible, reasoning=reasoning, integrity=integrity)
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
    assert decision.disposition is Disposition.RETIRE and decision.reason is Reason(stop.value)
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
    assert decision.disposition is Disposition.RETIRE and decision.reason is reason


@pytest.mark.parametrize('facts,outcome', [(ANSWER, Outcome.ANSWER), (TOOLS, Outcome.TOOL_CALLS)])
def test_legacy_current_keeps_resumable(facts, outcome):
    decision = rc.decide_retention(facts, RetentionPolicy(), LEGACY)
    assert decision == rc.RetentionDecision(outcome, Disposition.KEEP_RESUMABLE, Reason.LEGACY_CHECKPOINT)


@pytest.mark.parametrize('policy', [RetentionPolicy(), RESUMABLE])
@pytest.mark.parametrize('facts', [
    UNKNOWN,
    replace(ANSWER, termination=Termination.UNKNOWN),
    replace(ANSWER, transport=Check.UNKNOWN),
])
def test_legacy_current_rejects_unknown_facts(facts, policy):
    assert rc.decide_retention(facts, policy, LEGACY).disposition is Disposition.RETIRE


@pytest.mark.parametrize('facts,policy,proof,disposition,reason', [
    (THINKING, RetentionPolicy(), CURSOR, Disposition.RETIRE, Reason.EXTENSION_DISABLED),
    (replace(THINKING, output_tokens=62098), RESUMABLE, CURSOR, Disposition.RETIRE, Reason.LIMIT_EXCEEDED),
    (replace(THINKING, output_tokens=4097), RESUMABLE, CURSOR, Disposition.RETIRE, Reason.LIMIT_EXCEEDED),
    (replace(THINKING, non_answer_streak=3), RESUMABLE, CURSOR, Disposition.RETIRE, Reason.LIMIT_EXCEEDED),
    (THINKING, ENABLED, CURSOR, Disposition.RETIRE, Reason.CAPABILITY_UNPROVEN),
    (THINKING, ENABLED, RESET, Disposition.RETIRE, Reason.CAPABILITY_UNPROVEN),
    (THINKING, FRESH, CURSOR, Disposition.RETIRE, Reason.CAPABILITY_UNPROVEN),
    (THINKING, RESUMABLE, RESET, Disposition.RETIRE, Reason.CAPABILITY_UNPROVEN),
    (THINKING, RESUMABLE, LEGACY, Disposition.RETIRE, Reason.NO_CHECKPOINT),
    (THINKING, RESUMABLE, CURSOR, Disposition.KEEP_RESUMABLE, Reason.CURRENT_CURSOR),
    (THINKING, FRESH, RESET, Disposition.KEEP_FRESH_ONLY, Reason.RESET_ACK),
])
def test_thinking_only_retention(facts, policy, proof, disposition, reason):
    assert rc.decide_retention(facts, policy, proof) == rc.RetentionDecision(
        Outcome.THINKING_ONLY, disposition, reason,
    )


@pytest.mark.parametrize('facts,policy,proof', [
    (replace(THINKING, output_tokens=None), RESUMABLE, CURSOR),
    (replace(THINKING, output_tokens=-1), RESUMABLE, CURSOR),
    (replace(THINKING, output_tokens=float('nan')), RESUMABLE, CURSOR),
    (replace(THINKING, output_tokens=True), RESUMABLE, CURSOR),
    (replace(THINKING, non_answer_streak=0), RESUMABLE, CURSOR),
    (replace(THINKING, termination=Termination.UNKNOWN), RESUMABLE, CURSOR),
    (replace(THINKING, transport=Check.UNKNOWN), RESUMABLE, CURSOR),
    (replace(THINKING, isolation=Check.UNKNOWN), RESUMABLE, CURSOR),
    (replace(THINKING, auxiliary_lane=Check.UNKNOWN), RESUMABLE, CURSOR),
    (THINKING, replace(RESUMABLE, max_output_tokens=None), CURSOR),
    (THINKING, replace(RESUMABLE, max_output_tokens=True), CURSOR),
    (THINKING, replace(RESUMABLE, max_non_answer_streak=None), CURSOR),
    (THINKING, RESUMABLE, SyncProof(ProofKind.CURRENT_CURSOR, TURN, '')),
    (THINKING, RESUMABLE, SyncProof(ProofKind.CURRENT_CURSOR, TURN, '   ')),
])
def test_thinking_only_incomplete_evidence(facts, policy, proof):
    decision = rc.decide_retention(facts, policy, proof)
    assert decision.disposition is Disposition.RETIRE and decision.reason is Reason.INCOMPLETE_EVIDENCE


def test_telemetry_exact_allowlist():
    facts = replace(THINKING, lifecycle_stop=LifecycleStop.DRAINING, transport=Check.BAD)
    decision = rc.decide_retention(facts, RESUMABLE, CURSOR)
    event = rc.build_turn_telemetry_event(decision, facts, correlation_id='turn-7')
    assert event == {
        'correlation_id': 'turn-7', 'epoch': 3, 'seq': 7,
        'outcome': 'thinking_only', 'disposition': 'retire', 'reason': 'draining',
        'additional_reasons': ['transport_bad'], 'output_tokens': 4096, 'non_answer_streak': 2,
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
    assert (chain.primary, chain.secondary) == (primary, secondary)


@pytest.mark.parametrize('reason', [
    'draining', 'disabled', 'not_owned', 'ownership_lost', 'cancelled', 'disconnected',
])
def test_release_retire_teardown_reasons_win(reason):
    chain = classify_release_retire_reason(
        text='', reasoning='thinking', tool_calls_count=0,
        has_checkpoint=False, fallback_reason=reason,
    )
    assert chain.primary == reason


def test_compactor_info_logger():
    (path,) = (ROOT / 'core').rglob('telemetry_log_wiring.py')
    wiring = import_module('.'.join(path.relative_to(ROOT).with_suffix('').parts))
    assert 'core.agy_prompt_tool_compactor' in wiring.RESIDENT_INFO_LOGGERS


@pytest.mark.parametrize('raw,expected', [
    ('true', True), ('0', False), ('maybe', None), ('', None), ('   ', None), (123, None),
])
def test_parse_strict_bool(raw, expected):
    assert guard.parse_strict_bool(raw) is expected


@pytest.mark.parametrize('snapshot,env,expected', [
    (None, {}, False), ({}, {}, False),
    ({}, {FLAG: ''}, None), ({}, {FLAG: '   '}, None),
    (None, {FLAG: ''}, None), (None, {FLAG: '   '}, None),
    ({FLAG: 'maybe'}, {FLAG: 'true'}, None), ({FLAG: ''}, {FLAG: 'true'}, None),
    ({}, {FLAG: 'maybe'}, None), ({FLAG: '0'}, {FLAG: 'true'}, False),
    ({FLAG: True}, {FLAG: '0'}, True), ({FLAG: 'true'}, {FLAG: 'invalid'}, True),
])
def test_seatbelt_resolution(snapshot, env, expected):
    assert guard.resolve_seatbelt_deny_cwd_write_enabled(snapshot, env) is expected


def test_missing_snapshot_uses_env(tmp_path):
    assert guard.load_seatbelt_deny_cwd_write_enabled(tmp_path / 'missing.json', env={FLAG: 'true'}) is True


def test_corrupt_snapshot_rejects_env_fallback(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text('{broken', encoding='utf-8')
    assert guard.load_seatbelt_deny_cwd_write_enabled(path, env={FLAG: 'true'}) is None


def test_snapshot_symlink_fails_closed(tmp_path):
    target, link = tmp_path / 'target.json', tmp_path / 'config.json'
    target.write_text('{}', encoding='utf-8')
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


def _make_slot_case(
    tmp_path: Path, *, build_argv, emulate_iso: bool = False,
    zero_canon: bool = False, use_standby: bool = False,
):
    slot_home, removed, spawned = tmp_path / 'slot', [], []
    home_store = SimpleNamespace(
        prepare_slot_home=lambda k, g, s: slot_home, remove_slot_home=removed.append,
    )
    standby = SimpleNamespace(
        register_spec=lambda *a, **kw: None, claim=lambda *a, **kw: None,
        submit_demand=lambda *a, **kw: None, release_claimed=lambda *a, **kw: None,
    ) if use_standby else None
    def fake_transport(argv, env, cwd):
        spawned.append((argv, env, cwd))
        return SimpleNamespace(write_frame=lambda _frame: None)
    deps = slot_factory.SlotFactoryDeps(
        home_store=home_store, driver=SimpleNamespace(build_argv=build_argv, build_env=dict),
        base_env={}, source_home=tmp_path / 'src', transport_factory=fake_transport,
        clock=lambda: 10.0, standby_runtime=standby,
        launcher_path='/bin/agy', snapshot_dbs_fn=lambda _state: None,
    )
    accel = SimpleNamespace(
        pressure_admission_enabled=False, emulate_isolation_enabled=emulate_iso,
        demand_standby_enabled=use_standby,
    )
    key = SimpleNamespace(model='m', effort='high', owner_hash='o', profile_tag='std', session_key='s1')
    ctx = SimpleNamespace(
        target_model='m', model='m', effort='high', cwd='/work',
        emulate_tools=True, images=(), zero_canon=zero_canon, fwd_env={},
    )
    req = slot_factory.SlotCreateRequest(
        key=key, ctx=ctx, gen=1, fingerprint='fp', required_s=60,
        turn_policy=SimpleNamespace(accel=accel, policy_digest=lambda: 'pol-1'),
        total_mem_mb=16384, free_mem_pct=50, observed_rss_mb=100,
    )
    return deps, req, slot_home, removed, spawned


def test_create_agy_slot_invalid_seatbelt_config_refuses_slot(tmp_path, caplog):
    argv_calls: list[dict[str, object]] = []
    deps, req, slot_home, removed, spawned = _make_slot_case(
        tmp_path, build_argv=lambda _b, opts: argv_calls.append(opts) or ['/bin/agy'],
    )
    with (
        caplog.at_level(logging.WARNING, logger=slot_factory.__name__),
        patch.object(slot_factory, 'load_seatbelt_deny_cwd_write_enabled', return_value=None),
    ):
        outcome = slot_factory.create_agy_slot(deps, req)
    assert outcome is None and removed == [slot_home] and not argv_calls and not spawned
    assert 'seatbelt_config_invalid_refusing_slot' in caplog.text


def test_create_agy_slot_build_argv_seatbelt_error_refuses_slot(tmp_path, caplog):
    def raise_cwd(_b, _opts):
        raise ValueError('seatbelt_cwd_required')

    deps, req, slot_home, removed, spawned = _make_slot_case(tmp_path, build_argv=raise_cwd)
    with (
        caplog.at_level(logging.WARNING, logger=slot_factory.__name__),
        patch.object(slot_factory, 'load_seatbelt_deny_cwd_write_enabled', return_value=True),
    ):
        outcome = slot_factory.create_agy_slot(deps, req)
    assert outcome is None and removed == [slot_home] and not spawned
    assert 'seatbelt_or_argv_refused err=ValueError' in caplog.text


@pytest.mark.parametrize('emulate_iso,argv,expected_iso', [
    (False, [guard.SANDBOX_EXEC_BIN, '-p', '(version 1)', '/bin/agy', '--print-timeout', '60s'],
     'seatbelt_ro_cwd'),
    (False, ['/bin/agy', '--print-timeout', '60s'], 'off'),
    (True, [guard.SANDBOX_EXEC_BIN, '-p', '(version 1)', '/bin/agy', '--print-timeout', '60s'],
     'emulate_no_attachments+seatbelt_ro_cwd'),
    (True, ['/bin/agy', '--print-timeout', '60s'], 'emulate_no_attachments'),
])
def test_create_agy_slot_opts_and_standby_isolation_mode(tmp_path, emulate_iso, argv, expected_iso):
    seen_opts: list[dict[str, object]] = []
    deps, req, _slot_home, removed, spawned = _make_slot_case(
        tmp_path, build_argv=lambda _b, opts: (seen_opts.append(opts), argv)[1],
        emulate_iso=emulate_iso, zero_canon=True, use_standby=True,
    )
    with (
        patch.object(slot_factory, 'load_seatbelt_deny_cwd_write_enabled', return_value=True),
        patch.object(slot_factory, 'build_agy_profile_key',
                     wraps=slot_factory.build_agy_profile_key) as pk_spy,
    ):
        outcome = slot_factory.create_agy_slot(deps, req)
    assert outcome is not None and not outcome.standby_hit and not removed and len(spawned) == 1
    assert seen_opts[0]['seatbelt_deny_cwd_write_enabled'] is True
    assert seen_opts[0]['cwd'] == '/work' and seen_opts[0]['zero_canon'] is True
    assert pk_spy.call_count == 1
    iso_mode = pk_spy.call_args.kwargs['isolation_mode']
    assert iso_mode == expected_iso
    assert ('seatbelt_ro_cwd' in iso_mode) is (argv[0] == guard.SANDBOX_EXEC_BIN)
