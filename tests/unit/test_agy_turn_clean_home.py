from __future__ import annotations

import json
import stat
from dataclasses import is_dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from core.agy_clean_home import (
    AgyIsolationError,
    apply_agy_zero_canon_argv,
    is_zero_canon_turn,
    prepare_agy_turn_isolation,
)
from core.agy_zero_canon import (
    AGY_CANON_FILE_NAMES,
    AGY_ZC_AUTH_RELPATHS,
)


SETTINGS = Path('.gemini/antigravity-cli/settings.json')
FLAGS = ('--disable-slash-commands', '--settings', '{}')


def make_ctx(profile: str, cwd: str | None = None) -> Any:
    return SimpleNamespace(resident_identity=SimpleNamespace(review_profile=profile), cwd=cwd)


def make_env(home: Path) -> dict[str, str]:
    return {
        'HOME': str(home),
        'AGY_REAL_HOME': str(home),
        'XDG_CONFIG_HOME': str(home / '.config'),
        'BRIDGE_KEY': 'secret-test-key',
        'PATH': '/usr/bin:/bin',
    }


def seed_auth(home: Path) -> None:
    for relative in AGY_ZC_AUTH_RELPATHS:
        target = home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{"token": "test-token"}', encoding='utf-8')


def assert_error(exc: AgyIsolationError, code: str, status: int) -> None:
    response_code = 'zero_canon_unsupported_by_driver' if status == 503 else 'zero_canon_attestation_failed'
    assert exc.code == code
    assert exc.http_status == status
    assert is_dataclass(exc.response)
    assert type(exc.response).__name__ == 'TurnErrorResponse'
    assert exc.response.code == response_code
    assert cast(dict[str, Any], exc.response.body)['error']['code'] == response_code
    assert any(cls.__name__ == 'ResidentTurnError' for cls in type(exc).__mro__)


@pytest.mark.parametrize(
    ('handler_profile', 'identity_profile', 'expected'),
    [
        ('Zero-Canon', None, True),
        ('zErO-cAnOn', 'standard', True),
        ('standard', 'zero-canon', True),
        ('standard', None, False),
        (None, None, False),
    ],
)
def test_is_zero_canon_turn_profile_sources(
    handler_profile: str | None,
    identity_profile: str | None,
    expected: bool,
) -> None:
    ctx = SimpleNamespace(
        handler=SimpleNamespace(_review_profile=handler_profile),
        resident_identity=SimpleNamespace(review_profile=identity_profile),
    )
    assert is_zero_canon_turn(ctx) is expected


def test_is_zero_canon_turn_rejects_mock_profiles() -> None:
    assert is_zero_canon_turn(MagicMock()) is False
    ctx = SimpleNamespace(handler=MagicMock(), resident_identity=MagicMock())
    assert is_zero_canon_turn(ctx) is False


@pytest.mark.parametrize('stage', ['_build_root', '_setup_isolated_dir'])
def test_zero_canon_home_oserror_is_isolation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    ns = tmp_path / 'namespace'

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError('simulated clean-home failure')

    monkeypatch.setattr(f'core.agy_clean_home.{stage}', fail)
    with pytest.raises(AgyIsolationError) as caught:
        with prepare_agy_turn_isolation(
            make_ctx('zero-canon'), make_env(source), True, namespace_dir=ns,
        ):
            pytest.fail('Isolation unexpectedly succeeded')
    assert_error(caught.value, 'zero_canon_home_failed', 502)
    assert 'OSError' in str(caught.value)
    if ns.exists():
        assert list(ns.iterdir()) == []


def test_spawn_oserror_is_not_wrapped(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    seed_auth(source)
    ns = tmp_path / 'namespace'
    with pytest.raises(OSError, match='spawn failed'):
        with prepare_agy_turn_isolation(
            make_ctx('zero-canon'), make_env(source), True, namespace_dir=ns,
        ):
            raise OSError('spawn failed')
    assert list(ns.iterdir()) == []


def assert_mode(path: Path, expected: int) -> None:
    assert stat.S_IMODE(path.stat().st_mode) == expected


@pytest.mark.parametrize('enabled', [False, True])
def test_standard_turn_leaves_filesystem_untouched(
    tmp_path: Path, enabled: bool,
) -> None:
    source = tmp_path / 'nonexistent-source'
    namespace = tmp_path / 'nonexistent-namespace'
    env = make_env(source)
    original_env = env.copy()
    before = set(tmp_path.rglob('*'))

    with prepare_agy_turn_isolation(
        make_ctx('standard'), env, enabled, namespace_dir=namespace,
    ) as result:
        isolation = cast(Any, result)
        assert isolation.zero_canon_clean_home is False
        assert isolation.is_zero_canon is False
        assert isolation.extra_cli_flags == ()
        assert set(tmp_path.rglob('*')) == before

    assert env == original_env
    assert set(tmp_path.rglob('*')) == before


@pytest.mark.parametrize(
    ('enabled', 'code', 'status'),
    [
        (False, 'zero_canon_disabled', 503),
        (True, 'zero_canon_auth_missing', 502),
    ],
)
def test_zero_canon_rejects_disabled_or_missing_auth(
    tmp_path: Path, enabled: bool, code: str, status: int,
) -> None:
    source = tmp_path / 'source'
    source.mkdir()
    with pytest.raises(AgyIsolationError) as caught:
        with prepare_agy_turn_isolation(
            make_ctx('zero-canon'), make_env(source), enabled,
            namespace_dir=tmp_path / 'namespace',
        ):
            pytest.fail('Isolation unexpectedly succeeded')
    assert_error(caught.value, code, status)


@pytest.mark.parametrize('kind', ['auth', 'settings'])
def test_zero_canon_refuses_symlink_inputs(tmp_path: Path, kind: str) -> None:
    source = tmp_path / 'source'
    seed_auth(source)
    target = tmp_path / 'external.json'
    target.write_text('{}', encoding='utf-8')
    relative = Path(AGY_ZC_AUTH_RELPATHS[0]) if kind == 'auth' else SETTINGS
    link = source / relative
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.exists():
        link.unlink()
    link.symlink_to(target)

    with pytest.raises(AgyIsolationError) as caught:
        with prepare_agy_turn_isolation(
            make_ctx('zero-canon'), make_env(source), True,
            namespace_dir=tmp_path / 'namespace',
        ):
            pytest.fail('A symlink input was accepted')
    assert_error(caught.value, 'zero_canon_symlink_refused', 502)
    assert target.read_text(encoding='utf-8') == '{}'
    assert link.is_symlink()


class TurnFailure(RuntimeError):
    pass


def _seed_source(source: Path) -> tuple[Path, dict[str, Any]]:
    seed_auth(source)
    settings = source / SETTINGS
    settings.parent.mkdir(parents=True, exist_ok=True)
    raw_settings = {
        'selectedAuthType': 'oauth-personal',
        'theme': 'dark',
        'security': {'enabled': True},
        'auth': {'mode': 'oauth'},
        'hooks': {'before': 'untrusted-command'},
        'mcpServers': {'external': {'command': 'untrusted-command'}},
        'unrelatedSetting': 'remove-me',
    }
    settings.write_text(json.dumps(raw_settings), encoding='utf-8')
    for name in AGY_CANON_FILE_NAMES:
        (source / name).write_text('source-only content', encoding='utf-8')
    return settings, raw_settings


def _assert_isolation_flags(isolation: Any) -> None:
    assert isolation.zero_canon_clean_home is True
    assert isolation.is_zero_canon is True
    assert isolation.extra_cli_flags == FLAGS


def _assert_isolation_env(isolation: Any, source: Path, home: Path, cwd: Path) -> None:
    assert home.is_dir()
    assert cwd.is_dir()
    assert home != source
    assert isolation.env['HOME'] == str(home)
    assert Path(isolation.env['XDG_CONFIG_HOME']).is_relative_to(home)
    assert 'BRIDGE_KEY' not in isolation.env
    assert 'AGY_REAL_HOME' not in isolation.env


def _assert_auth_copied(source: Path, home: Path) -> None:
    for relative in AGY_ZC_AUTH_RELPATHS:
        copied = home / relative
        assert copied.read_bytes() == (source / relative).read_bytes()
        assert not copied.is_symlink()
        assert_mode(copied, 0o600)


def _assert_filtered_settings(home: Path, raw_settings: dict[str, Any]) -> None:
    filtered_path = home / SETTINGS
    filtered = json.loads(filtered_path.read_text(encoding='utf-8'))
    assert filtered == {
        key: value for key, value in raw_settings.items()
        if key in {'selectedAuthType', 'theme', 'security', 'auth'}
    } | {'hooks': {}, 'mcpServers': {}}
    assert_mode(filtered_path, 0o600)


def _assert_empty_layout(home: Path) -> None:
    base = home / '.gemini' / 'antigravity-cli'
    for relative, mode in (
        ('builtin/skills', 0o500), ('builtin/plugins', 0o500),
        ('conversations', 0o700), ('brain', 0o700),
    ):
        directory = base / relative
        assert directory.is_dir()
        assert list(directory.iterdir()) == []
        assert_mode(directory, mode)
    for name in AGY_CANON_FILE_NAMES:
        assert list(home.rglob(name)) == []


def _assert_turn_contents(isolation: Any, source: Path, raw_settings: dict[str, Any]) -> None:
    home = Path(isolation.ephemeral_home)
    cwd = Path(isolation.ephemeral_cwd)
    _assert_isolation_flags(isolation)
    _assert_isolation_env(isolation, source, home, cwd)
    _assert_auth_copied(source, home)
    _assert_filtered_settings(home, raw_settings)
    _assert_empty_layout(home)


@pytest.mark.parametrize('fail_during_turn', [False, True])
def test_clean_home_contents_and_cleanup(tmp_path: Path, fail_during_turn: bool) -> None:
    source = tmp_path / 'source'
    settings, raw_settings = _seed_source(source)
    env = make_env(source)
    home: Path | None = None
    cwd: Path | None = None

    def run_turn() -> None:
        nonlocal home, cwd
        with prepare_agy_turn_isolation(
            make_ctx('zero-canon'), env, True, namespace_dir=tmp_path / 'namespace',
        ) as result:
            isolation = cast(Any, result)
            home = Path(isolation.ephemeral_home)
            cwd = Path(isolation.ephemeral_cwd)
            assert home.is_relative_to(tmp_path / 'namespace')
            _assert_turn_contents(isolation, source, raw_settings)
            if fail_during_turn:
                raise TurnFailure('failure inside isolated turn')

    if fail_during_turn:
        with pytest.raises(TurnFailure, match='failure inside isolated turn'):
            run_turn()
    else:
        run_turn()
    assert home is not None
    assert cwd is not None
    assert not home.exists()
    assert not cwd.exists()
    assert json.loads(settings.read_text(encoding='utf-8')) == raw_settings


@pytest.mark.parametrize(('argv', 'expected'), [
    ('agy run', 'agy run'), ('agy --settings old.json run', 'agy run'),
    ('agy --settings=old.json run', 'agy run'),
    ('agy --settings one --settings=two --verbose', 'agy --verbose')])
def test_argv_replaces_settings_and_appends_flags(argv: str, expected: str) -> None:
    got = tuple(apply_agy_zero_canon_argv(argv.split(), FLAGS))
    assert got == (*expected.split(), *FLAGS)


def zero_canon(source: Path) -> Any:
    return prepare_agy_turn_isolation(make_ctx('zero-canon'), make_env(source), True)


@pytest.mark.parametrize('is_link', [False, True])
def test_zero_canon_rejects_missing_or_symlink_home(
    tmp_path: Path, is_link: bool,
) -> None:
    source = tmp_path / 'source'
    if is_link:
        seed_auth(tmp_path / 'real')
        source.symlink_to(tmp_path / 'real', target_is_directory=True)
    with pytest.raises(AgyIsolationError) as caught, zero_canon(source):
        pass
    assert_error(caught.value, 'zero_canon_home_failed', 502)


def test_zero_canon_rejects_leaked_canon_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / 'source'
    seed_auth(source)
    def leak(zc_home: Path, *_args: object, **_kwargs: object) -> None:
        zc_home.mkdir(parents=True, exist_ok=True)
        _ = (zc_home / AGY_CANON_FILE_NAMES[0]).write_text('x', encoding='utf-8')
    monkeypatch.setattr('core.agy_clean_home._seed_empty_layout', leak)
    with pytest.raises(AgyIsolationError) as caught, zero_canon(source):
        pass
    assert_error(caught.value, 'zero_canon_canon_file_present', 502)


def test_zero_canon_default_temp_root(tmp_path: Path) -> None:
    source = tmp_path / 'source'
    seed_auth(source)
    with zero_canon(source) as isolation:
        home, cwd = Path(str(isolation.ephemeral_home)), Path(str(isolation.ephemeral_cwd))
        assert home.is_dir() and cwd.is_dir()
    assert (home.exists(), cwd.exists()) == (False, False)


def test_standard_turn_normalizes_empty_cwd() -> None:
    for raw, expected in (('', None), ('/tmp/w', '/tmp/w')):
        with prepare_agy_turn_isolation(make_ctx('standard', raw), {}, True) as iso:
            assert iso.cwd == expected
