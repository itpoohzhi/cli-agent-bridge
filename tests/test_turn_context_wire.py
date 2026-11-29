import math
from pathlib import Path

import pytest

from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.protocol_driver import StreamJsonDriver
from core.stdio_resident.turn_context_wire import sanitize_turn_context


@pytest.mark.parametrize('value', [None, True, False, 0, 42, 1.5, 'ok'])
def test_json_primitives_are_preserved(value):
    assert sanitize_turn_context({'session_id': value}) == {'session_id': value}


@pytest.mark.parametrize(
    'value', [math.nan, math.inf, -math.inf, object(), Path('file'), lambda: None]
)
def test_non_json_values_are_rejected(value):
    assert sanitize_turn_context({'session_id': value}) == {}


def test_nested_dict_is_cleaned_or_rejected():
    assert sanitize_turn_context({'session_id': {'nested': {'ok': 1}}}) == {
        'session_id': {'nested': {'ok': 1}}
    }
    assert sanitize_turn_context({'session_id': {'nested': object()}}) == {}
    assert sanitize_turn_context({'session_id': {'nested': math.nan}}) == {}
    assert sanitize_turn_context({'session_id': {'nested': {1: 'x'}}}) == {}


def test_nested_sequences_are_cleaned_or_rejected():
    assert sanitize_turn_context({'session_id': (1, 'x', None)}) == {
        'session_id': [1, 'x', None]
    }
    assert sanitize_turn_context({'session_id': [1, object()]}) == {}


def _nested_dict(depth):
    value = {}
    for _ in range(depth):
        value = {'child': value}
    return value


def test_depth_limit():
    accepted = _nested_dict(16)
    assert sanitize_turn_context({'session_id': accepted}) == {
        'session_id': accepted
    }
    assert sanitize_turn_context({'session_id': _nested_dict(17)}) == {}


def test_cycles_are_rejected_but_shared_values_are_allowed():
    cyclic_list = []
    cyclic_list.append(cyclic_list)
    cyclic_dict = {}
    cyclic_dict['self'] = cyclic_dict
    shared = {'k': 1}
    assert sanitize_turn_context({'session_id': cyclic_list}) == {}
    assert sanitize_turn_context({'session_id': cyclic_dict}) == {}
    assert sanitize_turn_context({'session_id': [shared, shared]}) == {
        'session_id': [{'k': 1}, {'k': 1}]
    }


def test_key_and_input_policy():
    context = {'session_id': 1, 'extra': 2, '_private': 3, 1: 4}
    assert sanitize_turn_context(
        context, allowed_keys={'session_id', 'extra', '_private', 1}
    ) == {'session_id': 1, 'extra': 2}
    assert sanitize_turn_context(
        {'extra': 2}, allowed_keys={'extra'}, reserved_keys={'extra'}
    ) == {}
    assert sanitize_turn_context(None) == {}
    assert sanitize_turn_context({}) == {}
    assert sanitize_turn_context([]) == {}


@pytest.mark.parametrize('driver_cls', [ClaudeStreamJsonDriver, StreamJsonDriver])
def test_driver_encode_turn_keeps_unicode(driver_cls):
    encoded = driver_cls().encode_turn('Привет', {'session_id': 'Привет'})
    assert 'Привет'.encode('utf-8') in encoded


def test_stream_json_driver_raw_line_keeps_unicode():
    raw_encoded = StreamJsonDriver().encode_turn('x', {'raw_line': {'message': 'Привет'}})
    assert 'Привет'.encode('utf-8') in raw_encoded
