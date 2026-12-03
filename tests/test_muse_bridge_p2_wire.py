"""Проводка core.muse_bridge_wire и core.muse_chat_continuity в muse-bridge (AD-002/AD-003).

Загрузчик и фикстуры повторяют tests/test_chat_key_bridges.py; реальные внешние
процессы не запускаются: create_or_attach_turn подменяется и обрывает запрос
сразу после определения идентичности сессии. Каталог logs, созданный загрузкой
моста, удаляется после теста, чтобы не оставлять следов вне тестовых файлов.
"""

import http.client
import importlib.util
import json
import shutil
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import muse_bridge_wire  # noqa: E402
from core.muse_chat_continuity import ENV_CONTINUITY, scoped_session_key  # noqa: E402

SERVER_SRC = ROOT / 'bridges' / 'muse-bridge' / 'server.py'
KEY = 'chat-key-under-test'
HDR = {'x-dsh-chat-id': 'chat-1', 'x-subagent-id': 'sub-a'}


def _load(name: str, tag: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    spec = importlib.util.spec_from_file_location(
        f'p2wire_{tag}', ROOT / 'bridges' / name / 'server.py'
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    spec.loader.exec_module(module)
    return module


class _Live:
    """Настоящий Handler на свободном loopback-порту."""

    def __init__(self, module: Any) -> None:
        self.httpd = module.Server(('127.0.0.1', 0), module.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def post(self, payload: dict, headers: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
        try:
            hdrs = {'Content-Type': 'application/json', 'Authorization': 'Bearer t'}
            hdrs.update(headers or {})
            conn.request('POST', '/v1/chat/completions', json.dumps(payload), hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode('utf-8', 'replace')
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, {'raw': raw}
        finally:
            conn.close()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture()
def live(monkeypatch):
    started: list[_Live] = []

    def start(module: Any, key_attr: str = 'AUTH_KEY') -> _Live:
        monkeypatch.setattr(module, key_attr, 't')
        item = _Live(module)
        started.append(item)
        return item

    yield start
    for item in started:
        item.stop()


@pytest.fixture()
def muse(monkeypatch):
    monkeypatch.delenv(ENV_CONTINUITY, raising=False)
    logs_dir = SERVER_SRC.parent / 'logs'
    existed = logs_dir.exists()
    module = _load('muse-bridge', 'muse', monkeypatch)
    monkeypatch.setattr(module, '_log', lambda *args, **kwargs: None)
    yield module
    if not existed and logs_dir.exists():
        shutil.rmtree(logs_dir, ignore_errors=True)


def _body(messages: list | None = None, **extra: Any) -> dict:
    body = {
        'model': 'muse-spark-1.3',
        'messages': messages or [{'role': 'user', 'content': 'привет'}],
    }
    body.update(extra)
    return body


def _capture(muse: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def fake_create(**kwargs: Any) -> Any:
        seen.append(kwargs['session_id'])
        raise PermissionError('stop after identity')

    monkeypatch.setattr(muse.TURN_MANAGER, 'create_or_attach_turn', fake_create)
    return seen


def test_gate_off_header_only_keeps_empty_session(muse, live, monkeypatch):
    seen = _capture(muse, monkeypatch)
    status, _ = live(muse).post(_body(), headers=HDR)
    assert status == 403 and seen == ['']


def test_gate_on_header_and_subagent_gives_scoped_key(muse, live, monkeypatch):
    monkeypatch.setenv(ENV_CONTINUITY, '1')
    seen = _capture(muse, monkeypatch)
    status, _ = live(muse).post(_body(), headers=HDR)
    assert status == 403
    assert seen == [scoped_session_key('chat-1', 'sub-a')]
    assert seen[0].startswith('dsh:')


def test_gate_on_different_subagents_give_different_keys(muse, live, monkeypatch):
    monkeypatch.setenv(ENV_CONTINUITY, '1')
    seen = _capture(muse, monkeypatch)
    server = live(muse)
    server.post(_body(), headers=HDR)
    server.post(_body(), headers={**HDR, 'x-subagent-id': 'sub-b'})
    assert len(seen) == 2 and seen[0] != seen[1]
    assert seen[1] == scoped_session_key('chat-1', 'sub-b')


def test_gate_on_prompt_cache_key_still_wins(muse, live, monkeypatch):
    monkeypatch.setenv(ENV_CONTINUITY, '1')
    seen = _capture(muse, monkeypatch)
    status, _ = live(muse).post(_body(prompt_cache_key=KEY), headers=HDR)
    assert status == 403 and seen == [KEY]


@pytest.mark.parametrize(
    'headers',
    [{'x-dsh-chat-id': 'chat-1'}, {'x-subagent-id': 'sub-a'}, {**HDR, 'x-subagent-id': 'bad id!'}],
    ids=['no-subagent', 'no-chat', 'invalid-subagent'],
)
def test_gate_on_missing_or_invalid_id_falls_back_to_legacy(
    muse, live, monkeypatch, headers
):
    monkeypatch.setenv(ENV_CONTINUITY, '1')
    seen = _capture(muse, monkeypatch)
    status, _ = live(muse).post(_body(), headers=headers)
    assert status == 403 and seen == ['']


def test_gate_on_append_only_keeps_key_and_rewind_rotates(muse, live, monkeypatch):
    monkeypatch.setenv(ENV_CONTINUITY, '1')
    seen = _capture(muse, monkeypatch)
    server = live(muse)
    first = [{'role': 'user', 'content': 'one'}]
    grown = first + [
        {'role': 'assistant', 'content': 'two'},
        {'role': 'user', 'content': 'three'},
    ]
    edited = [{'role': 'user', 'content': 'ONE (edited)'}]
    for messages in (first, grown, edited):
        server.post(_body(messages), headers=HDR)
    assert len(seen) == 3
    assert seen[0] == seen[1]
    assert seen[2] == seen[0] + '#1'


_TOOL_A = (
    '{"type": "function", "function": {"name": "f", "description": "d", '
    '"parameters": {"type": "object", "properties": '
    '{"b": {"type": "integer"}, "a": {"type": "string"}}}}}'
)
_TOOL_B = (
    '{"function": {"parameters": {"properties": '
    '{"a": {"type": "string"}, "b": {"type": "integer"}}, "type": "object"}, '
    '"description": "d", "name": "f"}, "type": "function"}'
)


def test_tools_in_different_key_orders_give_same_prompt(muse, live, monkeypatch):
    _capture(muse, monkeypatch)
    real = muse.evaluate_muse_prompt_policy
    prompts: list[Any] = []
    dumps: list[str] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        decision = real(*args, **kwargs)
        prompts.append(decision.prompt)
        dumps.append(json.dumps(kwargs['tools']))
        return decision

    monkeypatch.setattr(muse, 'evaluate_muse_prompt_policy', spy)
    server = live(muse)
    for raw in (_TOOL_A, _TOOL_B):
        server.post(_body(tools=[json.loads(raw)], tool_choice='auto'))
    assert len(prompts) == 2
    assert dumps[0] == dumps[1]
    assert dumps[0] == json.dumps(json.loads(dumps[0]), sort_keys=True)
    assert prompts[0] == prompts[1]


@pytest.mark.parametrize(
    ('usage', 'want'),
    [
        ({'promptTokens': 10, 'outputTokens': 4}, ('upstream', 10, 4, 10)),
        (None, ('estimate', 7, 3, 0)),
        ({'outputTokens': 4}, ('mixed', 7, 4, 0)),
    ],
    ids=['upstream', 'estimate', 'mixed'],
)
def test_usage_source_and_counters(muse, usage, want):
    assert muse.resolve_usage is muse_bridge_wire.resolve_usage
    assert muse.canonical_tools is muse_bridge_wire.canonical_tools
    got = muse.resolve_usage(usage, 7, 3)
    counters = (got.prompt_tokens, got.completion_tokens, got.upstream_prompt)
    assert (got.usage_source, *counters) == want


def test_usage_source_is_wired_into_log_body_and_sse():
    text = SERVER_SRC.read_text(encoding='utf-8')
    assert text.count('self._usage_source = resolved.usage_source') == 1
    assert 'usage_source={self._usage_source}' in text
    assert '"usage_source": self._usage_source,' in text
    assert 'final["usage_source"]' in text
    assert '"usage_source": usage_wire' not in text
    assert 'final["usage"]["usage_source"]' not in text


def test_server_loc_budget():
    lines = SERVER_SRC.read_text(encoding='utf-8').count('\n')
    assert lines <= 3670
