'''Nested operations name (Fix A) and flat envelope lifting (Fix B).

Module paths, signatures and result shapes in the Bindings section were
inferred from the spec, not read from the source.
'''

from __future__ import annotations

import importlib
import json
import time
from collections.abc import Mapping
from typing import Any, Final, cast

import pytest

Schemas = dict[str, dict[str, object]]

# --- Bindings (adjust here only) ---------------------------------------------

_MODULES: Final = (
    'core.tool_envelope_normalizer',
    'core.tool_call_envelope',
    'core.tool_envelope_reconstruct',
)


def _load(symbol: str) -> Any:
    for module_name in _MODULES:
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name != module_name:
                raise
            continue
        if hasattr(module, symbol):
            return getattr(module, symbol)
    raise ImportError(f'{symbol} not found in {_MODULES}')


def _kind(member: str) -> object:
    return getattr(_load('EnvelopeKind'), member)


def _extract(raw: str, schemas: Schemas | None) -> Any:
    return _load('extract_tool_call_name_strict')(raw, tool_schemas=schemas)


def _allows(name: str, arguments: dict[str, object], schemas: Schemas | None) -> object:
    return _load('allows_operations_nested_name')(name, arguments, schemas)


def _reconstruct_raw(raw: str, schemas: Schemas | None) -> object:
    return _load('reconstruct_tool_call')(
        raw,
        schemas,
        enabled=True,
        json_repair_enabled=True,
        v2_enabled=False,
    )


def _args(value: object) -> dict[str, object]:
    if isinstance(value, str):
        value = json.loads(value)
    assert isinstance(value, Mapping), f'arguments is not an object: {value!r}'
    return dict(cast('Mapping[str, object]', value))


def _reconstructed(
    raw: str, schemas: Schemas | None
) -> tuple[str, dict[str, object]] | None:
    # Unknown shapes fail loudly so that rejection tests cannot pass vacuously.
    out = _reconstruct_raw(raw, schemas)
    if out is None:
        return None
    if isinstance(out, str):
        out = json.loads(out)
    if hasattr(out, 'outcome') and hasattr(out, 'call'):
        if getattr(out, 'outcome') != 'accept':
            return None
        out = getattr(out, 'call')
        if out is None:
            return None
    if isinstance(out, Mapping):
        data = cast('Mapping[str, object]', out)
        assert 'name' in data, f'unknown result shape: {data!r}'
        name, arguments = data.get('name'), data.get('arguments')
    else:
        assert hasattr(out, 'name') and hasattr(out, 'arguments'), repr(out)
        if getattr(out, 'kind', _kind('STANDARD')) != _kind('STANDARD'):
            return None
        name = cast('object', getattr(out, 'name'))
        arguments = cast('object', getattr(out, 'arguments'))
    if name is None:
        return None
    assert isinstance(name, str)
    return name, _args(arguments)


def _top_level(raw: str, schemas: Schemas) -> Mapping[str, object]:
    lifted = _load('lift_flat_envelope')(json.loads(raw), '', schemas)
    assert isinstance(lifted, Mapping), f'expected lifted mapping, got {lifted!r}'
    return cast('Mapping[str, object]', lifted)


# --- Schemas -----------------------------------------------------------------


def _branch(
    action: str, required: list[str], optional: tuple[str, ...] = ()
) -> dict[str, object]:
    properties: dict[str, object] = {'action': {'type': 'string', 'enum': [action]}}
    for field in (*required, *optional):
        kind = 'boolean' if field == 'replace_all' else 'string'
        properties[field] = {'type': kind}
    return {
        'type': 'object',
        'properties': properties,
        'required': ['action', *required],
        'additionalProperties': False,
    }


def _branches() -> list[dict[str, object]]:
    return [
        _branch(
            'patch',
            ['name', 'old_string', 'new_string'],
            ('file_path', 'replace_all'),
        ),
        _branch('patch', ['name', 'content']),
        _branch('create', ['name', 'content']),
        _branch('write_file', ['name', 'file_path', 'file_content']),
        _branch('remove_file', ['name', 'file_path']),
    ]


def _object(properties: dict[str, object], required: list[str]) -> dict[str, object]:
    return {
        'type': 'object',
        'properties': properties,
        'required': required,
        'additionalProperties': False,
    }


def _ops_tool(items: dict[str, object]) -> dict[str, object]:
    return _object({'operations': {'type': 'array', 'items': items}}, ['operations'])


def _schemas() -> Schemas:
    text: dict[str, object] = {'type': 'string'}
    return {
        'demo_ops': _ops_tool({'anyOf': _branches()}),
        'skill_manage': _ops_tool({'anyOf': _branches()}),
        'demo_oneof': _ops_tool({'oneOf': _branches()}),
        'read_demo': {'type': 'object', 'properties': {'path': text}},
        'read_file': _object({'path': text}, ['path']),
        'shell': _object({'command': text, 'cwd': text, 'workdir': text}, ['command']),
    }


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('BRIDGE_OPERATIONS_LEGACY_NAME_ENABLED', raising=False)
    monkeypatch.delenv('BRIDGE_TOOL_FLAT_LIFT_ENABLED', raising=False)


# --- Fix A -------------------------------------------------------------------

_PATCH: Final[dict[str, object]] = {
    'action': 'patch',
    'name': 'my-skill',
    'old_string': 'a',
    'new_string': 'b',
}


def _envelope(name: str, arguments: dict[str, object]) -> str:
    return json.dumps({'name': name, 'arguments': arguments})


def _assert_conflict(name: str, arguments: dict[str, object], schemas: Schemas | None) -> None:
    result = _extract(_envelope(name, arguments), schemas)
    assert result.kind == _kind('NAME_CONFLICT')


@pytest.mark.parametrize('tool', ['demo_ops', 'demo_oneof', 'skill_manage'])
def test_shape_a_accepted(tool: str) -> None:
    result = _extract(_envelope(tool, dict(_PATCH)), _schemas())
    assert result.kind == _kind('STANDARD')
    assert result.name == tool
    assert _args(result.arguments) == _PATCH
    assert _allows(tool, dict(_PATCH), _schemas()) is True


@pytest.mark.parametrize('tool', ['demo_ops', 'demo_oneof', 'skill_manage'])
def test_shape_b_sorted_keys_with_id_accepted(tool: str) -> None:
    arguments: dict[str, object] = {**_PATCH, 'file_path': 'references/x.md'}
    raw = json.dumps(
        {'name': tool, 'id': 'call_1', 'arguments': arguments}, sort_keys=True
    )
    result = _extract(raw, _schemas())
    assert result.kind == _kind('STANDARD')
    assert result.name == tool
    assert _args(result.arguments) == arguments


_BAD_ARGUMENTS: Final[list[tuple[str, dict[str, object]]]] = [
    ('registered_tool_name', {**_PATCH, 'name': 'shell'}),
    ('double_envelope', {'action': 'patch', 'name': 'x', 'arguments': {'y': 1}}),
    ('mixed_form', {'action': 'patch', 'name': 'x', 'operations': []}),
    ('undeclared', {**_PATCH, 'evil': 1}),
    ('wrong_type', {**_PATCH, 'old_string': 1}),
    ('missing_required', {'action': 'patch', 'name': 'x', 'old_string': 'a'}),
    ('parent_path', {**_PATCH, 'name': '../x'}),
    ('absolute_path', {**_PATCH, 'name': '/etc/passwd'}),
    ('backslash_path', {**_PATCH, 'name': 'a\\b'}),
    ('tag_name', {**_PATCH, 'name': '<tool>'}),
]


@pytest.mark.parametrize(
    'arguments',
    [case[1] for case in _BAD_ARGUMENTS],
    ids=[case[0] for case in _BAD_ARGUMENTS],
)
def test_bad_nested_name_rejected(arguments: dict[str, object]) -> None:
    _assert_conflict('demo_ops', arguments, _schemas())
    assert _allows('demo_ops', arguments, _schemas()) is False


def test_missing_schemas_rejected() -> None:
    _assert_conflict('demo_ops', dict(_PATCH), None)
    assert _allows('demo_ops', dict(_PATCH), None) is False


def test_oneof_matching_two_branches_rejected() -> None:
    schemas = _schemas()
    branch = _branches()[0]
    schemas['demo_oneof'] = _ops_tool({'oneOf': [branch, branch]})
    _assert_conflict('demo_oneof', dict(_PATCH), schemas)


def test_anyof_and_oneof_together_rejected() -> None:
    schemas = _schemas()
    schemas['demo_ops'] = _ops_tool({'anyOf': _branches(), 'oneOf': _branches()})
    _assert_conflict('demo_ops', dict(_PATCH), schemas)


@pytest.mark.parametrize('level', ['branch', 'property'])
def test_unsupported_keyword_rejected(level: str) -> None:
    branches = _branches()
    if level == 'branch':
        branches[0]['pattern'] = '^.*$'
    else:
        properties = cast('dict[str, object]', branches[0]['properties'])
        properties['old_string'] = {'type': 'string', 'pattern': '^.*$'}
    schemas = _schemas()
    schemas['demo_ops'] = _ops_tool({'anyOf': branches})
    _assert_conflict('demo_ops', dict(_PATCH), schemas)


def test_operations_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _envelope('demo_ops', dict(_PATCH))
    assert _extract(raw, _schemas()).kind == _kind('STANDARD')
    monkeypatch.setenv('BRIDGE_OPERATIONS_LEGACY_NAME_ENABLED', '0')
    assert _extract(raw, _schemas()).kind == _kind('NAME_CONFLICT')


def test_tool_without_operations_rejects_nested_name() -> None:
    _assert_conflict('read_demo', {'path': 'a', 'name': 'other'}, _schemas())


# --- Fix B -------------------------------------------------------------------

_FLAT_OK: Final[list[tuple[str, str, dict[str, object]]]] = [
    (
        '{"name":"read_file","path":"/tmp/foo.py"}',
        'read_file',
        {'path': '/tmp/foo.py'},
    ),
    (
        '{"name": "read_file", "path": "/tmp/foo/bar.py"}}',
        'read_file',
        {'path': '/tmp/foo/bar.py'},
    ),
    (
        '{"name": "shell", "command": "echo hello", "cwd": "/tmp"}}',
        'shell',
        {'command': 'echo hello', 'cwd': '/tmp'},
    ),
    (
        '{"name": "shell", "command": "echo hello", "cwd": "/tmp", "workdir": "/tmp"}}',
        'shell',
        {'command': 'echo hello', 'cwd': '/tmp', 'workdir': '/tmp'},
    ),
]


@pytest.mark.parametrize(('raw', 'name', 'arguments'), _FLAT_OK)
def test_flat_lift_accepted(raw: str, name: str, arguments: dict[str, object]) -> None:
    result = _extract(raw, _schemas())
    assert result.kind == _kind('STANDARD')
    assert result.reason == 'flat_lift'
    assert result.name == name
    assert _args(result.arguments) == arguments
    assert _reconstructed(raw, _schemas()) == (name, arguments)


def test_flat_lift_keeps_id_at_top_level() -> None:
    raw = '{"name":"read_file","id":"c1","path":"a"}'
    result = _extract(raw, _schemas())
    assert result.kind == _kind('STANDARD')
    assert _args(result.arguments) == {'path': 'a'}
    assert _reconstructed(raw, _schemas()) == ('read_file', {'path': 'a'})
    assert _top_level(raw, _schemas())['id'] == 'c1'


_FLAT_BAD: Final[list[tuple[str, str, str | None]]] = [
    ('two_extra_braces', '{"name": "read_file", "path": "/tmp/a"}}}', None),
    ('prose', '{"name": "read_file", "path": "/tmp/a"} trailing', None),
    ('close_tag', '{"name": "read_file", "path": "/tmp/a"}</tool>', None),
    ('open_tag', '{"name": "read_file", "path": "/tmp/a"}}<tool_call>', None),
    ('slash_tag', '{"name": "read_file", "path": "/tmp/a"}}\\<tool_call>', None),
    ('duplicate', '{"name":"read_file","path":"a","name":"shell"}}', 'duplicate_key'),
    ('nan', '{"name":"shell","command":"x","timeout":NaN}}', 'non_finite_number'),
    ('path_as_name', '{"name":"/tmp/a","path":"b"}}', None),
    ('undeclared', '{"name":"read_file","path":"a","evil":1}}', None),
    ('missing_required', '{"name":"shell","cwd":"/tmp"}}', None),
    ('bad_arguments', '{"name":"read_file","arguments":"bad"}', 'arguments_not_object'),
    ('no_name', '{"path":"a.txt"}', 'arguments_not_object'),
]


@pytest.mark.parametrize(
    ('raw', 'reason'),
    [(case[1], case[2]) for case in _FLAT_BAD],
    ids=[case[0] for case in _FLAT_BAD],
)
def test_flat_lift_rejected(raw: str, reason: str | None) -> None:
    result = _extract(raw, _schemas())
    assert result.kind != _kind('STANDARD')
    if reason is not None:
        assert result.reason == reason
    assert _reconstructed(raw, _schemas()) is None


@pytest.mark.parametrize('raw', [case[0] for case in _FLAT_OK])
def test_flat_lift_without_schemas_rejected(raw: str) -> None:
    assert _extract(raw, None).kind != _kind('STANDARD')
    assert _reconstructed(raw, None) is None


@pytest.mark.parametrize('raw', [case[0] for case in _FLAT_OK])
def test_flat_lift_kill_switch(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('BRIDGE_TOOL_FLAT_LIFT_ENABLED', '0')
    assert _extract(raw, _schemas()).kind != _kind('STANDARD')
    assert _reconstructed(raw, _schemas()) is None


# --- Performance guard -------------------------------------------------------


def _timings(size: int, iterations: int) -> list[float]:
    raw = json.dumps({'name': 'read_file', 'path': 'a' * size})
    schemas = _schemas()
    assert _extract(raw, schemas).reason == 'flat_lift'
    samples: list[float] = []
    for _ in range(iterations):
        start = time.perf_counter()
        result = _extract(raw, schemas)
        samples.append(time.perf_counter() - start)
        assert result.kind == _kind('STANDARD')
    return sorted(samples)


def test_flat_lift_16k_p99() -> None:
    samples = _timings(16 * 1024, 200)
    assert samples[int(len(samples) * 0.99) - 1] < 0.02


def test_flat_lift_2m_max() -> None:
    assert _timings(2 * 1024 * 1024, 5)[-1] < 0.25
