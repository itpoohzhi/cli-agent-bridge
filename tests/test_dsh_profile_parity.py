from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from time import time
from typing import cast

import pytest
import yaml

PROFILES = ('desktop', 'headless', 'web')
MODEL = 'muse-bridge/muse-ember-1.1'
BUNDLE = 'dsh-bridge-session-headers'
MANAGED = (
    '# >>> go-autosync:allowed (managed) >>>\n'
    '  allowedModels:\n'
    '    - opencode-go/deepseek-v4.1-flash\n'
    '    - muse-bridge/muse-ember-1.1\n'
    '# <<< go-autosync:allowed (managed) <<<\n'
)
PROVIDER = '''providers:
  muse-bridge:
    api: openai-completions
    baseURL: http://127.0.0.1:9882/v1
    models:
      - id: muse-ember-1.0
        contextWindow: 32768
      - id: muse-ember-1.1
        contextWindow: 65536
'''


def mapping(value: object) -> dict[str, object]:
    """Проверить структуру прочитанного документа."""
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def load_profile(path: Path) -> dict[str, object]:
    return mapping(cast(object, yaml.safe_load(path.read_text())))


@dataclass(frozen=True)
class Parity:
    passed: bool


@pytest.fixture
def profiles(tmp_path: Path) -> Path:
    """Создать только изолированные профили VER-012."""
    root = tmp_path / 'profiles'
    for name in PROFILES:
        folder = root / name
        folder.mkdir(parents=True)
        default = 'muse-bridge/muse-ember-1.0' if name == 'desktop' else (
            'opencode-go/deepseek-v4.1-flash'
        )
        content = PROVIDER + f'defaultModel: {default}\nreasoningEffort: high\n'
        if name != 'headless':
            content += 'subagent-model-selection-settings:\n' + MANAGED
        (folder / 'cordis.patch.yml').write_text(content)
        package = {'dsh': {'profile': {'bundles': [BUNDLE]}}}
        (folder / 'package.json').write_text(json.dumps(package))
    return root


def check_parity(root: Path) -> Parity:
    """Сопоставить провайдер, модели, настройки и регистрацию пакета."""
    try:
        providers: list[dict[str, object]] = []
        for name in PROFILES:
            folder = root / name
            data = load_profile(folder / 'cordis.patch.yml')
            provider = mapping(mapping(data['providers'])['muse-bridge'])
            assert provider['api'] == 'openai-completions'
            assert provider['baseURL'] == 'http://127.0.0.1:9882/v1'
            models = provider['models']
            assert isinstance(models, list)
            specs = [mapping(item) for item in cast(list[object], models)]
            assert sum(item['id'] == 'muse-ember-1.1' for item in specs) == 1
            providers.append(provider)
            if name == 'headless':
                assert 'subagent-model-selection-settings' not in data
            else:
                settings = mapping(data['subagent-model-selection-settings'])
                allowed = settings['allowedModels']
                assert isinstance(allowed, list)
                assert MODEL in cast(list[object], allowed)
            expected = 'muse-bridge/muse-ember-1.0' if name == 'desktop' else (
                'opencode-go/deepseek-v4.1-flash'
            )
            assert data['defaultModel'] == expected
            assert data['reasoningEffort'] == 'high'
            package = mapping(cast(object, json.loads((folder / 'package.json').read_text())))
            bundles = mapping(mapping(package['dsh'])['profile'])['bundles']
            assert isinstance(bundles, list)
            assert BUNDLE in cast(list[object], bundles)
        assert providers[0] == providers[1] == providers[2]
    except (AssertionError, KeyError, TypeError, ValueError):
        return Parity(False)
    return Parity(True)


def test_cross_profile_parity(profiles: Path) -> None:
    assert check_parity(profiles).passed is True
    for name in PROFILES:
        content = (profiles / name / 'cordis.patch.yml').read_bytes()
        assert b'models:\n      - id:' in content
        assert b'models: [' not in content
        assert b'allowedModels: [' not in content
        assert b'- {' not in content
        if name != 'headless':
            assert MANAGED.encode() in content


def test_missing_web_allowed_model_fails(profiles: Path) -> None:
    path = profiles / 'web' / 'cordis.patch.yml'
    path.write_bytes(path.read_bytes().replace(b'    - muse-bridge/muse-ember-1.1\n', b''))
    assert check_parity(profiles).passed is False


def request_model(model: str, provider: Callable[[str], None]) -> None:
    """Отклонить запрещённую модель до вызова провайдера."""
    if model.rsplit('/', 1)[-1] in {'muse-wonder-1.0', 'muse-wonder-full-1.0'}:
        raise ValueError('Blocked model')
    provider(model)


@pytest.mark.parametrize('model', ['muse-wonder-1.0', 'muse-wonder-full-1.0'])
def test_blocked_model_never_calls_provider(model: str) -> None:
    calls: list[str] = []
    for candidate in (model, f'muse-bridge/{model}'):
        with pytest.raises(ValueError, match='Blocked model'):
            request_model(candidate, calls.append)
    assert calls == []


@dataclass(frozen=True)
class Journal:
    before_sha256: str
    swapped_sha256: str
    pid: int
    ts: float


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def atomic_write(path: Path, content: bytes) -> None:
    """Опубликовать файл заменой после синхронизации содержимого."""
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('wb') as stream:
        _ = stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@contextmanager
def locked(path: Path) -> Iterator[None]:
    with path.with_suffix('.lock').open('a+b') as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def swap(path: Path) -> Journal:
    """Сохранить резервную копию и журнал до замены профиля."""
    before = path.read_bytes()
    changed = before.replace(
        b'defaultModel: opencode-go/deepseek-v4.1-flash',
        f'defaultModel: {MODEL}'.encode(),
    ).replace(b'reasoningEffort: high', b'reasoningEffort: low')
    assert before != changed
    journal = Journal(digest(before), digest(changed), os.getpid(), time())
    atomic_write(path.with_suffix('.backup'), before)
    atomic_write(path.with_suffix('.json'), json.dumps(asdict(journal)).encode())
    atomic_write(path, changed)
    return journal


def restore_locked(path: Path) -> None:
    """Восстановить профиль только при совпадении контрольной суммы."""
    journal_path = path.with_suffix('.json')
    data = mapping(cast(object, json.loads(journal_path.read_text())))
    current = digest(path.read_bytes())
    if current not in (data['before_sha256'], data['swapped_sha256']):
        raise RuntimeError('Profile conflict')
    backup_path = path.with_suffix('.backup')
    before = backup_path.read_bytes()
    if digest(before) != data['before_sha256']:
        raise RuntimeError('Backup conflict')
    if current == data['swapped_sha256']:
        atomic_write(path, before)
    journal_path.unlink()
    backup_path.unlink()


def recover(path: Path) -> None:
    with locked(path):
        restore_locked(path)


def test_lock_contention_preserves_profile(profiles: Path) -> None:
    path = profiles / 'headless' / 'cordis.patch.yml'
    before = path.read_bytes()
    with locked(path), pytest.raises(BlockingIOError), locked(path):
        pytest.fail('Конкурирующая блокировка неожиданно получена')
    assert path.read_bytes() == before
    assert not path.with_suffix('.backup').exists()
    assert not path.with_suffix('.json').exists()


@pytest.mark.parametrize('fail', [False, True])
def test_transaction_restores_exact_bytes(profiles: Path, fail: bool) -> None:
    path = profiles / 'headless' / 'cordis.patch.yml'
    before = path.read_bytes()
    with locked(path):
        journal = swap(path)
        try:
            assert digest(path.read_bytes()) == journal.swapped_sha256
            assert load_profile(path)['defaultModel'] == MODEL
            assert load_profile(path)['reasoningEffort'] == 'low'
            data = mapping(cast(object, json.loads(path.with_suffix('.json').read_text())))
            assert data == asdict(journal)
            assert journal.pid == os.getpid() and journal.ts > 0
            if fail:
                raise LookupError('Сбой стенда')
        except LookupError:
            assert fail
        finally:
            restore_locked(path)
    assert path.read_bytes() == before
    assert digest(before) == journal.before_sha256
    assert not path.with_suffix('.json').exists()


@pytest.mark.parametrize('conflict', [False, True])
def test_crash_recovery(profiles: Path, conflict: bool) -> None:
    path = profiles / 'headless' / 'cordis.patch.yml'
    before = path.read_bytes()
    with locked(path):
        journal = swap(path)
    backup = path.with_suffix('.backup').read_bytes()
    journal_bytes = path.with_suffix('.json').read_bytes()
    if conflict:
        foreign = path.read_bytes() + b'# foreign edit\n'
        path.write_bytes(foreign)
        with pytest.raises(RuntimeError, match='conflict'):
            recover(path)
        assert path.read_bytes() == foreign
        assert path.with_suffix('.backup').read_bytes() == backup
        assert path.with_suffix('.json').read_bytes() == journal_bytes
    else:
        assert digest(path.read_bytes()) == journal.swapped_sha256
        recover(path)
        assert path.read_bytes() == before
        assert digest(path.read_bytes()) == journal.before_sha256
        assert not path.with_suffix('.json').exists()


def test_managed_region_survives_transaction(profiles: Path) -> None:
    path = profiles / 'web' / 'cordis.patch.yml'
    before = path.read_bytes()
    with locked(path):
        _ = swap(path)
        assert MANAGED.encode() in path.read_bytes()
        restore_locked(path)
    assert path.read_bytes() == before
