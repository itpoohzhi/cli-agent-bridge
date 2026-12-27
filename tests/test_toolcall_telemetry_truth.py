from __future__ import annotations

# Фактическая политика парсера и безопасная телеметрия служебных тегов.

from collections.abc import Callable, Iterator
from inspect import signature
from unittest.mock import patch

import pytest
from pytest import LogCaptureFixture

from core.tool_block_parsing import format_malformed_tool_block_log
from core.tool_block_telemetry import (
    bind_tool_block_telemetry,
    current_tool_block_telemetry,
    format_malformed_telemetry_suffix,
    format_tool_tag_telemetry_suffix,
    override_tool_repair_telemetry,
    resolve_head_sha,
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
        adapter='agy', model='gemini-helium', req_id='call-01', repair_enabled=True, head_sha='deadbeef',
    ):
        yield


def _warning(caplog: LogCaptureFixture, marker: str) -> str:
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
        policy = PostCallPolicy(json_repair_enabled=False, cutoff_enabled=False, tail_scan_enabled=False)
        self.configure_post_call_policy(policy)
        self._buf = wire
        self._drain(final=True)


def _stream_options(factory: Callable[..., StreamNormalizer], *, reject: bool) -> dict[str, bool]:
    parameters = signature(factory).parameters
    switches = {'tools_enabled': not reject, 'parse_tools': not reject, 'reject_tools': reject}
    return {key: value for key, value in switches.items() if key in parameters}


def _run_stream(wire: str, *, reject: bool = False, factory: Callable[..., _Stream] = _Stream) -> None:
    stream = factory(strict_live=True, **_stream_options(factory, reject=reject))
    stream.drain_wire(wire, reject=reject)


def _policy_stream(
    policy: PostCallPolicy, factory: Callable[..., StreamNormalizer] = StreamNormalizer,
) -> StreamNormalizer:
    stream = factory(strict_live=True, **_stream_options(factory, reject=False))
    stream.configure_post_call_policy(policy)
    return stream


def _parser(repair: bool) -> ToolCallParser:
    parser = ToolCallParser(on_content=lambda _: None, strict_live=True,
                            on_tool_call=lambda _: pytest.fail('malformed block emitted a tool call'))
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


def test_stream_policy_overrides_hub_repair(caplog: LogCaptureFixture) -> None:
    with pytest.raises(LiveParserError, match='malformed tool_call block'):
        _run_stream(_OPEN + _TRAILING + _CLOSE)
    message = _warning(caplog, 'malformed tool_call block')
    _assert_context(message)
    assert 'repair=off' in message
    assert 'repair=on' not in message
    assert 'class=trailing_after_json' in message
    assert 'brace_bal=-1' in message


def test_repair_on_overrides_disabled_context(caplog: LogCaptureFixture) -> None:
    with bind_tool_block_telemetry(repair_enabled=False):
        _reject_block(_parser(True), _TRAILING)
    message = _warning(caplog, 'malformed tool_call block')
    assert 'repair=on' in message
    assert 'repair=off' not in message


def test_v2_disables_repair(monkeypatch: pytest.MonkeyPatch, caplog: LogCaptureFixture) -> None:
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
    suffix = format_tool_tag_telemetry_suffix(repair_enabled=False, cutoff_enabled=True, tail_scan_enabled=False,
                                              calls_count=2)
    assert suffix == ('adapter=agy model=gemini-helium req_id=call-01 repair=off '
                      'cutoff=on tail_scan=off calls=2 head_sha=deadbeef')


def test_tag_suffix_unknown_values() -> None:
    with bind_tool_block_telemetry(head_sha='deadbeef'):
        suffix = format_tool_tag_telemetry_suffix()
    assert 'repair=- cutoff=- tail_scan=- calls=- head_sha=deadbeef' in suffix


@pytest.mark.parametrize(('wire', 'reject', 'marker'), [
    (_CLOSE, False, 'unexpected_service_tag'),
    (_CLOSE + ' ' + _OPEN + _PRIVATE + _CLOSE, False, 'unexpected_service_tag'),
    (_OPEN + _PRIVATE + _CLOSE, True, 'unexpected_service_tag'),
    (_OPEN + _PRIVATE, False, 'unclosed_tool_call'),
    ('<tool_cal', True, 'unresolved_tag_prefix'),
])
def test_tag_warnings_are_safe_and_policy_bound(wire: str, reject: bool, marker: str,
                                                caplog: LogCaptureFixture) -> None:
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


def test_finish_clears_previous_effective_repair(monkeypatch: pytest.MonkeyPatch, caplog: LogCaptureFixture) -> None:
    monkeypatch.setenv(_V2_ENV, 'true')
    parser = _parser(True)
    _reject_block(parser, _TRAILING)
    assert 'repair=off' in _warning(caplog, 'malformed tool_call block')
    caplog.clear()
    # Без новой отметки sentinel возвращает лог к настройке парсера.
    with patch.object(parser, '_resolve_active_calls', return_value=None):
        _reject_block(parser, _TRAILING)
    message = _warning(caplog, 'malformed tool_call block')
    assert 'repair=on' in message
    assert 'repair=off' not in message


def test_post_call_tail_tool_open_telemetry(caplog: LogCaptureFixture) -> None:
    policy = PostCallPolicy(json_repair_enabled=False, cutoff_enabled=True, tail_scan_enabled=False)
    stream = _policy_stream(policy)
    _ = stream.feed(_OPEN + '{"name":"bash","arguments":{"command":"echo ok"}}' + _CLOSE)
    with pytest.raises(LiveParserError, match='unexpected service tag'):
        _ = stream.feed(_CLOSE + _OPEN + _PRIVATE)
        _ = stream.finish()
    message = _warning(caplog, 'post_call_tail_tool_open frag=')
    assert 'cutoff=on tail_scan=off calls=1' in message
    assert all(secret not in message for secret in (_SECRET, 'ARG_CANARY', _PRIVATE))


def test_v2_disables_repair_in_tag_warnings(monkeypatch: pytest.MonkeyPatch, caplog: LogCaptureFixture) -> None:
    monkeypatch.setenv(_V2_ENV, 'true')
    policy = PostCallPolicy(json_repair_enabled=True, cutoff_enabled=False, tail_scan_enabled=False)
    stream = _policy_stream(policy)
    with pytest.raises(LiveParserError, match='unexpected service tag'):
        _ = stream.feed(_CLOSE)
        _ = stream.finish()
    message = _warning(caplog, 'unexpected_service_tag')
    assert 'repair=off' in message and 'repair=on' not in message


def test_custom_parse_blocks_reports_unknown_repair(caplog: LogCaptureFixture) -> None:
    parser = ToolCallParser(on_content=lambda _: None, on_tool_call=lambda _: pytest.fail('unexpected tool call'),
                            parse_blocks=lambda _: None, strict_live=True)
    parser.configure_json_repair(True)
    _reject_block(parser, _TRAILING)
    message = _warning(caplog, 'malformed tool_call block')
    assert 'repair=-' in message.split() and 'repair=on' not in message


def test_has_span_without_split_reports_repair_off(caplog: LogCaptureFixture) -> None:
    inner = _TRAILING + _CLOSE + '\n' + _OPEN + _PRIVATE
    with patch('core.tool_block_parsing.split_merged_odd_block', return_value=None) as split:
        _reject_block(_parser(True), inner)
    split.assert_called_once()
    message = _warning(caplog, 'malformed tool_call block')
    assert 'repair=off' in message.split()


def test_split_merged_odd_block_telemetry_and_args(caplog: LogCaptureFixture) -> None:
    inner = _TRAILING + _CLOSE + '\n' + _OPEN + _PRIVATE
    split = 'core.tool_block_parsing.split_merged_odd_block'
    with patch(split, return_value=(_TRAILING, '{"name":"bash","arguments":{"command":"echo 2"}}')):
        _reject_block(_parser(True), inner)
    assert 'repair=on' in _warning(caplog, 'malformed tool_call block').split()
    part0 = '{"name":"bash","arguments":{"command":"a\\qb"}}'
    tail = _OPEN + '{"name":"bash","arguments":{"command":"ok2"}}' + _CLOSE
    emitted: list[dict[str, object]] = []
    parser = ToolCallParser(on_content=lambda _: None, on_tool_call=emitted.append, strict_live=True)
    parser.configure_json_repair(True)
    with patch(split, return_value=(part0, tail)):
        parser.flush_recovered_block(inner, _OPEN, _CLOSE)
    assert len(emitted) == 1
    assert emitted[0]['name'] == 'bash'
    assert emitted[0]['arguments'] == {'command': r'a\qb'}
    buffer_attr = '_buf'
    assert getattr(parser, buffer_attr) == tail


def test_finish_active_block_skips_blank_inner(caplog: LogCaptureFixture) -> None:
    _parser(True).flush_recovered_block('   ', _OPEN, _CLOSE)
    assert not caplog.records


def test_override_restores_context_on_exception() -> None:
    original = current_tool_block_telemetry.get()
    with pytest.raises(RuntimeError, match='boom'), override_tool_repair_telemetry(False):
        raise RuntimeError('boom')
    assert current_tool_block_telemetry.get() is original
    assert original.repair_enabled is True


def test_finish_clears_repair_on_exception() -> None:
    parser = _parser(True)
    attr = '_last_repair_used'
    unset = getattr(parser, attr)

    def fail(*_: str) -> None:
        setattr(parser, attr, False)
        raise RuntimeError('boom')

    with patch.object(parser, '_resolve_active_calls', side_effect=fail), pytest.raises(RuntimeError, match='boom'):
        parser.flush_recovered_block(_TRAILING, _OPEN, _CLOSE)
    assert getattr(parser, attr) is unset


def test_tag_suffix_cold_head_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('BRIDGE_GIT_HEAD_SHA', raising=False)
    resolve_head_sha.cache_clear()
    try:
        with bind_tool_block_telemetry():
            assert 'head_sha=' in format_tool_tag_telemetry_suffix()
    finally:
        resolve_head_sha.cache_clear()
