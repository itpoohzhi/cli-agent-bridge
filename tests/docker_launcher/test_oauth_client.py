import importlib
import json
import sys
from pathlib import Path
from unittest.mock import Mock
from urllib.request import ProxyHandler

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bridges" / "agy-bridge" / "docker_launcher"))
oauth_client = importlib.import_module("agy_docker.oauth_client")


@pytest.mark.parametrize("source", ["override", "root", "js"])
def test_oauth_client_resolution(tmp_path, monkeypatch, source):
    for name in ("AGY_OAUTH_CLIENT_FILE", "AGY_OAUTH_CLIENT_ID", "AGY_OAUTH_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "AGY_REAL_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    root, path = tmp_path / "auth", tmp_path / "auth/oauth-client.json"
    if source == "override":
        path = tmp_path / "explicit.json"
        monkeypatch.setenv("AGY_OAUTH_CLIENT_FILE", str(path))
    if source == "js":
        path = tmp_path / ".dsh/profiles/desktop/node_modules/dsh-plugin-subscriptions/lib/providers/antigravity-oauth-client.js"
        path.parent.mkdir(parents=True)
        path.write_text('ANTIGRAVITY_DEFAULT_CLIENT_ID = "regex-id";\n'
                        'ANTIGRAVITY_DEFAULT_CLIENT_SECRET = "regex-secret";', encoding="utf-8")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"client_id": "regex-id", "client_secret": "regex-secret"}), encoding="utf-8")
    assert oauth_client.resolve_oauth_client({}, auth_root=root) == ("regex-id", "regex-secret")


@pytest.mark.parametrize(("url", "port", "expected"), [
    ("http://127.0.0.1:8080/token", "8899", {}),
    ("https://oauth.example/token", "8899", dict.fromkeys(("http", "https"), "http://127.0.0.1:8899")),
    ("https://oauth.example/token", "", dict.fromkeys(("http", "https"), "http://proxy.example:8123"))])
def test_oauth_opener_proxy_selection(monkeypatch, url, port, expected):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY",
                 "all_proxy", "NO_PROXY", "no_proxy", "AGY_PROXY_PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGY_PROXY_PORT" if port else "HTTPS_PROXY", port or "http://proxy.example:8123")
    build = Mock()
    monkeypatch.setattr(oauth_client.urllib.request, "build_opener", build)
    assert oauth_client.oauth_opener(url) is build.return_value
    handler, = build.call_args.args
    assert isinstance(handler, ProxyHandler) and getattr(handler, "proxies") == expected


def test_oauth_opener_ignores_legacy_10820_and_uses_egress_env() -> None:
    import os
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    with TemporaryDirectory() as directory:
        executable = Path(directory) / "agy-egress-env"
        executable.write_text(
            "#!/bin/sh\nprintf '%s\\n' '{\"front_alive\":true,\"front_port\":20920}'\n",
            encoding="utf-8",
        )
        executable.chmod(0o755)
        with patch.dict(os.environ, {
            "AGY_PROXY_PORT": "10820",
            "HTTPS_PROXY": "http://127.0.0.1:10820",
            "AGY_EGRESS_ENV_BIN": str(executable),
        }, clear=True):
            opener = oauth_client.oauth_opener("https://example.com")
        handlers = [handler for handler in opener.handlers if isinstance(handler, ProxyHandler)]
        assert len(handlers) == 1
        assert getattr(handlers[0], "proxies") == {
            "http": "http://127.0.0.1:20920",
            "https": "http://127.0.0.1:20920",
        }


def test_oauth_opener_fail_closed_without_egress_env() -> None:
    import os
    from unittest.mock import patch

    with patch.dict(os.environ, {
        "AGY_EGRESS_ENV_BIN": "/nonexistent/agy-egress-env",
    }, clear=True):
        with pytest.raises(RuntimeError):
            oauth_client.oauth_opener("https://example.com")


def test_resolve_live_proxy_uses_egress_env_and_rejects_legacy() -> None:
    from tempfile import TemporaryDirectory

    egress = importlib.import_module("agy_docker.egress")

    with TemporaryDirectory() as directory:
        home = Path(directory)
        executable = home / "agy-egress-env"
        executable.write_text(
            "#!/bin/sh\nprintf '%s\\n' '{\"front_alive\":true,\"front_port\":20920}'\n",
            encoding="utf-8",
        )
        executable.chmod(0o755)
        env = {"AGY_EGRESS_ENV_BIN": str(executable)}
        assert egress.resolve_live_proxy(env, home, use_proxy=True) == (
            "http://host.docker.internal:20920"
        )
        env["AGY_LIVE_PROXY"] = "http://host.docker.internal:10820"
        with pytest.raises(RuntimeError, match="AGY_LIVE_PROXY uses a legacy leased port"):
            egress.resolve_live_proxy(env, home, use_proxy=True)
        assert egress.resolve_live_proxy(env, home, use_proxy=False) == ""
        assert egress.resolve_live_proxy(
            {"AGY_EGRESS_ENV_BIN": "/nonexistent/agy-egress-env"}, home, use_proxy=False,
        ) == ""
