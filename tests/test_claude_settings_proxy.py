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

from core.stdio_resident import claude_settings_proxy as proxy_mod
from core.stdio_resident import codex_std_home as home
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.claude_rewriter_proxy import (
    ClaudeProxyPolicyError,
    ResolvedRewriter,
    RewriterRequest,
)
from core.stdio_resident.claude_std_isolation import apply_claude_std_isolation

UPSTREAM_PROXY_ENV = proxy_mod.UPSTREAM_PROXY_ENV
PROXY_ALLOWLIST_ENV = proxy_mod.PROXY_ALLOWLIST_ENV
_PROXY = "http://127.0.0.1:18080"
_OTHER_PROXY = "http://127.0.0.1:18081"
_ALLOWED = "127.0.0.1:18080"
_PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


@pytest.fixture(autouse=True)
def _isolate_bridge_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in (UPSTREAM_PROXY_ENV, PROXY_ALLOWLIST_ENV):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    for fn in ("disable_user_settings", "disable_slash_commands", "strict_mcp"):
        monkeypatch.setattr(home, f"is_claude_std_{fn}_enabled", lambda: False)


@pytest.fixture
def driver() -> ClaudeStreamJsonDriver:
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


def _host_settings(tmp_path: Path, text: str = "{}") -> Path:
    path = tmp_path / "host" / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    _ = path.write_text(text, encoding="utf-8")
    return path


def _host_base(source: Path) -> dict[str, str]:
    return {"HOME": str(source.parent.parent), "CLAUDE_CONFIG_DIR": str(source.parent)}


@pytest.mark.parametrize("value", [None, "", " \t "])
def test_unconfigured_proxy_is_noop(
    value: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    if value is not None:
        monkeypatch.setenv(UPSTREAM_PROXY_ENV, value)
    settings = {"env": ["untouched"]}
    assert proxy_mod.resolve_claude_settings_proxy_url() is None
    assert proxy_mod.claude_settings_proxy_sig() == ("", "")
    result = proxy_mod.apply_claude_settings_proxy(settings)
    assert result == settings and result is not settings

    def _fail_read(_: Path) -> bytes:
        pytest.fail("unexpected read")

    monkeypatch.setattr(proxy_mod, "read_regular_file_nofollow", _fail_read)
    path = tmp_path / "missing" / "settings.json"
    assert proxy_mod.sync_claude_settings_file_proxy(path) is False and not path.parent.exists()
    assert home.ensure_claude_std_proxy_overlay_file() is None
    argv = ["claude"]
    apply_claude_std_isolation(argv, {}, _has_flag)
    assert argv == ["claude"]


def test_override_preserves_other_settings_without_mutation() -> None:
    env = {**_expected_env("old"), "UNRELATED": "keep"}
    settings = {"env": env, "other": True}
    result = proxy_mod.apply_claude_settings_proxy(settings, {UPSTREAM_PROXY_ENV: f"  {_PROXY}  "}, {})
    assert result == {"env": {**_expected_env(_PROXY), "UNRELATED": "keep"}, "other": True}
    assert settings == {"env": {**_expected_env("old"), "UNRELATED": "keep"}, "other": True}
    assert result["env"] is not env


def test_stripped_base_env_uses_control_proxy_and_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, f" {_PROXY} ")
    monkeypatch.setenv(PROXY_ALLOWLIST_ENV, _ALLOWED)
    assert proxy_mod.resolve_claude_settings_proxy_url({}) == _PROXY
    assert proxy_mod.resolve_claude_settings_proxy_url({UPSTREAM_PROXY_ENV: ""}) == _PROXY
    base_env = {UPSTREAM_PROXY_ENV: _OTHER_PROXY}
    with pytest.raises(ClaudeProxyPolicyError, match="disallowed_proxy"):
        _ = proxy_mod.resolve_claude_settings_proxy_url(base_env)
    base_env[PROXY_ALLOWLIST_ENV] = "127.0.0.1:18081"
    assert proxy_mod.resolve_claude_settings_proxy_url(base_env) == _OTHER_PROXY


@pytest.mark.parametrize("blank", ["", " \t "])
def test_blank_child_proxy_falls_back_to_control(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, f" {_PROXY} ")
    monkeypatch.setenv(PROXY_ALLOWLIST_ENV, f" {_ALLOWED} ")
    assert proxy_mod.resolve_claude_settings_proxy_url({UPSTREAM_PROXY_ENV: blank}) == _PROXY
    assert proxy_mod.claude_settings_proxy_sig({UPSTREAM_PROXY_ENV: blank}) == proxy_mod.claude_settings_proxy_sig({})


@pytest.mark.parametrize("blank", ["", " \t "])
def test_blank_child_allowlist_keeps_control(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, _PROXY)
    monkeypatch.setenv(PROXY_ALLOWLIST_ENV, _ALLOWED)
    child = {UPSTREAM_PROXY_ENV: _OTHER_PROXY, PROXY_ALLOWLIST_ENV: blank}
    with pytest.raises(ClaudeProxyPolicyError, match="disallowed_proxy"):
        _ = proxy_mod.resolve_claude_settings_proxy_url(child)


@pytest.mark.parametrize(("proxy", "error"), [
    ("broken", "invalid_proxy_url"),
    ("socks5://127.0.0.1:1080", "unsupported_proxy_scheme"),
    (_OTHER_PROXY, "disallowed_proxy"),
])
def test_proxy_policy_cannot_be_bypassed_by_loopback_upstream(proxy: str, error: str) -> None:
    control = {
        UPSTREAM_PROXY_ENV: proxy, PROXY_ALLOWLIST_ENV: _ALLOWED, "BRIDGE_CLAUDE_P_PROXY_REQUIRE": "0",
        "BRIDGE_CLAUDE_P_UPSTREAM_HOST": "127.0.0.1", "BRIDGE_CLAUDE_P_UPSTREAM_SCHEME": "http",
    }
    with pytest.raises(ClaudeProxyPolicyError, match=error):
        _ = proxy_mod.resolve_claude_settings_proxy_url({}, control)


@pytest.mark.parametrize("payload", ["{", "[]", '{"env": []}', '{"env": {}, "x": NaN}'])
def test_bad_settings_are_rejected_without_rewrite(tmp_path: Path, payload: str) -> None:
    path = tmp_path / "settings.json"
    _ = path.write_text(payload, encoding="utf-8")
    with pytest.raises(ClaudeProxyPolicyError, match="invalid_claude_proxy_settings"):
        _ = proxy_mod.sync_claude_settings_file_proxy(path, {UPSTREAM_PROXY_ENV: _PROXY}, {})
    assert path.read_text(encoding="utf-8") == payload


def test_symlink_settings_are_rejected(tmp_path: Path) -> None:
    target, link = tmp_path / "target.json", tmp_path / "settings.json"
    _ = target.write_text("{}", encoding="utf-8")
    link.symlink_to(target)
    with pytest.raises(ClaudeProxyPolicyError, match="invalid_claude_proxy_settings"):
        _ = proxy_mod.sync_claude_settings_file_proxy(link, {UPSTREAM_PROXY_ENV: _PROXY}, {})
    assert link.is_symlink() and target.read_text(encoding="utf-8") == "{}"


def test_credentials_are_not_in_signature_or_error() -> None:
    proxy = "http://fake-user:fake-password@127.0.0.1:18081"
    env = {UPSTREAM_PROXY_ENV: f" {proxy} ", PROXY_ALLOWLIST_ENV: f" {_ALLOWED} "}
    expected = (hashlib.sha256(proxy.encode()).hexdigest(), hashlib.sha256(_ALLOWED.encode()).hexdigest())
    assert proxy_mod.claude_settings_proxy_sig(env, {}) == expected
    with pytest.raises(ClaudeProxyPolicyError) as error:
        _ = proxy_mod.resolve_claude_settings_proxy_url(env, {})
    assert "fake-user" not in str(error.value) and "fake-password" not in str(error.value)


def test_filtered_settings_update_without_host_settings_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _host_settings(tmp_path)
    base, before = _host_base(source), source.stat()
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
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size) and source.read_text() == "{}"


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
    assert home.ensure_claude_std_proxy_overlay_file() == overlay and path.stat().st_ino == original.st_ino


@pytest.mark.parametrize("flag", ["--settings", "--setting-sources"])
def test_standard_respects_explicit_settings(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, "broken")
    for argv, opts in ((["claude", f"{flag}=explicit"], {}), (["claude"], {flag: "explicit"})):
        expected = list(argv)
        apply_claude_std_isolation(argv, opts, _has_flag)
        assert argv == expected


@pytest.mark.parametrize("isolated", [False, True])
def test_standard_invalid_proxy_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated: bool,
) -> None:
    for k, v in _host_base(_host_settings(tmp_path)).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, "broken")
    with pytest.raises(ClaudeProxyPolicyError, match="invalid_proxy_url"):
        apply_claude_std_isolation(["claude"], {"disable_user_settings": isolated}, _has_flag)


@pytest.mark.parametrize("state", ["no_home", "missing", "corrupt", "symlink"])
def test_isolated_standard_enforces_proxy_without_valid_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: str,
) -> None:
    if state == "no_home":
        for k in ("HOME", "CLAUDE_CONFIG_DIR"):
            monkeypatch.delenv(k, raising=False)
    else:
        cfg = tmp_path / "host" / ".claude"
        cfg.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(cfg.parent))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
        if state == "corrupt":
            _ = (cfg / "settings.json").write_text("{", encoding="utf-8")
        elif state == "symlink":
            (cfg / "settings.json").symlink_to(tmp_path / "target.json")
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, _PROXY)
    argv, overlay = ["claude"], home.claude_std_proxy_overlay_path()
    apply_claude_std_isolation(argv, {"disable_user_settings": True}, _has_flag)
    assert argv == ["claude", "--setting-sources", "", "--settings", overlay]
    _assert_proxy_file(Path(overlay), _PROXY)
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, "broken")
    with pytest.raises(ClaudeProxyPolicyError, match="invalid_proxy_url"):
        apply_claude_std_isolation(["claude"], {"disable_user_settings": True}, _has_flag)


def test_proxy_snapshot_encoding_and_redaction() -> None:
    from core.stdio_resident import claude_settings_proxy as proxy

    env = {proxy.UPSTREAM_PROXY_ENV: "http://secret-user:secret-password@127.0.0.1:18080",
           proxy.PROXY_ALLOWLIST_ENV: "127.0.0.1:18080"}
    for key, code in ((proxy.UPSTREAM_PROXY_ENV, "invalid_proxy_url"),
                      (proxy.PROXY_ALLOWLIST_ENV, "invalid_proxy_policy")):
        for resolve in (proxy.resolve_claude_settings_proxy_snapshot, proxy.claude_settings_proxy_sig):
            with pytest.raises(proxy.ClaudeProxyPolicyError, match=f"^{code}$"):
                resolve({**env, key: "\ud800"}, {})
    snapshot = proxy.resolve_claude_settings_proxy_snapshot(env, {})
    assert snapshot is not None
    assert "secret-user" not in repr(snapshot) and "secret-password" not in repr(snapshot)
    assert proxy.claude_settings_proxy_sig({proxy.PROXY_ALLOWLIST_ENV: "127.0.0.1:18080"}, {}) == ("", "")


def _cycle3_host_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, mutate: bool) -> None:
    from unittest.mock import Mock

    from core.stdio_resident import claude_settings_proxy as proxy, codex_std_home as home

    src = tmp_path / "settings.json"
    if kind != "symlink":
        src.write_text("{}" if kind == "valid" else "{", encoding="utf-8")
    if kind in {"symlink", "overlay-link"}:
        target = tmp_path / "target.json"
        target.write_text("{}", encoding="utf-8")
        link = src if kind == "symlink" else tmp_path / "proxy-settings.json"
        link.symlink_to(target)
    monkeypatch.setattr(home, "_claude_settings_source", Mock(return_value=src))
    monkeypatch.setattr(home, "_stable_owned_dir", Mock(return_value=tmp_path))
    read = home.read_regular_file_nofollow

    def read_host(path: Path) -> bytes:
        if mutate and path == src:
            monkeypatch.setenv(proxy.UPSTREAM_PROXY_ENV, "")
        return read(path)

    monkeypatch.setattr(home, "read_regular_file_nofollow", read_host)


@pytest.mark.parametrize(("kind", "mode"), [
    ("corrupt", "unset"), ("corrupt", "blank"), ("corrupt", "proxy"),
    ("symlink", "unset"), ("symlink", "blank"), ("symlink", "proxy"),
    ("valid", "proxy"), ("overlay-link", "proxy"),
])
def test_host_settings_isolation_preserves_proxy_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, mode: str,
) -> None:
    import json
    from unittest.mock import Mock

    from core.stdio_resident import claude_settings_proxy as proxy, claude_std_isolation
    from core.stdio_resident import codex_std_home as home

    _cycle3_host_source(tmp_path, monkeypatch, kind, mode == "proxy" and kind in {"corrupt", "symlink"})
    url = "http://127.0.0.1:18080"
    monkeypatch.setenv(proxy.PROXY_ALLOWLIST_ENV, "127.0.0.1:18080")
    if mode == "unset":
        monkeypatch.delenv(proxy.UPSTREAM_PROXY_ENV, raising=False)
    else:
        monkeypatch.setenv(proxy.UPSTREAM_PROXY_ENV, url if mode == "proxy" else " \t")
    validate = Mock(wraps=proxy.resolve_rewriter_config)
    monkeypatch.setattr(proxy, "resolve_rewriter_config", validate)
    if kind == "valid":
        for _ in range(3):
            assert home.ensure_claude_std_filtered_settings_file() is not None
        assert validate.call_count == 3
        return
    argv = ["claude"]
    # Exercise the branch used for disable_user_settings=True.
    isolate = getattr(claude_std_isolation, "_isolated_user_settings")
    if kind == "overlay-link":
        with pytest.raises(proxy.ClaudeProxyPolicyError, match="^invalid_claude_proxy_settings$"):
            isolate(argv, False)
        return
    isolate(argv, False)
    if mode == "proxy":
        overlay = tmp_path / "proxy-settings.json"
        assert validate.call_count == 1
        assert json.loads(overlay.read_bytes())["env"]["HTTPS_PROXY"] == url
        assert argv == ["claude", "--setting-sources", "", "--settings", str(overlay)]
    else:
        assert argv == ["claude", "--setting-sources", ""]


def test_single_validation_and_strict_json_parity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = 0
    orig = proxy_mod.resolve_rewriter_config

    def _spy(request: RewriterRequest) -> ResolvedRewriter:
        nonlocal calls
        calls += 1
        return orig(request)

    monkeypatch.setattr(proxy_mod, "resolve_rewriter_config", _spy)
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, _PROXY)
    assert proxy_mod.sync_claude_settings_file_proxy(tmp_path / "settings.json") is True and calls == 1
    assert home.ensure_claude_std_proxy_overlay_file() == home.claude_std_proxy_overlay_path() and calls == 2
    source = _host_settings(tmp_path, '{"env": {}, "x": NaN}')
    with pytest.raises(ClaudeProxyPolicyError, match="invalid_claude_proxy_settings"):
        _ = home.ensure_claude_std_filtered_settings_file(_host_base(source))


def test_zero_canon_writes_private_settings_from_control_env(
    driver: ClaudeStreamJsonDriver, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    source, root = _host_settings(tmp_path), tmp_path / "isolated"
    root.mkdir()
    monkeypatch.setenv(UPSTREAM_PROXY_ENV, _PROXY)
    monkeypatch.setenv(PROXY_ALLOWLIST_ENV, _ALLOWED)
    _ = driver.build_zero_canon_env(_host_base(source), str(root))
    path = root / ".claude" / "settings.json"
    _assert_proxy_file(path, _PROXY)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_zero_canon_strips_overlay_only_before_delimiter(driver: ClaudeStreamJsonDriver) -> None:
    overlay = home.claude_std_proxy_overlay_path()
    tail = ["--", "--settings", overlay]
    argv = driver.build_zero_canon_argv(["claude", "--settings", overlay, *tail])
    split = argv.index("--")
    assert not _has_flag(argv[:split], "--settings") and argv[split:] == tail
