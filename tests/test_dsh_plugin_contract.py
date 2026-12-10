from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import cast

import pytest
import yaml

from core.chat_key import (
    ROUTE_KEYED,
    ROUTE_NOKEY,
    SRC_HEADER_CHAT_ID,
    ChatKey,
    resolve_chat_key,
)

BASE_URL = 'http://127.0.0.1:9882/v1'
SESSION_ID = 'ses_AbC-123'
HEADER = 'x-dsh-chat-id'
Headers = tuple[tuple[str, str], ...]
PATCH = '''- insert:
    - id: bridge-session-headers
      name: dsh-bridge-session-headers
'''


@dataclass(frozen=True)
class Packaging:
    passed: bool


@dataclass(frozen=True)
class HeaderRequest:
    provider: str
    base_url: str
    session_id: str | None
    headers: Headers = ()


def mapping(value: object) -> dict[str, object]:
    """Проверить тип прочитанного документа."""
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    """Создать пакет ESM исключительно внутри временного каталога."""
    root = tmp_path / 'dsh-bridge-session-headers'
    (root / 'lib').mkdir(parents=True)
    package: dict[str, object] = {
        'name': 'dsh-bridge-session-headers',
        'type': 'module',
        'private': True,
        'main': 'lib/index.js',
        'exports': {'.': './lib/index.js', './package.json': './package.json'},
        'dsh': {'bundle': {'patch': './cordis.patch.yml'}},
    }
    (root / 'package.json').write_text(json.dumps(package))
    (root / 'cordis.patch.yml').write_text(PATCH)
    (root / 'lib' / 'index.js').write_text('export {};\n')
    return root


def validate_packaging(root: Path) -> Packaging:
    """Проверить схему пакета и блочную форму патча без запуска JS."""
    try:
        package = mapping(cast(object, json.loads((root / 'package.json').read_text())))
        assert package['name'] == 'dsh-bridge-session-headers'
        assert package['type'] == 'module'
        assert package['private'] is True
        assert package['main'] == 'lib/index.js'
        assert package['exports'] == {
            '.': './lib/index.js', './package.json': './package.json',
        }
        assert mapping(mapping(package['dsh'])['bundle'])['patch'] == './cordis.patch.yml'
        patch = (root / 'cordis.patch.yml').read_text()
        assert cast(object, yaml.safe_load(patch)) == [
            {'insert': [{'id': 'bridge-session-headers', 'name': package['name']}]},
        ]
        assert '- insert:\n' in patch
        assert '    - id:' in patch
        assert '[' not in patch and '{' not in patch
        assert (root / 'lib' / 'index.js').is_file()
    except (AssertionError, KeyError, TypeError, ValueError):
        return Packaging(False)
    return Packaging(True)


def test_esm_packaging(bundle: Path) -> None:
    assert validate_packaging(bundle).passed is True


@pytest.mark.parametrize('defect', ['type', 'exports', 'patch'])
def test_invalid_packaging_fails(bundle: Path, defect: str) -> None:
    path = bundle / 'package.json'
    package = mapping(cast(object, json.loads(path.read_text())))
    if defect == 'type':
        package['type'] = 'commonjs'
    elif defect == 'exports':
        del package['exports']
    else:
        del mapping(mapping(package['dsh'])['bundle'])['patch']
    path.write_text(json.dumps(package))
    assert validate_packaging(bundle).passed is False


def apply_policy(request: HeaderRequest) -> Headers:
    """Эталон AD-006/007: проверить идентификатор до сетевого вызова."""
    if request.provider != 'muse-bridge' or request.base_url != BASE_URL:
        return request.headers
    session_id = request.session_id
    if session_id is None or session_id == '':
        return request.headers
    if re.fullmatch(r'[A-Za-z0-9_-]+', session_id) is None:
        raise ValueError('Invalid session identifier')
    existing = tuple(value for name, value in request.headers if name.lower() == HEADER)
    if any(value != session_id for value in existing):
        raise ValueError('Conflicting chat identifier')
    remaining = tuple(item for item in request.headers if item[0].lower() != HEADER)
    return (*remaining, (HEADER, session_id))


def test_case_1_emits_exact_session_id() -> None:
    original: Headers = (('Authorization', 'Bearer fixture'),)
    request = HeaderRequest('muse-bridge', BASE_URL, SESSION_ID, original)
    assert apply_policy(request) == (*original, (HEADER, SESSION_ID))
    assert request.headers == original


def test_case_2_other_provider_keeps_headers() -> None:
    original: Headers = (('X-Dsh-Chat-Id', 'existing'),)
    request = HeaderRequest('other-provider', BASE_URL, SESSION_ID, original)
    assert apply_policy(request) is original


@pytest.mark.parametrize('url', [
    BASE_URL + '/',
    BASE_URL + '/extra',
    BASE_URL + '?x=1',
    BASE_URL + '#f',
    'http://user@127.0.0.1:9882/v1',
    'http://127.0.0.1:9883/v1',
])
def test_case_3_requires_exact_url(url: str) -> None:
    original: Headers = (('X-Dsh-Chat-Id', 'existing'),)
    assert apply_policy(HeaderRequest('muse-bridge', url, SESSION_ID, original)) is original


@pytest.mark.parametrize('session_id', [None, ''])
def test_case_4_empty_session_has_no_identity(session_id: str | None) -> None:
    original: Headers = (('Accept', 'application/json'),)
    headers = apply_policy(HeaderRequest('muse-bridge', BASE_URL, session_id, original))
    assert headers is original
    key = resolve_chat_key({}, headers=dict(headers))
    assert key.keyed is False
    assert key.route == ROUTE_NOKEY


@pytest.mark.parametrize('session_id', ['bad\r\nid', 'bad\nid', '   ', '\x00id'])
def test_case_5_malformed_session_fails_before_network(session_id: str) -> None:
    calls: list[Headers] = []
    with pytest.raises(ValueError) as error:
        headers = apply_policy(HeaderRequest('muse-bridge', BASE_URL, session_id))
        calls.append(headers)
    assert calls == []
    assert str(error.value) == 'Invalid session identifier'
    assert session_id not in str(error.value)


def test_case_6_equal_headers_are_deduplicated() -> None:
    original: Headers = (
        ('X-Dsh-Chat-Id', SESSION_ID),
        ('Accept', 'application/json'),
        ('x-dsh-chat-id', SESSION_ID),
    )
    result = apply_policy(HeaderRequest('muse-bridge', BASE_URL, SESSION_ID, original))
    assert result == (('Accept', 'application/json'), (HEADER, SESSION_ID))


@pytest.mark.parametrize('existing', [
    (('X-Dsh-Chat-Id', 'other'),),
    (('X-Dsh-Chat-Id', SESSION_ID), ('x-dsh-chat-id', 'other')),
])
def test_case_7_conflict_fails_before_network(existing: Headers) -> None:
    calls: list[Headers] = []
    with pytest.raises(ValueError, match='Conflicting chat identifier'):
        headers = apply_policy(HeaderRequest('muse-bridge', BASE_URL, SESSION_ID, existing))
        calls.append(headers)
    assert calls == []


def assert_keyed(key: ChatKey) -> None:
    """Проверить полную идентичность заголовка на границе ядра."""
    assert key.keyed is True
    assert key.route == ROUTE_KEYED
    assert key.source == SRC_HEADER_CHAT_ID
    assert key.value == SESSION_ID
    assert key.invalid is False
    assert key.digest


def test_header_case_preserves_identity() -> None:
    emitted = apply_policy(HeaderRequest('muse-bridge', BASE_URL, SESSION_ID))
    lower = resolve_chat_key({}, headers=dict(emitted), namespace='principal-a')
    mixed = resolve_chat_key(
        {}, headers={'X-Dsh-Chat-Id': SESSION_ID}, namespace='principal-a',
    )
    assert_keyed(lower)
    assert_keyed(mixed)
    assert lower == mixed
    assert lower.digest == mixed.digest


@pytest.mark.parametrize('conflict', [False, True])
def test_duplicate_headers_use_all_values(conflict: bool) -> None:
    message = Message()
    message['X-Dsh-Chat-Id'] = SESSION_ID
    message['x-dsh-chat-id'] = 'other' if conflict else SESSION_ID
    assert message.get_all(HEADER) == [SESSION_ID, 'other' if conflict else SESSION_ID]
    # Message сохраняет повторения; приведение меняет только статический тип.
    headers = cast(Mapping[str, str], cast(object, message))
    key = resolve_chat_key({}, headers=headers, namespace='principal-a')
    if conflict:
        assert key.keyed is False
        assert key.route == ROUTE_NOKEY
        assert key.invalid is True
    else:
        assert_keyed(key)
        single = resolve_chat_key(
            {}, headers={HEADER: SESSION_ID}, namespace='principal-a',
        )
        assert key == single


def test_namespaces_isolate_identical_sessions() -> None:
    headers = {HEADER: SESSION_ID}
    principal = resolve_chat_key({}, headers=headers, namespace='principal-a')
    subagent = resolve_chat_key({}, headers=headers, namespace='principal-a/subagent-b')
    assert_keyed(principal)
    assert_keyed(subagent)
    assert principal.digest != subagent.digest
