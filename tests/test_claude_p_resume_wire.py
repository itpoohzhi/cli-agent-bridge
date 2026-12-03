"""Wire-тест AD-005/REQ-P2-003: дельта RESUME и reasoning.effort в claude-p-bridge."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
BRIDGE_SERVER = REPO / 'bridges' / 'claude-p-bridge' / 'server.py'
PNG_BYTES = bytes.fromhex('89504e470d0a1a0a') + bytes(16)
JPEG_BYTES = bytes.fromhex('ffd8ffe0') + bytes(16)
MODEL = 'claude-test'


class FakeRun:
    """Фейковый Run(prompt, model, effort, tag, img_dir=None): только фиксирует аргументы."""

    calls: list[dict[str, Any]] = []

    def __init__(self, prompt: str, model: str, effort: str, tag: str, img_dir: Any = None, **kw: Any) -> None:
        files: dict[str, bytes] = {}
        if img_dir is not None:
            files = {p.name: p.read_bytes() for p in sorted(Path(img_dir).iterdir())}
        type(self).calls.append({'prompt': prompt, 'model': model, 'effort': effort, 'files': files, 'kw': kw})

    def close(self) -> None:
        return None


def _fake_execute(*_args: Any, **_kw: Any) -> dict[str, Any]:
    return {'state': 'done', 'rc': 0, 'text': 'ok', 'reasoning': '', 'usage': {},
            'result': {}, 'err': '', 'tool_calls': []}


def _load_bridge() -> Any:
    spec = importlib.util.spec_from_file_location('claude_p_bridge_server_resume_wire', BRIDGE_SERVER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def wire(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, int]]:
    mod = _load_bridge()
    monkeypatch.setattr(mod, 'AUTH_KEY', 'test-key')
    monkeypatch.setenv('CLAUDE_P_BRIDGE_SESSION_REUSE', '1')
    monkeypatch.delenv('CLAUDE_P_BRIDGE_RESUME_DELTA', raising=False)
    FakeRun.calls = []
    monkeypatch.setattr(mod, 'Run', FakeRun)
    monkeypatch.setattr(mod, '_resolve_model', lambda *_a, **_k: (MODEL, None))
    monkeypatch.setattr(mod.Handler, '_execute', _fake_execute)
    server = mod.Server(('127.0.0.1', 0), mod.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield mod, server.server_address[1]
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _post(port: int, messages: list[dict[str, Any]], session: str = '', **extra: Any) -> dict[str, Any]:
    """Один не-stream запрос; возвращает аргументы единственного нового Run."""
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer test-key'}
    if session:
        headers['X-Session-Id'] = session
    before = len(FakeRun.calls)
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
    try:
        body = json.dumps({'messages': messages, 'stream': False, **extra})
        conn.request('POST', '/v1/chat/completions', body=body, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode('utf-8', 'replace')
    finally:
        conn.close()
    assert resp.status == 200, text
    assert len(FakeRun.calls) == before + 1, 'ожидался ровно один запуск Run'
    return FakeRun.calls[-1]


def _u(text: str) -> dict[str, Any]:
    return {'role': 'user', 'content': text}


def _a(text: str) -> dict[str, Any]:
    return {'role': 'assistant', 'content': text}


def _user_img(text: str, mime: str, data: bytes) -> dict[str, Any]:
    url = f'data:{mime};base64,{base64.b64encode(data).decode()}'
    return {'role': 'user', 'content': [{'type': 'text', 'text': text},
                                        {'type': 'image_url', 'image_url': {'url': url}}]}


def _mode(call: dict[str, Any]) -> str:
    return call['kw']['session_plan'].mode.name


def test_create_gets_full_prompt_then_resume_gets_delta_only(wire: tuple[Any, int]) -> None:
    _mod, port = wire
    h1 = [_u('first question')]
    c1 = _post(port, h1, 's-delta')
    assert _mode(c1) == 'CREATE'
    assert 'first question' in c1['prompt']
    h2 = [*h1, _a('first answer'), _u('second question')]
    c2 = _post(port, h2, 's-delta')
    assert _mode(c2) == 'RESUME'
    assert 'second question' in c2['prompt']
    assert 'first question' not in c2['prompt']
    assert 'first answer' not in c2['prompt']
    assert c2['kw']['session_plan'].session_id == c1['kw']['session_plan'].session_id


def test_resume_delta_includes_tool_result_tail(wire: tuple[Any, int]) -> None:
    _mod, port = wire
    h1 = [_u('run the tool')]
    _post(port, h1, 's-tool')
    call = {'id': 'c1', 'type': 'function', 'function': {'name': 'f', 'arguments': '{}'}}
    h2 = [
        *h1,
        {'role': 'assistant', 'content': 'calling', 'tool_calls': [call]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'tool-result-xyz'},
    ]
    c2 = _post(port, h2, 's-tool')
    assert _mode(c2) == 'RESUME'
    assert 'tool-result-xyz' in c2['prompt']
    assert 'run the tool' not in c2['prompt']


def test_edited_history_resume_gets_full_prompt(wire: tuple[Any, int]) -> None:
    _mod, port = wire
    _post(port, [_u('original question')], 's-edit')
    _post(port, [_u('original question'), _a('answer one'), _u('follow up')], 's-edit')
    edited = [_u('edited question'), _a('answer one'), _u('follow up'), _a('answer two'), _u('last turn')]
    c3 = _post(port, edited, 's-edit')
    assert _mode(c3) == 'RESUME'
    for text in ('edited question', 'answer one', 'follow up', 'last turn'):
        assert text in c3['prompt']


def test_rewound_history_resume_gets_full_prompt(wire: tuple[Any, int]) -> None:
    _mod, port = wire
    _post(port, [_u('q one')], 's-rewind')
    _post(port, [_u('q one'), _a('a one'), _u('q two')], 's-rewind')
    c3 = _post(port, [_u('q one'), _a('a one')], 's-rewind')
    assert _mode(c3) == 'RESUME'
    assert 'q one' in c3['prompt'] and 'a one' in c3['prompt']


def test_images_come_only_from_delta(wire: tuple[Any, int]) -> None:
    _mod, port = wire
    h1 = [_user_img('first look', 'image/png', PNG_BYTES)]
    c1 = _post(port, h1, 's-img')
    assert c1['files'] == {'image_1.png': PNG_BYTES}
    h2 = [*h1, _a('seen'), _user_img('second look', 'image/jpeg', JPEG_BYTES)]
    c2 = _post(port, h2, 's-img')
    assert _mode(c2) == 'RESUME'
    assert c2['files'] == {'image_1.jpg': JPEG_BYTES}
    assert 'first look' not in c2['prompt']
    h3 = [*h2, _a('seen too'), _u('no image now')]
    c3 = _post(port, h3, 's-img')
    assert c3['files'] == {}


def test_reasoning_effort_forwarded_and_direct_wins(wire: tuple[Any, int]) -> None:
    mod, port = wire
    nested = _post(port, [_u('hi')], reasoning={'effort': 'high'})
    assert nested['effort'] == mod._effort('high', MODEL)
    both = _post(port, [_u('hi')], reasoning_effort='low', reasoning={'effort': 'high'})
    assert both['effort'] == mod._effort('low', MODEL)


def test_resume_delta_kill_switch_sends_full_prompt(
    wire: tuple[Any, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _mod, port = wire
    monkeypatch.setenv('CLAUDE_P_BRIDGE_RESUME_DELTA', '0')
    h1 = [_u('first question')]
    _post(port, h1, 's-off')
    c2 = _post(port, [*h1, _a('first answer'), _u('second question')], 's-off')
    assert _mode(c2) == 'RESUME'
    assert 'first question' in c2['prompt'] and 'second question' in c2['prompt']
