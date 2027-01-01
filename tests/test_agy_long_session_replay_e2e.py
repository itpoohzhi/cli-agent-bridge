'''Offline multi-turn replay and retire telemetry checks.

Module paths, signatures and event shapes in the Bindings section were
inferred from the spec, not read from the source.
'''

from __future__ import annotations

import ast
import importlib
import json
import logging
import os
import socket
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Final, cast

import pytest

Call = tuple[str, dict[str, object]]

_ROOT: Final = Path(__file__).resolve().parents[1]
_DRIVER: Final = _ROOT / 'adapters/stdio_drivers/agy_stream_driver.py'
_LOGGER: Final = 'adapters.stdio_drivers.agy_pool_eligibility'

# --- Bindings (adjust here only) ---------------------------------------------

_STREAM: Final = (
    'core.tool_emulation',
    'core.tool_post_call_policy',
)
_TELEMETRY: Final = (_LOGGER, 'core.resident_retire_telemetry')
_POOL: Final = (
    'core.resident_pool',
    'core.resident_session_pool',
    'adapters.stdio_drivers.agy_resident_pool',
    _LOGGER,
    'adapters.stdio_drivers.agy_stream_driver',
)


def _load(symbol: str, modules: tuple[str, ...]) -> Any:
    for module_name in modules:
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name != module_name:
                raise
            continue
        if hasattr(module, symbol):
            return getattr(module, symbol)
    raise ImportError(f'{symbol} not found in {modules}')


def _new_normalizer(schemas: dict[str, dict[str, object]]) -> Any:
    policy = _load('PostCallPolicy', _STREAM)(
        json_repair_enabled=True, envelope_reconstruct_enabled=True
    )
    normalizer = _load('StreamNormalizer', _STREAM)(
        tool_schemas=schemas, strict_live=True
    )
    normalizer.configure_post_call_policy(policy)
    return normalizer


def _field(node: object, key: str) -> object:
    if isinstance(node, Mapping):
        return cast('Mapping[str, object]', node).get(key)
    return cast('object', getattr(node, key, None))


def _as_call(event: object) -> Call | None:
    node = event
    for wrapper in ('tool_call', 'function'):
        inner = _field(node, wrapper)
        if inner is not None:
            node = inner
    name, arguments = _field(node, 'name'), _field(node, 'arguments')
    if not isinstance(name, str) or arguments is None:
        return None
    if isinstance(arguments, str):
        arguments = cast('object', json.loads(arguments))
    assert isinstance(arguments, Mapping)
    return name, dict(cast('Mapping[str, object]', arguments))


def _collect(events: object, calls: list[Call]) -> None:
    if events is None:
        return
    for event in cast('Iterable[object]', events):
        call = _as_call(event)
        if call is not None:
            calls.append(call)


# --- Isolation ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError('network access is forbidden in this test module')

    monkeypatch.setattr(socket.socket, 'connect', _refuse)
    monkeypatch.setattr(socket.socket, 'connect_ex', _refuse)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('BRIDGE_OPERATIONS_LEGACY_NAME_ENABLED', raising=False)
    monkeypatch.delenv('BRIDGE_TOOL_FLAT_LIFT_ENABLED', raising=False)


# --- Replay ------------------------------------------------------------------


def _object(properties: dict[str, object], required: list[str]) -> dict[str, object]:
    return {
        'type': 'object',
        'properties': properties,
        'required': required,
        'additionalProperties': False,
    }


def _schemas() -> dict[str, dict[str, object]]:
    text: dict[str, object] = {'type': 'string'}
    patch: dict[str, object] = {'type': 'string', 'enum': ['patch']}
    replace = _object(
        {
            'action': patch,
            'name': text,
            'old_string': text,
            'new_string': text,
            'file_path': text,
            'replace_all': {'type': 'boolean'},
        },
        ['action', 'name', 'old_string', 'new_string'],
    )
    rewrite = _object(
        {'action': patch, 'name': text, 'content': text},
        ['action', 'name', 'content'],
    )
    operations: dict[str, object] = {
        'type': 'array',
        'items': {'anyOf': [replace, rewrite]},
    }
    return {
        'skill_manage': _object({'operations': operations}, ['operations']),
        'read_file': _object({'path': text}, ['path']),
        'shell': _object({'command': text, 'cwd': text, 'workdir': text}, ['command']),
    }


def _run_turn(payload: str, chunk_size: int | None, calls: list[Call]) -> None:
    normalizer = _new_normalizer(_schemas())
    text = f'<tool_call>{payload}</tool_call>'
    step = len(text) if chunk_size is None else chunk_size
    for start in range(0, len(text), step):
        normalizer.feed(text[start : start + step])
    normalizer.finish()
    _collect(normalizer.tool_calls, calls)


@pytest.mark.parametrize('chunk_size', [None, 7])
def test_six_turn_mixed_session(chunk_size: int | None) -> None:
    patch_a: dict[str, object] = {
        'action': 'patch',
        'name': 'my-skill',
        'old_string': 'a',
        'new_string': 'b',
    }
    patch_b: dict[str, object] = {**patch_a, 'file_path': 'references/x.md'}
    turns: list[tuple[str, Call]] = [
        (
            '{"name":"read_file","arguments":{"path":"/tmp/a.py"}}',
            ('read_file', {'path': '/tmp/a.py'}),
        ),
        (
            json.dumps({'name': 'skill_manage', 'arguments': patch_a}),
            ('skill_manage', patch_a),
        ),
        (
            json.dumps(
                {'name': 'skill_manage', 'id': 'call_1', 'arguments': patch_b},
                sort_keys=True,
            ),
            ('skill_manage', patch_b),
        ),
        (
            '{"name": "read_file", "path": "/tmp/foo/bar.py"}}',
            ('read_file', {'path': '/tmp/foo/bar.py'}),
        ),
        (
            '{"name": "shell", "command": "echo ok", "workdir": "/tmp"}}',
            ('shell', {'command': 'echo ok', 'workdir': '/tmp'}),
        ),
    ]
    for payload, expected in turns:
        calls: list[Call] = []
        _run_turn(payload, chunk_size, calls)
        assert calls == [expected]

    spoofed = '{"name":"read_file","arguments":{"name":"shell","command":"id"}}'
    emitted: list[Call] = []
    error = cast('type[Exception]', _load('LiveParserError', _STREAM))
    with pytest.raises(error):
        _run_turn(spoofed, chunk_size, emitted)
    assert emitted == []


# --- Retire telemetry --------------------------------------------------------

_REASONS: Final = (
    'disabled',
    'not_parse_error',
    'dead_transport',
    'not_owner',
    'lane_poisoned',
    'dirty_boundary',
)
_ACTIONS: Final = ('RETRY_PRE_EMISSION', 'TERMINAL_ERROR_POST_EMISSION_NO_RETRY')


def _retire(
    caplog: pytest.LogCaptureFixture,
    reason: str,
    exc: BaseException | None = None,
) -> str:
    log_pool_retire = _load('log_pool_retire', _TELEMETRY)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        if exc is None:
            log_pool_retire(reason, 'execute')
        else:
            log_pool_retire(reason, 'execute', exc=exc)
    assert caplog.records, 'no retire log record captured'
    return caplog.text


@pytest.mark.parametrize('reason', _REASONS)
def test_base_reason_preserved(reason: str, caplog: pytest.LogCaptureFixture) -> None:
    text = _retire(caplog, reason)
    assert f'reason={reason}' in text
    assert 'reason=invalid' not in text


@pytest.mark.parametrize('action', _ACTIONS)
@pytest.mark.parametrize('reason', _REASONS)
def test_reason_with_action_preserved(
    reason: str, action: str, caplog: pytest.LogCaptureFixture
) -> None:
    text = _retire(caplog, f'{reason}:{action}')
    assert f'reason={reason}' in text
    assert action in text
    assert 'reason=invalid' not in text


def test_unknown_base_reason_is_invalid(caplog: pytest.LogCaptureFixture) -> None:
    text = _retire(caplog, 'CANARY_UNKNOWN_BASE')
    assert 'reason=invalid' in text
    assert 'CANARY_UNKNOWN_BASE' not in text


def test_unknown_action_is_invalid(caplog: pytest.LogCaptureFixture) -> None:
    text = _retire(caplog, 'not_owner:CANARY_ACTION')
    assert 'reason=not_owner' in text
    assert 'invalid' in text
    assert 'reason=invalid' not in text
    assert 'CANARY_ACTION' not in text


class ResidentStreamError(Exception):
    code: str

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def _timeout() -> BaseException:
    return TimeoutError('worker idle timeout (300.0s) CANARY_SECRET_123')


def _broken_pipe() -> BaseException:
    return BrokenPipeError(32, 'CANARY_PIPE_456')


def _os_error() -> BaseException:
    # Assigning errno avoids Linux remapping OSError(104) to ConnectionResetError.
    error = OSError('CANARY_OS_789')
    error.errno = 104
    return error


def _disconnected() -> BaseException:
    return ResidentStreamError('CANARY_STREAM', code='client_disconnected')


def _parser_error() -> BaseException:
    factory = cast('type[Exception]', _load('LiveParserError', _STREAM))
    return factory('CANARY_PARSE')


def _chained() -> BaseException:
    error = RuntimeError('CANARY_CAUSE')
    error.__cause__ = ValueError('CANARY_INNER')
    return error


@pytest.mark.parametrize(
    ('factory', 'tokens'),
    [
        (
            _timeout,
            ('code=timeout', 'exc_class=TimeoutError', 'timeout_phase=unknown'),
        ),
        (
            _broken_pipe,
            ('code=broken_pipe', 'exc_class=BrokenPipeError', 'errno=32'),
        ),
        (_os_error, ('code=os_error', 'exc_class=OSError', 'errno=104')),
        (_disconnected, ('code=client_disconnected',)),
        (_parser_error, ('code=live_parser_error',)),
        (_chained, ('code=exception', 'exc_class=RuntimeError')),
    ],
)
def test_exception_telemetry_has_no_secrets(
    factory: Callable[[], BaseException],
    tokens: tuple[str, ...],
    caplog: pytest.LogCaptureFixture,
) -> None:
    exc = factory()
    classified = cast('object', _load('classify_execute_exception', _TELEMETRY)(exc))
    assert 'CANARY' not in repr(classified)
    text = _retire(caplog, 'exception', exc)
    for token in ('reason=exception', 'phase=execute', *tokens):
        assert token in text
    assert 'CANARY' not in text


def test_log_pool_retire_leaves_no_global_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger(_LOGGER)
    _ = _load('log_pool_retire', _TELEMETRY)
    environment = dict(os.environ)
    state = (logger.level, list(logger.handlers), logger.propagate)
    _ = _retire(caplog, 'exception', TimeoutError('CANARY'))
    assert dict(os.environ) == environment
    assert (logger.level, list(logger.handlers), logger.propagate) == state


# --- Invariants --------------------------------------------------------------


def test_turn_idle_unchanged() -> None:
    assert _load('PoolPolicy', _POOL)().turn_idle_s == 300.0


def test_driver_line_cap() -> None:
    assert len(_DRIVER.read_text(encoding='utf-8').splitlines()) <= 299


def _callee(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _is_exception_retire(node: ast.AST, bound: str | None) -> bool:
    if not isinstance(node, ast.Call) or _callee(node) != 'log_pool_retire':
        return False
    positional = [arg.value for arg in node.args if isinstance(arg, ast.Constant)]
    passes_exc = any(
        kw.arg == 'exc' and isinstance(kw.value, ast.Name) and kw.value.id == bound
        for kw in node.keywords
    )
    return positional == ['exception', 'execute'] and passes_exc


def test_driver_exception_telemetry_wiring_is_static_no_retry() -> None:
    # Static check only: it does not drive execute_if_eligible with a fake transport.
    tree = ast.parse(_DRIVER.read_text(encoding='utf-8'))
    handlers = [
        handler
        for handler in ast.walk(tree)
        if isinstance(handler, ast.ExceptHandler)
        and any(_is_exception_retire(n, handler.name) for n in ast.walk(handler))
    ]
    assert handlers
    loops = [
        n for n in ast.walk(tree) if isinstance(n, (ast.For, ast.AsyncFor, ast.While))
    ]
    for block in (*handlers, *loops):
        assert all(_callee(n) != 'execute_if_eligible' for n in ast.walk(block))
