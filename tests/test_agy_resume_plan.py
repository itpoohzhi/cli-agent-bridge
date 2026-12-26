from __future__ import annotations

from dataclasses import replace

import pytest

from core.agy_resume_plan import (
    MAX_ECHO_CHARS,
    DeltaDecision,
    TurnShape,
    build_echo,
    make_checkpoint,
    select_delta,
    shape_fingerprint,
)

_SCHEMA: list[dict[str, object]] = [
    {'name': 'read_file', 'parameters': {'type': 'object', 'required': ['path']}}
]
_CHANGED_SCHEMA: list[dict[str, object]] = [
    {'name': 'read_file', 'parameters': {'type': 'object', 'required': ['path', 'limit']}}
]
_SHAPE = TurnShape(
    model='model-a',
    effort='high',
    cwd='/work/a',
    emulate_tools=True,
    tools=(_SCHEMA, 'auto'),
)
_PREFIX = 'System: rules\nUser: step one of the plan\nAssistant: noted\nUser: read the config\n'
_ANSWER = 'I will inspect it now.'
_NAMES = ('read_file', 'write_file')
_CALL_READ = '<tool_call>{"id":"c1","name":"read_file","arguments":{"path":"a"}}</tool_call>'
_CALL_WRITE = '<tool_call>{"id":"c2","name":"write_file","arguments":{"path":"b"}}</tool_call>'
_CALLS = f'{_CALL_READ}\n{_CALL_WRITE}'
_SUFFIX = f'\n\n[assistant]\n{_ANSWER}\n{_CALLS}\n\n[user]\ncontinue'


def _decide(prompt: str) -> DeltaDecision:
    fingerprint = shape_fingerprint(_SHAPE)
    checkpoint = make_checkpoint(_PREFIX, fingerprint, build_echo(_ANSWER, _NAMES))
    return select_delta(prompt, fingerprint, checkpoint)


def test_append_only_history_resumes_with_exact_suffix() -> None:
    decision = _decide(_PREFIX + _SUFFIX)

    assert decision.reason == 'resumed'
    assert decision.delta == _SUFFIX


def test_checkpoint_length_marks_the_cut_point() -> None:
    checkpoint = make_checkpoint(_PREFIX, shape_fingerprint(_SHAPE), ())

    assert checkpoint.length == len(_PREFIX)


@pytest.mark.parametrize(
    'prefix',
    [
        'X' + _PREFIX[1:],
        _PREFIX.replace('step one', 'step two'),
        _PREFIX[:-2] + 'G\n',
        'Preamble\n' + _PREFIX,
    ],
    ids=['beginning', 'middle', 'before_cut', 'inserted'],
)
def test_rewritten_prefix_is_rejected(prefix: str) -> None:
    assert prefix != _PREFIX

    decision = _decide(prefix + _SUFFIX)

    assert decision.reason == 'prompt_rewritten'
    assert decision.delta == ''


@pytest.mark.parametrize('prompt', ['', _PREFIX[:10], _PREFIX[:-1]])
def test_prompt_shorter_than_checkpoint_is_rewritten(prompt: str) -> None:
    decision = _decide(prompt)

    assert decision.reason == 'prompt_rewritten'
    assert decision.delta == ''


@pytest.mark.parametrize('tail', ['', ' ', '\n\n', '  \n\t\r\n'])
def test_repeat_or_whitespace_only_tail_is_empty_delta(tail: str) -> None:
    decision = _decide(_PREFIX + tail)

    assert decision.reason == 'empty_delta'
    assert decision.delta == ''


@pytest.mark.parametrize(
    'suffix',
    [
        '\n\n[user]\ncontinue',
        f'\n\n[assistant]\nI will not inspect it.\n{_CALLS}\n\n[user]\ncontinue',
        f'\n\n[assistant]\n{_ANSWER}\n{_CALL_WRITE}\n{_CALL_READ}\n\n[user]\ncontinue',
        f'\n\n[assistant]\n{_ANSWER}\n{_CALL_READ}\n\n[user]\ncontinue',
        f'\n\n[assistant]\n{_CALLS}\n{_ANSWER}\n\n[user]\ncontinue',
        f'\n\n[user]\n{_ANSWER}\n{_CALLS}',
        f'\n\n[assistant]\n{_ANSWER}\n{_CALLS}\n{_CALL_READ}\n\n[user]\ncontinue',
    ],
    ids=['removed', 'changed', 'reordered_tools', 'missing_tool', 'text_after_tools', 'moved_to_user', 'extra_tool'],
)
def test_missing_or_altered_echo_is_rejected(suffix: str) -> None:
    decision = _decide(_PREFIX + suffix)

    assert decision.reason == 'echo_mismatch'
    assert decision.delta == ''


def test_equal_shapes_share_a_fingerprint() -> None:
    assert shape_fingerprint(_SHAPE) == shape_fingerprint(replace(_SHAPE))


@pytest.mark.parametrize(
    'changed',
    [
        replace(_SHAPE, model='model-b'),
        replace(_SHAPE, effort='low'),
        replace(_SHAPE, cwd='/work/b'),
        replace(_SHAPE, emulate_tools=False),
        replace(_SHAPE, tools=(_CHANGED_SCHEMA, 'auto')),
        replace(_SHAPE, tools=(_SCHEMA, 'required')),
    ],
    ids=['model', 'effort', 'cwd', 'emulate_tools', 'tool_schemas', 'tool_choice'],
)
def test_each_shape_field_invalidates_the_checkpoint(changed: TurnShape) -> None:
    old = shape_fingerprint(_SHAPE)
    new = shape_fingerprint(changed)
    checkpoint = make_checkpoint(_PREFIX, old, build_echo(_ANSWER, _NAMES))

    decision = select_delta(_PREFIX + _SUFFIX, new, checkpoint)

    assert new != old
    assert decision.reason == 'prompt_rewritten'
    assert decision.delta == ''


def test_build_echo_strips_text_and_keeps_tool_order() -> None:
    echo = build_echo('  \n answer \t\n', ('zeta', '', 'alpha', 'zeta'))

    assert echo == ('text:answer', 'name:zeta', 'name:alpha', 'name:zeta')


@pytest.mark.parametrize('text', ['', '   \n\t '])
def test_build_echo_without_text_or_names_is_empty(text: str) -> None:
    assert build_echo(text, ()) == ()
    assert build_echo(text, ('',)) == ()
    assert build_echo(text, ('read_file',)) == ('name:read_file',)


def test_build_echo_includes_text_at_the_size_limit() -> None:
    text = 'x' * MAX_ECHO_CHARS

    assert MAX_ECHO_CHARS == 32_768
    assert build_echo(text, ()) == ('text:' + text,)
    assert build_echo(f'  {text}\n', ()) == ('text:' + text,)


# oracle_change F-019: oversized text invalidates the whole echo, tool names included.
def test_build_echo_rejects_oversized_text_even_with_tools() -> None:
    text = 'x' * (MAX_ECHO_CHARS + 1)

    assert build_echo(text, ()) == ()
    assert build_echo(text, _NAMES) == ()
