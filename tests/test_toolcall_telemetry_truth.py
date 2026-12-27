"""Фактическая политика парсера и безопасная телеметрия служебных тегов."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from inspect import signature
from unittest.mock import patch

import pytest

from core.tool_block_parsing import format_malformed_tool_block_log
from core.tool_block_telemetry import (
    bind_tool_block_telemetry,
    current_tool_block_telemetry,
    format_malformed_telemetry_suffix,
    format_tool_tag_telemetry_suffix,
    override_tool_repair_telemetry,
)
from core.tool_emulation import LiveParserError, StreamNormalizer, ToolCallParser
from core.tool_post_call_policy import PostCallPolicy

_OPEN = '<tool_call>'
_CLOSE = '</tool_call>'
_TRAILING = '{"command":"ls"},"name":"bash"}'
_MISSING_INNER = '{"arguments":{"command":"ls","name":"bash"}'
_DUPLICATE = '{"name":"bash","arguments":{"command":"ls","command":"pwd"}}'
_SECRET = 'sk-proj-secret_value_123'
_PRIVATE = (
    '{"name":"bash","arguments":{"command":"ARG_CANARY sk-proj-secret_value_123",'
    '"headers":{"Authorization":"Bearer sk-proj-secret_value_123"}}}'
)
_V2_ENV = 'BRIDGE_TOOL_CONTRACT_V2_ENABLED'


@pytest.fixture(autouse=True)
def _telemetry_context(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(_V2_ENV, 'false')
    with bind_tool_block_telemetry(
        adapter='agy', model='gemini-helium', req_id='call-01',
        repair_enabled=True, head_sha='deadbeef',
    ):
        yield


def _warning(caplog: pytest.LogCaptureFixture, marker: str) -> str:
    messages = [record.getMessage() for record in caplog.records if marker in record.getMessage()]
    assert len(messages) == 1, messages
    return messages[0]


def _assert_context(message: str) -> None:
    assert 'adapter=agy' in message
    assert 'model=gemini-helium' in message
    assert 'req_id=call-01' in message
    assert 'head_sha=deadbeef' in message


class _Stream(StreamNormalizer):
    def drain_wire(self, wire: str, *, reject: bool) -> None:
        self._reject_tools = reject
        self.configure_post_call_policy(PostCallPolicy(
            json_repair_enabled=False, cutoff_enabled=False, tail_scan_enabled=False,
        ))
        self._buf = wire
        self._drain(final=True)


def _run_stream(
    wire: str, *, reject: bool = False, factory: Callable[..., _Stream] = _Stream,
) -> None:
    parameters = signature(factory).parameters
    switches = {'tools_enabled': not reject, 'parse_tools': not reject, 'reject_tools': reject}
    options = {key: value for key, value in switches.items() if key in parameters}
    stream = factory(strict_live=True, **options)
    stream.drain_wire(wire, reject=reject)


def _parser(repair: bool) -> ToolCallParser:
    parser = ToolCallParser(
        on_content=lambda _: None,
        on_tool_call=lambda _: pytest.fail('malformed block emitted a tool call'),
        strict_live=True,
    )
    parser.configure_json_repair(repair)
    return parser


def _reject_block(parser: ToolCallParser, body: str) -> None:
    with pytest.raises(LiveParserError, match='malformed tool_call block'):
        parser.flush_recovered_block(body, _OPEN, _CLOSE)


def test_override_tool_repair_telemetry_preserves_none_and_restores() -> None:
    with override_tool_repair_telemetry(None) as ctx:
        assert ctx.repair_enabled is True
        assert ctx.adapter == 'agy'
        assert ctx.model == 'gemini-helium'
        assert ctx.req_id == 'call-01'
        assert ctx.head_sha == 'deadbeef'
    assert current_tool_block_telemetry.get().repair_enabled is True

    with override_tool_repair_telemetry(False) as ctx:
        assert ctx.repair_enabled is False
        assert ctx.adapter == 'agy'
    assert current_tool_block_telemetry.get().repair_enabled is True


def test_stream_policy_overrides_hub_repair(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(LiveParserError, match='malformed tool_call block'):
        _run_stream(_OPEN + _TRAILING + _CLOSE)
    message = _warning(caplog, 'malformed tool_call block')
    _assert_context(message)
    assert 'repair=off' in message
    assert 'repair=on' not in message
    assert 'class=trailing_after_json' in message
    assert 'brace_bal=-1' in message


def test_repair_on_overrides_disabled_context(caplog: pytest.LogCaptureFixture) -> None:
    with bind_tool_block_telemetry(repair_enabled=False):
        _reject_block(_parser(True), _TRAILING)
    message = _warning(caplog, 'malformed tool_call block')
    assert 'repair=on' in message
    assert 'repair=off' not in message


def test_v2_disables_repair(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(_V2_ENV, 'true')
    _reject_block(_parser(True), _TRAILING)
    message = _warning(caplog, 'malformed tool_call block')
    assert 'repair=off' in message
    assert 'repair=on' not in message


@pytest.mark.parametrize(('enabled', 'expected'), [(True, 'on'), (False, 'off'), (None, '-')])
def test_malformed_formatters_keep_context_fallback(enabled: bool | None, expected: str) -> None:
    with bind_tool_block_telemetry(repair_enabled=enabled):
        suffix = format_malformed_telemetry_suffix(_TRAILING)
        message = format_malformed_tool_block_log(_TRAILING)
    assert f'repair={expected}' in suffix.split()
    assert f'repair={expected}' in message.split()


def test_tag_suffix_preserves_independent_flags_and_count() -> None:
    suffix = format_tool_tag_telemetry_suffix(
        repair_enabled=False, cutoff_enabled=True, tail_scan_enabled=False, calls_count=2,
    )
    assert suffix == (
        'adapter=agy model=gemini-helium req_id=call-01 repair=off '
        'cutoff=on tail_scan=off calls=2 head_sha=deadbeef'
    )


def test_tag_suffix_unknown_values() -> None:
    with bind_tool_block_telemetry(head_sha='deadbeef'):
        suffix = format_tool_tag_telemetry_suffix()
    assert 'repair=- cutoff=- tail_scan=- calls=- head_sha=deadbeef' in suffix


@pytest.mark.parametrize(
    ('wire', 'reject', 'marker'),
    [
        (_CLOSE, False, 'unexpected_service_tag'),
        (_CLOSE + ' ' + _OPEN + _PRIVATE + _CLOSE, False, 'unexpected_service_tag'),
        (_OPEN + _PRIVATE + _CLOSE, True, 'unexpected_service_tag'),
        (_OPEN + _PRIVATE, False, 'unclosed_tool_call'),
        ('<tool_cal', True, 'unresolved_tag_prefix'),
    ],
)
def test_tag_warnings_are_safe_and_policy_bound(
    wire: str, reject: bool, marker: str, caplog: pytest.LogCaptureFixture,
) -> None:
    with pytest.raises(LiveParserError):
        _run_stream(wire, reject=reject)
    message = _warning(caplog, marker)
    _assert_context(message)
    assert f'{marker} frag=' in message
    assert ' sha8=' in message
    assert 'repair=off cutoff=off tail_scan=off calls=0 head_sha=deadbeef' in message
    assert _SECRET not in message
    assert 'ARG_CANARY' not in message
    assert _PRIVATE not in message


@pytest.mark.parametrize('repair', [False, True])
@pytest.mark.parametrize('body', [_TRAILING, _MISSING_INNER, _DUPLICATE])
def test_ambiguous_blocks_fail_closed(body: str, repair: bool) -> None:
    _reject_block(_parser(repair), body)


def test_finish_clears_previous_effective_repair(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(_V2_ENV, 'true')
    parser = _parser(True)
    _reject_block(parser, _TRAILING)
    assert 'repair=off' in _warning(caplog, 'malformed tool_call block')
    caplog.clear()
    # Прямой путь без записи нового snapshot должен использовать настройку парсера.
    with patch.object(parser, '_resolve_active_calls', return_value=None):
        _reject_block(parser, _TRAILING)
    message = _warning(caplog, 'malformed tool_call block')
    assert 'repair=on' in message
    assert 'repair=off' not in message
