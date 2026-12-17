"""Unit-тесты read-only ридера метаданных auth.json (REQ-003, VER-003).

Только синтетические JWT и tmp_path: боевой ~/.codex/auth.json не читается.
"""

from __future__ import annotations

import base64
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core.codex_auth_metadata import CodexAuthMetadataCache, get_codex_auth_metadata

_AUTH_CLAIM = "https://api.openai.com/auth"
_RAW_ID = "raw-id-token-secret-001"
_RAW_ACCESS = "raw-access-token-secret-002"
_RAW_REFRESH = "raw-refresh-token-secret-003"
_RAW_API_KEY = "sk-raw-secret-004"


def _jwt(payload: dict[str, object]) -> str:
    """Синтетический JWT: ридер декодирует только 2-й сегмент."""
    raw = json.dumps(payload).encode()
    segment = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"synthetic-header.{segment}.synthetic-signature"


def _plan_jwt(plan: str) -> str:
    return _jwt({_AUTH_CLAIM: {"chatgpt_plan_type": plan}})


def _write_auth(path: Path, tokens: dict[str, object]) -> Path:
    _ = path.write_text(json.dumps({"tokens": tokens}), encoding="utf-8")
    return path


def _auth(tmp_path: Path, tokens: dict[str, object]) -> Path:
    return _write_auth(tmp_path / "auth.json", tokens)


def test_direct_account_and_nested_plan(tmp_path: Path) -> None:
    tokens = {"account_id": "acc-direct", "id_token": _plan_jwt("plus")}
    path = _auth(tmp_path, tokens)
    assert CodexAuthMetadataCache().get_metadata(path) == ("acc-direct", "plus")


def test_top_level_account_and_plan_claims(tmp_path: Path) -> None:
    payload = {"chatgpt_account_id": "acc-top", "chatgpt_plan_type": "pro"}
    path = _auth(tmp_path, {"id_token": _jwt(payload)})
    assert CodexAuthMetadataCache().get_metadata(path) == ("acc-top", "pro")


def test_account_from_nested_jwt_claim(tmp_path: Path) -> None:
    claims = {"chatgpt_account_id": "acc-jwt", "chatgpt_plan_type": "team"}
    path = _auth(tmp_path, {"id_token": _jwt({_AUTH_CLAIM: claims})})
    assert CodexAuthMetadataCache().get_metadata(path) == ("acc-jwt", "team")


def test_direct_account_wins_over_jwt(tmp_path: Path) -> None:
    payload = {"chatgpt_account_id": "acc-jwt", "chatgpt_plan_type": "plus"}
    tokens = {"account_id": "acc-direct", "id_token": _jwt(payload)}
    path = _auth(tmp_path, tokens)
    assert CodexAuthMetadataCache().get_metadata(path) == ("acc-direct", "plus")


@pytest.mark.parametrize("id_token", [None, "broken.jwt"])
def test_fallback_to_access_token(tmp_path: Path, id_token: str | None) -> None:
    claims = {"chatgpt_account_id": "acc-a", "chatgpt_plan_type": "plus"}
    tokens: dict[str, object] = {"access_token": _jwt({_AUTH_CLAIM: claims})}
    if id_token is not None:
        tokens["id_token"] = id_token
    path = _auth(tmp_path, tokens)
    assert CodexAuthMetadataCache().get_metadata(path) == ("acc-a", "plus")


def test_cache_hit_skips_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = {"account_id": "acc-a", "id_token": _plan_jwt("plus")}
    path = _auth(tmp_path, tokens)
    cache = CodexAuthMetadataCache()
    reads: list[Path] = []
    original = Path.read_text

    def spy(self: Path, *args: object, **kwargs: object) -> str:
        reads.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    assert cache.get_metadata(path) == ("acc-a", "plus")
    assert cache.get_metadata(path) == ("acc-a", "plus")
    assert reads == [path]
    status = os.stat(path)
    key = (status.st_mtime_ns, status.st_size, status.st_ino)
    cached_key, cached = cache._cache[path]  # pyright: ignore[reportPrivateUsage]
    assert cached_key == key
    assert (cached.account, cached.plan) == ("acc-a", "plus")


def test_cache_refresh_on_mtime_change(tmp_path: Path) -> None:
    path = _auth(tmp_path, {"account_id": "acc-a"})
    cache = CodexAuthMetadataCache()
    assert cache.get_metadata(path) == ("acc-a", None)
    _ = _write_auth(path, {"account_id": "acc-b"})  # тот же размер, иное содержимое
    status = os.stat(path)
    os.utime(path, ns=(status.st_atime_ns, status.st_mtime_ns + 1_000_000_000))
    assert cache.get_metadata(path) == ("acc-b", None)


def test_fail_open_missing_file(tmp_path: Path) -> None:
    result = CodexAuthMetadataCache().get_metadata(tmp_path / "absent.json")
    assert result == (None, None)


@pytest.mark.parametrize("body", ["{broken json", "[1, 2]", '"text"', "null"])
def test_fail_open_bad_payload(tmp_path: Path, body: str) -> None:
    path = tmp_path / "auth.json"
    _ = path.write_text(body, encoding="utf-8")
    assert CodexAuthMetadataCache().get_metadata(path) == (None, None)


def test_fail_open_broken_jwt(tmp_path: Path) -> None:
    tokens = {"id_token": "%%%.!!!!.###", "access_token": "x"}
    path = _auth(tmp_path, tokens)
    assert CodexAuthMetadataCache().get_metadata(path) == (None, None)


def test_no_raw_tokens_in_cache_or_result(tmp_path: Path) -> None:
    tokens = {
        "account_id": "acc-safe",
        "id_token": _RAW_ID,
        "access_token": _RAW_ACCESS,
        "refresh_token": _RAW_REFRESH,
        "OPENAI_API_KEY": _RAW_API_KEY,
    }
    cache = CodexAuthMetadataCache()
    result = cache.get_metadata(_auth(tmp_path, tokens))
    assert result == ("acc-safe", None)
    dumped = repr(cache._cache) + repr(result)  # pyright: ignore[reportPrivateUsage]
    for secret in (_RAW_ID, _RAW_ACCESS, _RAW_REFRESH, _RAW_API_KEY):
        assert secret not in dumped


def test_parallel_calls_are_safe(tmp_path: Path) -> None:
    tokens = {"account_id": "acc-t", "id_token": _plan_jwt("plus")}
    path = _auth(tmp_path, tokens)
    cache = CodexAuthMetadataCache()
    barrier = threading.Barrier(8)

    def worker() -> tuple[str | None, str | None]:
        _ = barrier.wait(timeout=10)
        return cache.get_metadata(path)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(worker) for _ in range(64)]
        results = [future.result() for future in futures]
    assert results == [("acc-t", "plus")] * 64


def test_default_path_and_singleton(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _ = _auth(tmp_path, {"account_id": "acc-env"})
    assert CodexAuthMetadataCache().get_metadata() == ("acc-env", None)
    assert get_codex_auth_metadata() == ("acc-env", None)
    explicit = _write_auth(tmp_path / "other.json", {"account_id": "acc-ctor"})
    cache = CodexAuthMetadataCache(default_path=explicit)
    assert cache.get_metadata() == ("acc-ctor", None)
    assert get_codex_auth_metadata(str(explicit)) == ("acc-ctor", None)


@pytest.mark.parametrize("codex_home", ["", "  "])
def test_blank_codex_home_falls_back_to_home_dot_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codex_home: str
) -> None:
    """F-012: пустой/пробельный CODEX_HOME не должен адресовать ./auth.json в cwd."""
    home = tmp_path / "home"
    dot_codex = home / ".codex"
    dot_codex.mkdir(parents=True)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    _ = _auth(cwd, {"account_id": "acc-cwd-decoy"})
    _ = _auth(dot_codex, {"account_id": "acc-home"})
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("CODEX_HOME", codex_home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert CodexAuthMetadataCache().get_metadata() == ("acc-home", None)
