"""PARTIAL Cycle 2 coverage for agy resume.

Covered: F-019 (plan layer), F-021, F-012, F-003 (closed/drain gate only),
F-004 (store epoch only).
NOT covered: F-001, F-002, F-003 broken-pipe race, F-004 coordinator replay,
oversized-response settle(). Their signatures were not supplied.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from adapters.agy_resume_config_io import agy_resume_config_sha256
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_resume import AgyTurnResume, ResumeRequest
from core.agy_conversation_store import AgyConversationStore
from core.agy_resume_plan import (
    MAX_ECHO_CHARS,
    TurnShape,
    build_echo,
    make_checkpoint,
    select_delta,
    shape_fingerprint,
)
from core.backend_adapter import BackendUnavailable

_CONFIG_ENV = 'AGY_BRIDGE_DYNAMIC_CONFIG_PATH'
_FLAG = 'BRIDGE_AGY_CONVERSATION_RESUME_ENABLED'


def _call(call_id: str = 'c1', arguments: str = '{"a":1,"b":2}') -> Any:
    function = SimpleNamespace(name='read_file', arguments=arguments)
    return cast('Any', SimpleNamespace(id=call_id, function=function))


def _block(call_id: str = 'c1', arguments: dict[str, int] | None = None) -> str:
    args = arguments or {'a': 1, 'b': 2}
    payload = {'name': 'read_file', 'arguments': args, 'id': call_id}
    return f'<tool_call>{json.dumps(payload)}</tool_call>'


def _tool_prompt(*blocks: str) -> str:
    answer = '\n'.join(('OK', *blocks))
    result = '[tool result c1] (read_file)\nok'
    return f'hello\n\n[assistant]\n{answer}\n\n{result}\n\n[user]\nnext'


def _reason(prompt: str, echo: tuple[str, ...], first: str = 'hello') -> str:
    shape = TurnShape(
        model=cast('Any', 'm'),
        effort=cast('Any', 'low'),
        cwd=cast('Any', '/w'),
        emulate_tools=True,
        tools=cast('Any', ()),
    )
    fingerprint = shape_fingerprint(shape)
    checkpoint = make_checkpoint(first, fingerprint, echo)
    return select_delta(prompt, fingerprint, checkpoint).reason


def test_echo_rejects_deleted_answer_moved_to_user() -> None:
    echo = build_echo('OK')
    assert _reason('hello\n\n[assistant]\nOK\n\n[user]\nnext', echo) == 'resumed'
    moved = 'hello\n\n[user]\nOK\n\n[user]\nnext'
    assert _reason(moved, echo) == 'echo_mismatch'


@pytest.mark.parametrize(
    'changed',
    [_block(arguments={'a': 9, 'b': 2}), _block(call_id='c9')],
    ids=['arguments', 'id'],
)
def test_echo_rejects_modified_tool_args_and_id(changed: str) -> None:
    echo = build_echo('OK', tool_calls=[_call()])
    assert _reason(_tool_prompt(_block()), echo) == 'resumed'
    assert _reason(_tool_prompt(changed), echo) == 'echo_mismatch'


def test_echo_rejects_modified_prior_tool_result_in_prefix() -> None:
    first = 'hello\n\n[tool result c0] (read_file)\nold'
    echo = build_echo('OK')
    prompt = f'{first}\n\n[assistant]\nOK\n\n[user]\nnext'
    assert _reason(prompt, echo, first) == 'resumed'
    rewritten = prompt.replace('\nold', '\nnew')
    assert _reason(rewritten, echo, first) == 'prompt_rewritten'


def test_echo_rejects_extra_or_missing_tool_call() -> None:
    echo = build_echo('OK', tool_calls=[_call()])
    assert _reason(_tool_prompt(_block()), echo) == 'resumed'
    extra = _tool_prompt(_block(), _block(call_id='c2'))
    assert _reason(extra, echo) == 'echo_mismatch'
    assert _reason(_tool_prompt(), echo) == 'echo_mismatch'


def test_oversized_response_with_tool_calls_yields_no_echo() -> None:
    assert build_echo('x', tool_calls=[_call()])
    oversized = 'x' * (MAX_ECHO_CHARS + 1)
    assert build_echo(oversized, tool_calls=[_call()]) == ()


def test_aggregate_echo_budget_blocks_echo() -> None:
    assert build_echo('x' * MAX_ECHO_CHARS, tool_calls=[_call()]) == ()


def test_canonical_tool_call_key_order_resumes() -> None:
    echo = build_echo('OK', tool_calls=[_call()])
    reordered = _block(arguments={'b': 2, 'a': 1})
    assert _reason(_tool_prompt(reordered), echo) == 'resumed'


def _use_config(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setenv(_CONFIG_ENV, str(path))
    monkeypatch.setenv('AGY_DYNAMIC_CONFIG_MAX_BYTES', '1024')


def _config_outcome() -> str:
    try:
        return agy_resume_config_sha256()
    except Exception as exc:
        return f'raised:{type(exc).__name__}'


def test_regular_config_file_is_hashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / 'config.json'
    _use_config(monkeypatch, path)
    path.write_bytes(b'a' * 1024)
    first = agy_resume_config_sha256()
    assert agy_resume_config_sha256() == first
    path.write_bytes(b'b' * 1024)
    assert agy_resume_config_sha256() != first


def test_fifo_without_writer_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / 'config.fifo'
    os.mkfifo(path)
    _use_config(monkeypatch, path)
    done: list[str] = []
    worker = threading.Thread(
        target=lambda: done.append(_config_outcome()), daemon=True
    )
    worker.start()
    worker.join(2.0)
    blocked = worker.is_alive()
    if blocked:
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(2.0)
    assert not blocked
    assert len(done) == 1


def test_oversized_config_file_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / 'config.json'
    _use_config(monkeypatch, path)
    path.write_bytes(b'a' * 1025)
    first = _config_outcome()
    path.write_bytes(b'b' * 1025)
    assert _config_outcome() == first


def test_symlinked_config_file_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / 'target.json'
    link = tmp_path / 'link.json'
    target.write_bytes(b'{"a": 1}')
    link.symlink_to(target)
    _use_config(monkeypatch, link)
    first = _config_outcome()
    target.write_bytes(b'{"a": 2}')
    assert _config_outcome() == first


def _commit(store: AgyConversationStore, epoch: Any, is_enabled: Any = None) -> bool:
    return store.commit(
        cast('Any', 'key'),
        cast('Any', MagicMock()),
        expected_epoch=epoch,
        is_enabled=is_enabled,
    )


def test_store_commit_calls_is_enabled_outside_lock() -> None:
    store = AgyConversationStore()
    finished = threading.Event()
    observed: list[bool] = []

    def other() -> None:
        store.size()
        store.clear()
        finished.set()

    def is_enabled() -> bool:
        threading.Thread(target=other, daemon=True).start()
        observed.append(finished.wait(1.0))
        return True

    _commit(store, store.epoch, is_enabled)
    assert observed == [True]
    assert store.size() == 0


def test_store_rejects_stale_epoch_commit() -> None:
    store = AgyConversationStore()
    stale = store.epoch
    store.clear()
    assert _commit(store, stale) is False
    assert store.size() == 0
    assert _commit(store, store.epoch) is True
    assert store.size() == 1


def test_sync_enabled_skips_config_sha_when_flag_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({_FLAG: False}), encoding='utf-8')
    monkeypatch.delenv(_FLAG, raising=False)
    monkeypatch.setenv(_CONFIG_ENV, str(path))
    boom = MagicMock(side_effect=AssertionError('sha must not be read'))
    monkeypatch.setattr('adapters.agy_turn_resume.agy_resume_config_sha256', boom)
    sentinel = object()
    execute = MagicMock(return_value=sentinel)
    request = ResumeRequest(
        ctx=cast('Any', SimpleNamespace(model='m', conversation_id='')),
        prompt='hello',
        cwd=cast('Any', str(tmp_path)),
        is_zero_canon=False,
    )
    resume = AgyTurnResume()
    assert resume.run(request, cast('Any', execute)) is sentinel
    execute.assert_called_once()
    boom.assert_not_called()


def _assert_spawn_refused(resume: AgyTurnResume) -> None:
    spawn = MagicMock()
    with pytest.raises(BackendUnavailable):
        resume.run_spawn(cast('Any', spawn), cast('Any', MagicMock()))
    spawn.assert_not_called()


def test_run_spawn_after_close_refuses_spawn() -> None:
    resume = AgyTurnResume()
    resume.close()
    _assert_spawn_refused(resume)


def test_begin_drain_blocks_replay_but_not_primary_spawn(tmp_path: Path) -> None:
    # oracle_change F-001 / RW-001: begin_drain() means 'draining', not 'closed'.
    # A replay is refused; the first spawn of an admitted turn must still run.
    resume = AgyTurnResume()
    state = AgyAdapterState('ns-test', tmp_path)
    runtime = AgyRuntime(state, cast('Any', MagicMock()), resume=resume)
    runtime.begin_drain()
    spawn = MagicMock()
    register = MagicMock()
    with pytest.raises(BackendUnavailable, match='agy_draining_or_overloaded'):
        resume.run_spawn(cast('Any', spawn), cast('Any', register), is_replay=True)
    spawn.assert_not_called()
    register.assert_not_called()
    resume.run_spawn(cast('Any', spawn), cast('Any', register), is_replay=False)
    spawn.assert_called_once()
    register.assert_called_once()
