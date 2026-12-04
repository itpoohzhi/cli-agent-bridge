"""Детерминированные проверки токенов, single-flight и защиты транспорта."""

from __future__ import annotations

import json
import random
import re
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, OpenerDirector, ProxyHandler, Request

import pytest

from core import gopro_token_manager as token_module
from core.gopro_credentials import GoProCredentials
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.gopro_token_manager import (
    GigaChatTokenManager,
    GoProTokenError,
    NoRedirectHandler,
    build_secure_opener,
    filter_outbound_headers,
)


@pytest.fixture
def limits() -> GoProLimits:
    """Загружает эксплуатационные значения непосредственно из SSOT."""
    root = Path(__file__).resolve().parents[2]
    config = cast(
        "dict[str, object]",
        json.loads((root / "adapters/gigachat_gopro_defaults.json").read_text()),
    )
    manifest = (root / "providers.d/gigachat-corp.yaml").read_text()
    match = re.search(r"^\s+safety_cap_s:\s*([\d.]+)", manifest, re.MULTILINE)
    assert match is not None
    config["safety_cap_s"] = float(match.group(1))
    return load_gopro_limits(config)


@pytest.fixture
def manager(limits: GoProLimits) -> GigaChatTokenManager:
    """Использует фиктивные секреты; создание opener не обращается в сеть."""
    credentials = GoProCredentials("prod", "", "synthetic-user", "synthetic-secret")
    return GigaChatTokenManager(credentials, limits)


def test_refresh_margin_covers_request_and_token_fetch(limits: GoProLimits) -> None:
    assert limits.refresh_margin_s >= limits.safety_cap_s + limits.token_timeout_s


def test_concurrent_callers_share_one_fetch(
    monkeypatch: pytest.MonkeyPatch,
    manager: GigaChatTokenManager,
    limits: GoProLimits,
) -> None:
    """Все участники стартуют вместе; владелец обновления ждёт разрешения."""
    count = limits.max_concurrent_max
    barrier = threading.Barrier(count + 1)
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def fetch(self: GigaChatTokenManager) -> tuple[str, float]:
        del self
        calls.append("fetch")
        entered.set()
        assert release.wait(limits.token_timeout_s)
        return "shared-token", time.monotonic() + limits.safety_cap_s

    def caller() -> str:
        _ = barrier.wait(timeout=limits.token_timeout_s)
        return manager.get_token()

    monkeypatch.setattr(GigaChatTokenManager, "_fetch_once", fetch)
    with ThreadPoolExecutor(max_workers=count) as executor:
        futures = [executor.submit(caller) for _ in range(count)]
        try:
            _ = barrier.wait(timeout=limits.token_timeout_s)
            assert entered.wait(limits.token_timeout_s)
        finally:
            release.set()
        results = [future.result(timeout=limits.token_timeout_s) for future in futures]
    assert results == ["shared-token"] * count
    assert calls == ["fetch"]


def test_stale_unauthorized_cannot_invalidate_replacement(
    monkeypatch: pytest.MonkeyPatch,
    manager: GigaChatTokenManager,
    limits: GoProLimits,
) -> None:
    """Серия 401 старого токена инициирует ровно одно обновление."""
    tokens = iter(("old-token", "replacement-token"))
    calls: list[str] = []

    def fetch(self: GigaChatTokenManager) -> tuple[str, float]:
        del self
        token = next(tokens)
        calls.append(token)
        return token, time.monotonic() + limits.safety_cap_s

    monkeypatch.setattr(GigaChatTokenManager, "_fetch_once", fetch)
    old = manager.get_token()
    assert manager.invalidate_if_matches(old)
    assert manager.get_token() == "replacement-token"
    assert not manager.invalidate_if_matches(old)
    assert not manager.invalidate("")
    assert manager.get_token() == "replacement-token"
    assert calls == ["old-token", "replacement-token"]


def test_deadline_ignores_wall_clock_jump(
    monkeypatch: pytest.MonkeyPatch,
    manager: GigaChatTokenManager,
    limits: GoProLimits,
) -> None:
    """Настенные часы участвуют только в начальном преобразовании exp."""
    clock = {"wall": limits.safety_cap_s, "mono": limits.token_timeout_s}
    calls: list[str] = []
    opener = OpenerDirector()

    def open_token(request: Request, *, timeout: float) -> object:
        assert request.method == "POST"
        assert timeout == limits.token_timeout_s
        calls.append("token")
        from io import BytesIO

        expiry = clock["wall"] + limits.refresh_margin_s + limits.safety_cap_s
        return BytesIO(json.dumps({"tok": "clock-token", "exp": expiry}).encode())

    def _get_opener(_ca: str = "") -> OpenerDirector:
        return opener

    monkeypatch.setattr(opener, "open", open_token)
    monkeypatch.setattr(token_module, "build_secure_opener", _get_opener)
    monkeypatch.setattr(time, "time", lambda: clock["wall"])
    monkeypatch.setattr(time, "monotonic", lambda: clock["mono"])
    credentials = GoProCredentials("prod", "https://token.invalid", "user", "secret")
    manager = GigaChatTokenManager(credentials, limits)
    assert manager.get_token() == "clock-token"
    clock["wall"] += limits.max_response_bytes
    assert manager.get_token() == "clock-token"
    clock["wall"] = -clock["wall"]
    assert manager.get_token() == "clock-token"
    clock["mono"] += limits.safety_cap_s
    assert manager.get_token() == "clock-token"
    assert calls == ["token", "token"]


def test_retry_backoff_and_cooldown_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
    manager: GigaChatTokenManager,
    limits: GoProLimits,
) -> None:
    clock = [limits.token_timeout_s]
    attempts: list[str] = []
    sleeps: list[float] = []

    def fail(self: GigaChatTokenManager) -> tuple[str, float]:
        del self
        attempts.append("attempt")
        raise GoProTokenError("synthetic_transport_failure", retryable=True)

    monkeypatch.setattr(GigaChatTokenManager, "_fetch_once", fail)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(random, "random", lambda: float(1))
    with pytest.raises(GoProTokenError, match="synthetic_transport_failure"):
        _ = manager.get_token()
    assert len(attempts) == limits.token_retry_count
    expected: list[float] = []
    delay = limits.token_backoff_base_s
    for _ in range(limits.token_retry_count - 1):
        expected.append(delay)
        delay = min(limits.token_backoff_cap_s, delay + delay)
    assert sleeps == expected
    assert all(value <= limits.token_backoff_cap_s for value in sleeps)
    with pytest.raises(GoProTokenError, match="gopro_token_cooldown"):
        _ = manager.get_token()
    assert len(attempts) == limits.token_retry_count
    clock[0] += limits.token_cooldown_s
    with pytest.raises(GoProTokenError, match="synthetic_transport_failure"):
        _ = manager.get_token()
    assert len(attempts) == limits.token_retry_count + limits.token_retry_count


def test_token_endpoint_401_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, limits: GoProLimits
) -> None:
    """Неверные Basic credentials не запускают цикл повторной авторизации."""
    opener = OpenerDirector()
    calls: list[str] = []

    def unauthorized(request: Request, *, timeout: float) -> object:
        del timeout
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 401, "Unauthorized", None, None)

    def _get_opener(_ca: str = "") -> OpenerDirector:
        return opener

    monkeypatch.setattr(opener, "open", unauthorized)
    monkeypatch.setattr(token_module, "build_secure_opener", _get_opener)
    manager = GigaChatTokenManager(
        GoProCredentials("prod", "https://token.invalid", "user", "secret"), limits
    )
    with pytest.raises(GoProTokenError, match="gopro_token_http_401") as caught:
        _ = manager.get_token()
    assert not caught.value.retryable
    assert len(calls) == 1


def test_secure_opener_disables_environment_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет аргументы сборки, включая пустой ProxyHandler."""
    captured: list[object] = []

    def capture(*handlers: object) -> OpenerDirector:
        captured.extend(handlers)
        return OpenerDirector()

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.setattr(token_module, "build_opener", capture)
    _ = build_secure_opener()
    proxies = [item for item in captured if isinstance(item, ProxyHandler)]
    assert len(proxies) == 1
    assert cast("dict[str, str]", getattr(proxies[0], "proxies")) == {}
    handlers = [item for item in captured if isinstance(item, HTTPSHandler)]
    assert len(handlers) == 1
    context = cast("ssl.SSLContext", getattr(handlers[0], "_context"))
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert any(isinstance(item, NoRedirectHandler) for item in captured)


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_is_rejected(code: int) -> None:
    with pytest.raises(GoProTokenError, match=f"gopro_redirect_forbidden_{code}"):
        NoRedirectHandler().redirect_request(
            Request("https://source.invalid"), None, code, "", {}, "https://sink.invalid"
        )


def test_outbound_header_allowlist() -> None:
    allowed = {
        "Authorization": "Bearer synthetic",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Session-ID": "derived",
        "X-Request-ID": "request",
        "User-Agent": "synthetic",
    }
    headers = {**allowed, "Cookie": "private", "X-Review-Profile": "Zero-Canon"}
    assert filter_outbound_headers(headers) == allowed
