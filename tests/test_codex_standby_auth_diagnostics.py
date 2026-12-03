"""RED T-09: диагностика auth при падении handshake Codex standby (AD-009 / VER-009).

Контракт `core.codex_auth_diagnostics`:
`classify_codex_handshake_failure(stderr, auth_status) -> str` (`auth_expired`, `auth_missing`,
иначе класс без префикса `auth_`) и `redact_secrets(text) -> str`. Только синтетические JWT.
"""

from __future__ import annotations

import base64
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_EXP = 1_000.0
_REFRESH_SECRET = "refresh-synthetic-secret"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwt(claims: dict[str, Any]) -> str:
    header = _b64(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    return f"{header}.{_b64(json.dumps(claims).encode())}.{_b64(b'sig-synthetic')}"


def _tokens() -> dict[str, str]:
    return {
        "id_token": _jwt({"exp": _EXP}),
        "access_token": _jwt({"exp": _EXP}),
        "refresh_token": _REFRESH_SECRET,
    }


def test_expired_status_classified_as_auth_expired() -> None:
    from core import codex_auth_diagnostics as diag

    assert diag.classify_codex_handshake_failure("401 Unauthorized", "expired") == "auth_expired"


@pytest.mark.parametrize("status", ["missing", "no_tokens"])
def test_absent_credentials_classified_as_auth_missing(status: str) -> None:
    from core import codex_auth_diagnostics as diag

    assert diag.classify_codex_handshake_failure("", status) == "auth_missing"


def test_unknown_status_with_unrelated_stderr_is_not_auth_class() -> None:
    from core import codex_auth_diagnostics as diag

    result = diag.classify_codex_handshake_failure("connection reset by peer", "unknown")
    assert not result.startswith("auth_")


def test_classifier_output_never_leaks_jwt_from_stderr() -> None:
    from core import codex_auth_diagnostics as diag

    tokens = _tokens()
    stderr = f"401 Unauthorized token={tokens['access_token']} refresh={_REFRESH_SECRET}"
    result = diag.classify_codex_handshake_failure(stderr, "expired")
    redacted = diag.redact_secrets(stderr)
    for secret in (tokens["access_token"], tokens["id_token"], _REFRESH_SECRET):
        assert secret not in result
        assert secret not in redacted


class _FakeProc:
    pid = 4242
    proc = None

    def is_alive(self) -> bool:
        return True

    def terminate_gracefully(self, *, grace_s: float) -> bool:
        return True


class _FakeHandleFactory:
    @staticmethod
    def spawn(argv: list[str], cwd: str, env: dict[str, str]) -> _FakeProc:
        return _FakeProc()


def _adapter(mod: Any, env: dict[str, str], root: str) -> Any:
    driver = SimpleNamespace(run_handshake=lambda proc, timeout_s: False)
    adapter = object.__new__(mod.CodexStandbyAdapter)
    adapter._driver_factory = lambda: driver
    adapter._prepare = lambda profile, drv: (env, root, root)
    adapter._argv = lambda profile, drv: ["codex", "app-server"]
    return adapter


@pytest.mark.parametrize(
    ("write_auth", "expected"),
    [(True, "auth_expired"), (False, "auth_missing")],
)
def test_spawn_warm_handshake_failure_logs_sanitized_auth_class(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    write_auth: bool,
    expected: str,
) -> None:
    from core.stdio_resident import codex_standby_adapter as mod

    monkeypatch.setattr(mod, "ResidentProcessHandle", _FakeHandleFactory)
    root = tempfile.mkdtemp(prefix="zc-codex-")
    codex_home = Path(root) / ".codex"
    codex_home.mkdir()
    tokens = _tokens()
    if write_auth:
        (codex_home / "auth.json").write_text(json.dumps({"tokens": tokens}), encoding="utf-8")
    env = {"CODEX_HOME": str(codex_home)}
    adapter = _adapter(mod, env, root)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(RuntimeError, match="codex_standby_handshake_failed"):
        adapter.spawn_warm(object(), timeout_s=0.1)
    assert expected in caplog.text
    for secret in (*tokens.values(), _REFRESH_SECRET):
        assert secret not in caplog.text
    assert not Path(root).exists()
