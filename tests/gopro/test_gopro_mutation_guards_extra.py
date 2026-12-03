"""Дополнительные мутационные тесты граничных проверок GoPro v2 адаптера."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import adapters.gigachat_gopro_adapter as gopro_adapter_mod
from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from core.gopro_codec_options import GoProRequestError, build_gopro_request
from core.gopro_credentials import GoProCredentials, check_readiness, load_gopro_credentials
from core.gopro_errors import (
    is_censor_marker,
    map_transport_failure,
    map_upstream_status,
    presend_concurrency_error,
    presend_transport_error,
    request_body_too_large,
    response_body_too_large,
    upstream_invalid_response,
    upstream_response_filter,
)
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.url_origin_policy import (
    AllowlistPolicyError,
    base_url_allowed,
    host_matches_allowlist,
    loopback_origin_valid,
    parse_allow_entries,
    remote_https_origin_valid,
)

_HOST = "https://gigachat.sberdevices.ru"
_ALLOW: list[dict[str, object]] = [
    {"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443, "path_prefix": "/"}
]
_DEFAULTS_PATH = Path(__file__).resolve().parents[2] / "adapters" / "gigachat_gopro_defaults.json"


def _base_config() -> dict[str, object]:
    """Полная валидная конфигурация GoProLimits из SSOT-файла defaults."""
    raw = json.loads(_DEFAULTS_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    raw["safety_cap_s"] = 1800.0
    return raw


@pytest.fixture()
def limits() -> GoProLimits:
    """Базовые лимиты для дополнительных мутационных проверок."""
    return load_gopro_limits(_base_config())


def test_url_origin_policy_allowlist_and_parse_edges() -> None:
    """Политика URL: некорректные URL в host_matches_allowlist и parse_allow_entries."""
    assert not host_matches_allowlist("https://u:p@gigachat.sberdevices.ru/v2", _ALLOW)
    assert not host_matches_allowlist("https://gigachat.sberdevices.ru/v2?q=1", _ALLOW)
    assert not host_matches_allowlist("https://gigachat.sberdevices.ru:99999/v2", _ALLOW)
    assert not host_matches_allowlist("https://gigachat.sberdevices.ru/v2", [])
    assert host_matches_allowlist("https://gigachat.sberdevices.ru/v2/chat", _ALLOW)

    assert parse_allow_entries(None, remote_https_allowed=True, env_remote_enabled=False) == []
    with pytest.raises(AllowlistPolicyError, match="provider_manifest_invalid"):
        _ = parse_allow_entries("not-a-list", remote_https_allowed=True, env_remote_enabled=False)
    with pytest.raises(AllowlistPolicyError, match="provider_manifest_invalid"):
        _ = parse_allow_entries(["bad"], remote_https_allowed=True, env_remote_enabled=False)
    with pytest.raises(AllowlistPolicyError, match="provider_manifest_invalid"):
        _ = parse_allow_entries(
            [{"scheme": "https", "host": "a.test", "port": True, "path_prefix": "/"}],
            remote_https_allowed=True,
            env_remote_enabled=False,
        )
    with pytest.raises(AllowlistPolicyError) as err_plain:
        _ = parse_allow_entries(
            [{"scheme": "http", "host": "remote.test", "port": 80, "path_prefix": "/"}],
            remote_https_allowed=False,
            env_remote_enabled=False,
        )
    assert "provider_allowlist_remote_forbidden" in err_plain.value.slugs
    assert "provider_allowlist_plaintext_remote" in err_plain.value.slugs


def test_url_origin_policy_base_loopback_and_remote_checks() -> None:
    """Политика URL: base_url_allowed, loopback_origin_valid и remote_https_origin_valid."""
    assert not base_url_allowed("unknown_kind", "http://127.0.0.1:9882")
    assert not base_url_allowed("gigachat_gopro", "")
    assert not base_url_allowed("gigachat_gopro", _HOST, remote_https_allowed=False)
    assert base_url_allowed("gigachat_gopro", _HOST, remote_https_allowed=True)
    assert not loopback_origin_valid("ftp://127.0.0.1:9882")
    assert not loopback_origin_valid("http://127.0.0.1:9882?x=1")
    assert not remote_https_origin_valid("http://gigachat.sberdevices.ru")
    assert not remote_https_origin_valid("https://u:p@gigachat.sberdevices.ru")
    assert not remote_https_origin_valid("https://gigachat.sberdevices.ru#frag")
    assert remote_https_origin_valid("https://gigachat.sberdevices.ru")


def test_adapter_resolve_settings_bridge_and_manifest_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Адаптер: отказ при отсутствии секции bridge в манифесте и при невалидном config."""
    fake_bundle = SimpleNamespace(
        manifests=[SimpleNamespace(provider_id="gopro-nobridge", transport=SimpleNamespace(bridge=None))]
    )
    monkeypatch.setattr(gopro_adapter_mod, "load_manifests", lambda **_kw: fake_bundle)
    with pytest.raises(ValueError, match="gopro_bridge_unavailable"):
        _ = GigaChatGoProAdapter("gopro-nobridge", {}, lambda: {})

    empty_bundle = SimpleNamespace(manifests=[])
    monkeypatch.setattr(gopro_adapter_mod, "load_manifests", lambda **_kw: empty_bundle)
    with pytest.raises(ValueError, match="gopro_manifest_unavailable"):
        _ = GigaChatGoProAdapter("gopro-missing", {"allow_base_url": "bad"}, lambda: {})
    with pytest.raises(ValueError, match="gopro_configuration_invalid"):
        _ = GigaChatGoProAdapter(
            "gopro-bad",
            {
                "base_url": "http://insecure.test",
                "idle_timeout_s": 10.0,
                "safety_cap_s": 60.0,
                "max_concurrent": 1,
                "allow_base_url": _ALLOW,
            },
            lambda: {},
        )


def test_adapter_validate_client_token_always_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Адаптер: validate_client_token всегда возвращает False (fail-closed)."""
    monkeypatch.setattr(gopro_adapter_mod, "load_manifests", lambda **_kw: SimpleNamespace(manifests=[]))
    adapter = GigaChatGoProAdapter(
        "gopro-test",
        {
            "base_url": _HOST,
            "idle_timeout_s": 60.0,
            "safety_cap_s": 1800.0,
            "max_concurrent": 2,
            "allow_base_url": _ALLOW,
        },
        lambda: {},
    )
    assert adapter.validate_client_token("any-token") is False
    assert adapter.validate_client_token("") is False


def test_build_gopro_request_body_too_large_and_validation(limits: GoProLimits) -> None:
    """Кодек опций: превышение max_body_bytes -> HTTP 413 request_too_large и валидация."""
    tiny = replace(limits, max_body_bytes=32)
    with pytest.raises(GoProRequestError) as err_413:
        _ = build_gopro_request(
            {"messages": [{"role": "user", "content": "достаточно длинный запрос для 413"}]},
            "GigaChat-4-708B-A41B",
            32768,
            tiny,
            safe_input_tokens=393216,
        )
    assert err_413.value.status == 413
    assert err_413.value.code == "request_too_large"

    with pytest.raises(GoProRequestError) as err_model:
        _ = build_gopro_request(
            {"messages": [{"role": "user", "content": "hi"}]},
            "   ",
            32768,
            limits,
            safe_input_tokens=393216,
        )
    assert err_model.value.status == 400


def test_limits_and_credentials_validation_edges(tmp_path: Path, limits: GoProLimits) -> None:
    """Лимиты и учётные данные: отказ при bool/неположительных значениях и неполном .env."""
    bad_cfg = _base_config()
    bad_cfg["max_body_bytes"] = True
    with pytest.raises(ValueError):
        _ = load_gopro_limits(bad_cfg)

    bad_float = _base_config()
    bad_float["token_timeout_s"] = 0.0
    with pytest.raises(ValueError):
        _ = load_gopro_limits(bad_float)

    bad_str = _base_config()
    bad_str["token_path"] = ""
    with pytest.raises(ValueError):
        _ = load_gopro_limits(bad_str)

    env_file = tmp_path / "corp.env"
    env_file.write_text("GIGACHAT_CORP_BASE_URL=https://evil.example\nGIGACHAT_CORP_USER=u\n", encoding="utf-8")
    creds = load_gopro_credentials(limits, _ALLOW, env={"BRIDGE_GIGACHAT_CORP_ENV_FILE": str(env_file)})
    assert creds.is_ready() is False
    issues = check_readiness(creds)
    assert len(issues) >= 1
    assert not check_readiness(GoProCredentials("prod", _HOST, "u", "secret-val"))
    assert "secret-val" not in repr(GoProCredentials("prod", _HOST, "u", "secret-val"))


def test_errors_mapping_and_censor_edges() -> None:
    """Ошибки: маркеры цензуры, коды 400/401/413/429/503, размеры и transport failure."""
    assert is_censor_marker("blacklist") is True
    assert is_censor_marker("response_filter") is True
    assert is_censor_marker("stop") is False
    assert upstream_response_filter("blocked").status_code == 502
    assert upstream_invalid_response("bad").code == "upstream_invalid_response"
    assert request_body_too_large(100, 50).status_code == 413
    assert response_body_too_large(100, 50).status_code == 502
    assert map_upstream_status(429, retry_after_s=7.0).retry_after_s == 7.0
    assert map_upstream_status(401).status_code == 502
    assert map_upstream_status(400).status_code == 400
    assert map_transport_failure(TimeoutError("slow")).status_code == 504
    assert presend_transport_error("down").status_code is None
    assert presend_concurrency_error().status_code is None
    assert "concurrency" in str(presend_concurrency_error()).lower()
