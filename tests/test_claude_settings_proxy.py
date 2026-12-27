# pyright: strict
"""Verify proxy policy and settings propagation without starting Claude or a proxy."""

from __future__ import annotations

import hashlib
import json
import stat
import tempfile
from pathlib import Path
from typing import cast

import pytest

from core.stdio_resident import codex_std_home as home
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.claude_rewriter_proxy import ClaudeProxyPolicyError
from core.stdio_resident.claude_settings_proxy import (
    PROXY_ALLOWLIST_ENV,
    UPSTREAM_PROXY_ENV,
    apply_claude_settings_proxy,
    claude_settings_proxy_sig,
    resolve_claude_settings_proxy_url,
    sync_claude_settings_file_proxy,
)
from core.stdio_resident.claude_std_isolation import apply_claude_std_isolation

_PROXY = "http://127.0.0.1:18080"
_OTHER_PROXY = "http://127.0.0.1:18081"
_ALLOWED = "127.0.0.1:18080"
_PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


@pytest.fixture(autouse=True)
def _isolate_bridge_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in (UPSTREAM_PROXY_ENV, PROXY_ALLOWLIST_ENV):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(home, "is_claude_std_disable_user_settings_enabled", lambda: False)
    monkeypatch.setattr(home, "is_claude_std_disable_slash_commands_enabled", lambda: False)
    monkeypatch.setattr(home, "is_claude_std_strict_mcp_enabled", lambda: False)


@pytest.fixture
def driver() -> ClaudeStreamJsonDriver:
    # These builders use no initialized driver state.
    return ClaudeStreamJsonDriver.__new__(ClaudeStreamJsonDriver)


def _has_flag(argv: list[str], flag: str) -> bool:
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in argv)


def _expected_env(proxy: str) -> dict[str, str]:
    return dict.fromkeys(_PROXY_KEYS, proxy)


def _assert_proxy_file(path: Path, proxy: str) -> None:
    data: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    env = cast("dict[str, object]", data)["env"]
    assert isinstance(env, dict)
    assert {key: cast("dict[str, object]", env)[key] for key in _PROXY_KEYS} == _expected_env(proxy)


def _host_settings(tmp_path: Path) -> Path:
    path = tmp_path / "host" / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    _ = path.write_text("{}", encoding="utf-8")
    return path


@pytest.mark.parametrize("value", [None, "", " \t "])
def test_unconfigured_proxy_is_noop(
    value: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    if value is not None:
        monkeypatch.setenv(UPSTREAM_PROXY_ENV, value)
    settings = {"env": ["untouched"]}
    assert resolve_claude_settings_proxy_url() is None
    assert claude_settings_proxy_sig() == ("", "")
    result = apply_claude_settings_proxy(settings)
    assert result == settings and result is not settings

    def _fail_read(_: Path) -> bytes:
        pytest.fail("unexpected read")

    monkeypatch.setattr("core.stdio_resident.claude_settings_proxy.read_regular_file_nofollow", _fail_read)
    path = tmp_path / "missing" / "settings.json"
    assert sync_claude_settings_file_proxy(path) is False
    assert not path.parent.exists()
    assert home.ensure_claude_std_proxy_overlay_file() is None
    argv = ["claude"]
    apply_claude_std_isolation(argv, {}, _has_flag)
    assert argv == ["claude"]


def test_override_preserves_other_settings_without_mutation() -> None:
    env = {**_expected_env("old"), "UNRELATED": "keep"}
    settings = {"env": env, "other": True}
    result = apply_claude_settings_proxy(settings, {UPSTREAM_PROXY_ENV: f"  {_PROXY}  "}, {})
    assert result == {"env": {**_expected_env(_PROXY), "UNRELATED": "keep"}, "other": True}
    assert settings == {"env": {**_expected_env("old"), "UNRELATED": "keep"}, "other": True}
    assert result["env"] is not env


def test_stripped_base_env_uses_control_proxy_and_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, f" {_PROXY} ")
    monkeypatch.setenv(PROXY_ALLOWLIST_ENV, _ALLOWED)
    assert resolve_claude_settings_proxy_url({}) == _PROXY
    assert resolve_claude_settings_proxy_url({UPSTREAM_PROXY_ENV: ""}) == _PROXY
    base_env = {UPSTREAM_PROXY_ENV: _OTHER_PROXY}
    with pytest.raises(ClaudeProxyPolicyError, match="disallowed_proxy"):
        _ = resolve_claude_settings_proxy_url(base_env)
    base_env[PROXY_ALLOWLIST_ENV] = "127.0.0.1:18081"
    assert resolve_claude_settings_proxy_url(base_env) == _OTHER_PROXY


@pytest.mark.parametrize(("proxy", "error"), [
    ("broken", "invalid_proxy_url"),
    ("socks5://127.0.0.1:1080", "unsupported_proxy_scheme"),
    (_OTHER_PROXY, "disallowed_proxy"),
])
def test_proxy_policy_cannot_be_bypassed_by_loopback_upstream(proxy: str, error: str) -> None:
    control = {
        UPSTREAM_PROXY_ENV: proxy,
        PROXY_ALLOWLIST_ENV: _ALLOWED,
        "BRIDGE_CLAUDE_P_UPSTREAM_HOST": "127.0.0.1",
        "BRIDGE_CLAUDE_P_UPSTREAM_SCHEME": "http",
        "BRIDGE_CLAUDE_P_PROXY_REQUIRE": "0",
    }
    with pytest.raises(ClaudeProxyPolicyError, match=error):
        _ = resolve_claude_settings_proxy_url({}, control)


@pytest.mark.parametrize("payload", ["{", "[]", '{"env": []}', '{"env": {}, "x": NaN}'])
def test_bad_settings_are_rejected_without_rewrite(tmp_path: Path, payload: str) -> None:
    path = tmp_path / "settings.json"
    _ = path.write_text(payload, encoding="utf-8")
    with pytest.raises(ClaudeProxyPolicyError, match="invalid_claude_proxy_settings"):
        _ = sync_claude_settings_file_proxy(path, {UPSTREAM_PROXY_ENV: _PROXY}, {})
    assert path.read_text(encoding="utf-8") == payload


def test_symlink_settings_are_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    _ = target.write_text("{}", encoding="utf-8")
    link = tmp_path / "settings.json"
    link.symlink_to(target)
    with pytest.raises((ClaudeProxyPolicyError, OSError)):
        _ = sync_claude_settings_file_proxy(link, {UPSTREAM_PROXY_ENV: _PROXY}, {})
    assert link.is_symlink()
    assert target.read_text(encoding="utf-8") == "{}"


def test_credentials_are_not_in_signature_or_error() -> None:
    proxy = "http://fake-user:fake-password@127.0.0.1:18081"
    env = {UPSTREAM_PROXY_ENV: f" {proxy} ", PROXY_ALLOWLIST_ENV: f" {_ALLOWED} "}
    assert claude_settings_proxy_sig(env, {}) == (
        hashlib.sha256(proxy.encode("utf-8")).hexdigest(),
        hashlib.sha256(_ALLOWED.encode("utf-8")).hexdigest(),
    )
    with pytest.raises(ClaudeProxyPolicyError) as error:
        _ = resolve_claude_settings_proxy_url(env, {})
    assert "fake-user" not in str(error.value)
    assert "fake-password" not in str(error.value)


def test_filtered_settings_update_without_host_settings_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _host_settings(tmp_path)
    base = {"HOME": str(source.parent.parent), "CLAUDE_CONFIG_DIR": str(source.parent)}
    before = source.stat()
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, _PROXY)
    path = home.ensure_claude_std_filtered_settings_file(base)
    assert path is not None
    _assert_proxy_file(Path(path), _PROXY)
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, _OTHER_PROXY)
    assert home.ensure_claude_std_filtered_settings_file(base) == path
    _assert_proxy_file(Path(path), _OTHER_PROXY)
    monkeypatch.setenv(PROXY_ALLOWLIST_ENV, _ALLOWED)
    with pytest.raises(ClaudeProxyPolicyError, match="disallowed_proxy"):
        _ = home.ensure_claude_std_filtered_settings_file(base)
    _assert_proxy_file(Path(path), _OTHER_PROXY)
    after = source.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert source.read_text(encoding="utf-8") == "{}"


def test_standard_adds_only_proxy_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, _PROXY)
    argv = ["claude"]
    apply_claude_std_isolation(argv, {}, _has_flag)
    overlay = home.claude_std_proxy_overlay_path()
    assert argv == ["claude", "--settings", overlay]
    path = Path(overlay)
    _assert_proxy_file(path, _PROXY)
    original = path.stat()
    assert stat.S_IMODE(original.st_mode) == 0o600
    assert home.ensure_claude_std_proxy_overlay_file() == overlay
    assert path.stat().st_ino == original.st_ino


@pytest.mark.parametrize("flag", ["--settings", "--setting-sources"])
def test_standard_respects_explicit_settings(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, "broken")
    argv = ["claude", f"{flag}=explicit"]
    apply_claude_std_isolation(argv, {}, _has_flag)
    assert argv == ["claude", f"{flag}=explicit"]
    argv = ["claude"]
    apply_claude_std_isolation(argv, {flag: "explicit"}, _has_flag)
    assert argv == ["claude"]


@pytest.mark.parametrize("isolated", [False, True])
def test_standard_invalid_proxy_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated: bool,
) -> None:
    source = _host_settings(tmp_path)
    monkeypatch.setenv("HOME", str(source.parent.parent))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(source.parent))
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, "broken")
    with pytest.raises(ClaudeProxyPolicyError, match="invalid_proxy_url"):
        apply_claude_std_isolation(["claude"], {"disable_user_settings": isolated}, _has_flag)


def test_zero_canon_writes_private_settings_from_control_env(
    driver: ClaudeStreamJsonDriver, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    source = _host_settings(tmp_path)
    base = {"HOME": str(source.parent.parent), "CLAUDE_CONFIG_DIR": str(source.parent)}
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, _PROXY)
    monkeypatch.setenv(PROXY_ALLOWLIST_ENV, _ALLOWED)
    root = tmp_path / "isolated"
    root.mkdir()
    _ = driver.build_zero_canon_env(base, str(root))
    path = root / ".claude" / "settings.json"
    _assert_proxy_file(path, _PROXY)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_zero_canon_strips_overlay_only_before_delimiter(driver: ClaudeStreamJsonDriver) -> None:
    overlay = home.claude_std_proxy_overlay_path()
    tail = ["--", "--settings", overlay]
    argv = driver.build_zero_canon_argv(["claude", "--settings", overlay, *tail])
    split = argv.index("--")
    assert not _has_flag(argv[:split], "--settings")
    assert argv[split:] == tail
