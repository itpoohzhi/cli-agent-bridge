from __future__ import annotations

import importlib
import inspect
import json
import re
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from adapters.agy_resume_guard import (
    ResumeCidMismatch,
    ResumeLineGuard,
    extract_conversation_id,
)

_ROOT = Path(__file__).resolve().parents[1]
_SKIPPED_DIRS = frozenset({'tests', 'venv', 'node_modules', 'site-packages', 'build', 'dist'})


def _line(**payload: object) -> str:
    return json.dumps(payload)


def _cid_line(cid: object) -> str:
    return _line(event='step_update', conversation_id=cid)


def _result_line(cid: object) -> str:
    body = {'conversation_id': cid, 'response': 'ok'}
    return _line(type='result', event='result', result=body)


def _text_line(text: str) -> str:
    update = {'step_type': 'agent_response', 'text_delta': text}
    return _line(event='step_update', step_update=update)


_TEXT = _text_line('hi')
_MORE = _text_line('there')


def _logged(lines: Sequence[str], log: list[str]) -> Iterator[str]:
    for line in lines:
        log.append(line)
        yield line


def _trapped(*lines: str) -> Iterator[str]:
    yield from lines
    raise AssertionError('pulled_past_terminal')


def _find_class(name: str) -> type:
    # Locates an existing product class without hard-coding its module path.
    pattern = re.compile(rf'^class {name}\b', re.MULTILINE)
    for path in sorted(_ROOT.rglob('*.py')):
        parts = path.relative_to(_ROOT).with_suffix('').parts
        if any(p.startswith('.') or p in _SKIPPED_DIRS for p in parts):
            continue
        if pattern.search(path.read_text(encoding='utf-8', errors='ignore')):
            found = getattr(importlib.import_module('.'.join(parts)), name)
            assert isinstance(found, type)
            return found
    raise AssertionError(f'class {name} not found')


def _driver_is_terminal(line: str) -> bool:
    driver = _find_class('AgyStreamJsonDriver')
    raw = inspect.getattr_static(driver, 'is_terminal')
    unbound = isinstance(raw, (staticmethod, classmethod))
    target: object = driver if unbound else object.__new__(driver)
    return bool(getattr(target, 'is_terminal')(line, None))


@pytest.mark.parametrize(
    'line',
    [
        _line(type='result', event='result', result={'conversation_id': 'c-1'}),
        _line(conversation_id='c-1'),
        _line(event='step_update', conversation_id='c-1'),
    ],
)
def test_extract_conversation_id_reads_supported_formats(line: str) -> None:
    assert extract_conversation_id(line) == 'c-1'


@pytest.mark.parametrize('cid', ['a', 'A_b-9', 'a' * 128])
def test_extract_conversation_id_accepts_valid_ids(cid: str) -> None:
    assert extract_conversation_id(_cid_line(cid)) == cid


@pytest.mark.parametrize(
    'cid',
    ['-exec', '_x', 'c 1', ' c-1', 'c-1 ', 'c-1\n', 'a/b', 'a' * 129, '', 5, None],
)
def test_extract_conversation_id_rejects_unsafe_ids(cid: object) -> None:
    assert extract_conversation_id(_cid_line(cid)) == ''
    assert extract_conversation_id(_result_line(cid)) == ''


@pytest.mark.parametrize('line', ['', 'not json', '{"conversation_id":', '[1]', '7', _TEXT])
def test_extract_conversation_id_ignores_unusable_lines(line: str) -> None:
    assert extract_conversation_id(line) == ''


def test_resume_with_cid_before_text_passes_lines_in_order() -> None:
    lines = [_cid_line('c-1'), _TEXT, _MORE]
    guard = ResumeLineGuard('c-1')

    assert list(guard.wrap(iter(lines))) == lines
    assert guard.cid == 'c-1'
    assert guard.tainted is False
    assert guard.ended_on_result is False


def test_resume_holds_text_until_cid_is_confirmed() -> None:
    lines = [_TEXT, _MORE, _cid_line('c-1'), _text_line('tail')]
    log: list[str] = []
    wrapped = ResumeLineGuard('c-1').wrap(_logged(lines, log))

    assert next(wrapped) == _TEXT
    assert log == lines[:3]
    assert [next(wrapped), next(wrapped)] == lines[1:3]
    assert log == lines[:3]
    assert list(wrapped) == lines[3:]


def test_resume_accepts_cid_present_only_in_result() -> None:
    lines = [_TEXT, _MORE, _result_line('c-1')]
    guard = ResumeLineGuard('c-1')

    assert list(guard.wrap(iter(lines))) == lines
    assert guard.cid == 'c-1'
    assert guard.ended_on_result is True


@pytest.mark.parametrize('foreign', [_cid_line('c-2'), _result_line('c-2')])
def test_resume_foreign_cid_fails_without_releasing_text(foreign: str) -> None:
    seen: list[str] = []

    with pytest.raises(ResumeCidMismatch):
        for line in ResumeLineGuard('c-1').wrap(_trapped(_TEXT, foreign)):
            seen.append(line)

    assert seen == []


@pytest.mark.parametrize(
    'lines',
    [[], [_TEXT, _MORE], [_TEXT, _cid_line('-exec')]],
    ids=['empty', 'text_only', 'invalid_cid'],
)
def test_resume_eof_without_cid_fails(lines: list[str]) -> None:
    seen: list[str] = []

    with pytest.raises(ResumeCidMismatch):
        for line in ResumeLineGuard('c-1').wrap(iter(lines)):
            seen.append(line)

    assert seen == []


@pytest.mark.parametrize(
    'terminal',
    [
        _line(type='result', event='result', result={'response': 'ACK'}),
        _line(type='result'),
        _line(event='result'),
        _result_line('-exec'),
    ],
)
def test_resume_terminal_without_cid_fails_immediately(terminal: str) -> None:
    seen: list[str] = []

    with pytest.raises(ResumeCidMismatch):
        for line in ResumeLineGuard('c-1').wrap(_trapped(_TEXT, terminal)):
            seen.append(line)

    assert seen == []


def test_new_conversation_streams_before_cid_and_detects_taint() -> None:
    lines = [_TEXT, _cid_line('c-1'), _cid_line('c-1'), _cid_line('c-2')]
    log: list[str] = []
    guard = ResumeLineGuard()
    wrapped = guard.wrap(_logged(lines, log))

    assert next(wrapped) == _TEXT
    assert log == [_TEXT]
    assert guard.cid == ''
    assert [next(wrapped), next(wrapped)] == lines[1:3]
    assert guard.cid == 'c-1'
    assert guard.tainted is False
    assert list(wrapped) == lines[3:]
    assert guard.tainted is True
    assert guard.cid == 'c-1'


@pytest.mark.parametrize('expected_cid', ['', 'c-1'])
def test_disabled_guard_returns_the_source_iterator(expected_cid: str) -> None:
    source = iter([_TEXT])

    assert ResumeLineGuard(expected_cid, enabled=False).wrap(source) is source


def test_intermediate_result_does_not_stick_as_ending() -> None:
    guard = ResumeLineGuard()
    wrapped = guard.wrap(iter([_result_line('c-1'), _TEXT]))

    assert guard.ended_on_result is False
    assert next(wrapped) == _result_line('c-1')
    assert guard.ended_on_result is True
    assert list(wrapped) == [_TEXT]
    assert guard.ended_on_result is False


@pytest.mark.parametrize(
    ('line', 'terminal'),
    [(_result_line('c-1'), True), (_TEXT, False)],
    ids=['result', 'step_update'],
)
def test_ended_on_result_matches_driver_terminal(line: str, terminal: bool) -> None:
    guard = ResumeLineGuard()

    assert list(guard.wrap(iter([line]))) == [line]
    assert _driver_is_terminal(line) is terminal
    assert guard.ended_on_result is terminal


def test_mismatch_is_a_backend_protocol_error() -> None:
    assert issubclass(ResumeCidMismatch, _find_class('BackendProtocolError'))
