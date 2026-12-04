"""RED T-09: санитизированный статус Codex auth (AD-009 / VER-009 / RISK-004).

Контракт, который должен появиться в `core.codex_auth_metadata`:
`inspect_codex_auth_status(codex_home, *, now_fn=time.time) -> CodexAuthStatus` с полями
`status` (missing|unreadable|malformed|no_tokens|expired|unknown), `authenticated` (bool)
и `account_plan` (кортеж `(account, plan)`). Статус никогда не содержит сырых токенов.
Только синтетические JWT: реальных секретов в тестах нет.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

import pytest

_EXP = 2_000_000_000.0
_ACCOUNT = "acct-synthetic"
_API_KEY = "sk-synthetic-not-a-real-key"
_REFRESH_SECRET = "refresh-synthetic-secret"
_STATUSES = {"missing", "unreadable", "malformed", "no_tokens", "expired", "unknown"}


@pytest.fixture(autouse=True)
def _no_env_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwt(claims: dict[str, Any]) -> str:
    header = _b64(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    return f"{header}.{_b64(json.dumps(claims).encode())}.{_b64(b'sig-synthetic')}"


def _tokens(exp: float | None) -> dict[str, Any]:
    auth_claims = {"chatgpt_account_id": _ACCOUNT, "chatgpt_plan_type": "plus"}
    base: dict[str, Any] = {"https://api.openai.com/auth": auth_claims}
    if exp is not None:
        base["exp"] = exp
    return {
        "id_token": _jwt(base),
        "access_token": _jwt({"exp": exp} if exp is not None else {}),
        "refresh_token": _REFRESH_SECRET,
        "account_id": _ACCOUNT,
    }


def _write_auth(home: Path, data: dict[str, Any]) -> Path:
    path = home / "auth.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _inspect(home: Path, now: float) -> Any:
    from core import codex_auth_metadata as meta

    return meta.inspect_codex_auth_status(home, now_fn=lambda: now)


def _state(result: Any) -> str:
    return str(getattr(result.status, "value", result.status))


def _secrets(tokens: dict[str, Any]) -> list[str]:
    return [tokens["id_token"], tokens["access_token"], tokens["refresh_token"]]


def test_missing_file_is_missing(tmp_path: Path) -> None:
    result = _inspect(tmp_path, _EXP)
    assert _state(result) == "missing"
    assert result.authenticated is False


def test_directory_instead_of_file_is_unreadable(tmp_path: Path) -> None:
    (tmp_path / "auth.json").mkdir()
    result = _inspect(tmp_path, _EXP)
    assert _state(result) == "unreadable"
    assert result.authenticated is False


def test_invalid_json_is_malformed(tmp_path: Path) -> None:
    (tmp_path / "auth.json").write_text("{not-json", encoding="utf-8")
    result = _inspect(tmp_path, _EXP)
    assert _state(result) == "malformed"
    assert result.authenticated is False


@pytest.mark.parametrize("data", [{}, {"tokens": {}}, {"OPENAI_API_KEY": None, "tokens": None}])
def test_without_tokens_is_no_tokens(tmp_path: Path, data: dict[str, Any]) -> None:
    _write_auth(tmp_path, data)
    result = _inspect(tmp_path, _EXP)
    assert _state(result) == "no_tokens"
    assert result.authenticated is False


def test_expired_jwt_is_expired(tmp_path: Path) -> None:
    _write_auth(tmp_path, {"tokens": _tokens(_EXP)})
    result = _inspect(tmp_path, _EXP + 10)
    assert _state(result) == "expired"
    assert result.authenticated is False


def test_future_exp_is_unknown_not_authenticated(tmp_path: Path) -> None:
    _write_auth(tmp_path, {"tokens": _tokens(_EXP)})
    result = _inspect(tmp_path, _EXP - 10)
    assert _state(result) == "unknown"
    assert result.authenticated is False


def test_jwt_without_exp_is_unknown_not_authenticated(tmp_path: Path) -> None:
    _write_auth(tmp_path, {"tokens": _tokens(None)})
    result = _inspect(tmp_path, _EXP)
    assert _state(result) == "unknown"
    assert result.authenticated is False
    assert _state(result) in _STATUSES


def test_clock_crossing_exp_recomputes_without_file_change(tmp_path: Path) -> None:
    path = _write_auth(tmp_path, {"tokens": _tokens(_EXP)})
    clock = {"now": _EXP - 100}
    from core import codex_auth_metadata as meta

    first = meta.inspect_codex_auth_status(tmp_path, now_fn=lambda: clock["now"])
    before = os.stat(path)
    clock["now"] = _EXP + 100
    second = meta.inspect_codex_auth_status(tmp_path, now_fn=lambda: clock["now"])
    after = os.stat(path)
    assert (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)
    assert _state(first) == "unknown"
    assert _state(second) == "expired"


def test_status_never_contains_raw_tokens(tmp_path: Path) -> None:
    tokens = _tokens(_EXP)
    _write_auth(tmp_path, {"tokens": tokens})
    for now in (_EXP - 10, _EXP + 10):
        result = _inspect(tmp_path, now)
        rendered = [repr(result), str(result), f"{result}"]
        for secret in _secrets(tokens):
            assert all(secret not in text for text in rendered)


def test_account_plan_tuple_compatibility(tmp_path: Path) -> None:
    _write_auth(tmp_path, {"tokens": _tokens(_EXP)})
    result = _inspect(tmp_path, _EXP - 10)
    assert tuple(result.account_plan) == (_ACCOUNT, "plus")


def test_api_key_in_auth_file_stays_valid_and_masked(tmp_path: Path) -> None:
    _write_auth(tmp_path, {"OPENAI_API_KEY": _API_KEY})
    result = _inspect(tmp_path, _EXP)
    assert result.authenticated is True
    assert _API_KEY not in repr(result)
    assert _API_KEY not in str(result)


def test_env_api_key_without_auth_file_stays_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", _API_KEY)
    result = _inspect(tmp_path, _EXP)
    assert result.authenticated is True
    assert _API_KEY not in repr(result)


@pytest.mark.parametrize("text", ["codex auth expired", "codex not logged in"])
def test_policy_recognizes_sanitized_auth_markers(text: str) -> None:
    from core.codex_zero_canon_policy import credential_unavailable_text

    assert credential_unavailable_text(text) is True


def test_policy_does_not_flag_unrelated_text() -> None:
    from core.codex_zero_canon_policy import credential_unavailable_text

    assert credential_unavailable_text("connection reset by peer") is False
