"""Регрессия: в stdlib-рантайме без PyYAML адаптер читает allow_base_url из JSON-сайдкара."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import adapters.gigachat_gopro_adapter as gopro_adapter_mod
from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from core.gopro_limits import load_gopro_limits

_HOST = "https://gigachat.sberdevices.ru"


def test_opener_timeout_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    from urllib.request import OpenerDirector
    from core import gopro_token_manager, gopro_transport
    from core.gopro_credentials import GoProCredentials

    raw = json.loads((Path(gopro_adapter_mod.__file__).with_name("gigachat_gopro_defaults.json")).read_text("utf-8"))
    raw["safety_cap_s"] = 1800.0
    limits = load_gopro_limits(raw)
    calls: list[float | None] = []

    def opener(ca_file: str | None = None, *, headers_timeout_s: float | None = None) -> OpenerDirector:
        _ = ca_file
        calls.append(headers_timeout_s)
        return OpenerDirector()

    monkeypatch.setattr(gopro_token_manager, "build_secure_opener", opener)
    monkeypatch.setattr(gopro_transport, "build_secure_opener", opener)
    credentials = GoProCredentials("prod", _HOST, "u", "k")
    manager = gopro_token_manager.GigaChatTokenManager(credentials, limits)
    _ = gopro_transport.GoProTransport(
        credentials, limits,
        [{"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443}],
        max_concurrent=1, idle_timeout_s=limits.safety_cap_s, token_manager=manager,
    )
    assert calls == [None, limits.safety_cap_s]


@pytest.mark.parametrize("case", ["wrapped", "reset", "etimedout"])
def test_open_failure_log_is_safe(case: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from urllib.error import URLError
    from urllib.request import OpenerDirector
    from core.backend_adapter import PreSendTransientError
    from core.gopro_credentials import GoProCredentials
    from core.gopro_transport import GoProTransport

    raw = json.loads(Path(gopro_adapter_mod.__file__).with_name("gigachat_gopro_defaults.json").read_text("utf-8"))
    raw["safety_cap_s"] = 1800.0
    limits = load_gopro_limits(raw)
    transport = GoProTransport(
        GoProCredentials("prod", _HOST, "u", "k"), limits,
        [{"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443}],
        max_concurrent=1, idle_timeout_s=limits.token_timeout_s,
    )
    class _ErrnoOnlyError(OSError):
        pass

    error: URLError | OSError
    if case == "wrapped":
        error = URLError(TimeoutError("Bearer SECRET-TOK\r\nINJECT"))
        expected = "err_type=URLError reason_type=TimeoutError errno=None is_timeout=True"
    elif case == "reset":
        error = ConnectionResetError(errno.ECONNRESET, "Basic c2VjcmV0\nBAD")
        expected = (
            "err_type=ConnectionResetError reason_type=none "
            f"errno={errno.ECONNRESET} is_timeout=False"
        )
    else:
        assert case == "etimedout"
        err = _ErrnoOnlyError("Basic c2VjcmV0\nBAD")
        err.errno = errno.ETIMEDOUT
        error = err
        expected = (
            "err_type=_ErrnoOnlyError reason_type=none "
            f"errno={errno.ETIMEDOUT} is_timeout=True"
        )

    def fail(_self: OpenerDirector, _request: object, timeout: float) -> None:
        assert timeout == limits.connect_timeout_s
        raise error

    monkeypatch.setattr(OpenerDirector, "open", fail)
    with pytest.raises(PreSendTransientError, match="gopro_connect_failed"):
        _ = transport._open_once(limits.chat_path, b"{}", "tok", "request_id", "")  # pyright: ignore[reportPrivateUsage]
    assert "gopro_open_failed " + expected in caplog.text
    assert not any(secret in caplog.text for secret in (
        "SECRET-TOK", "Bearer", "Basic", "c2VjcmV0", "INJECT", "BAD",
        "\r", "\r\n", "\nBAD", "request_id",
    ))
    assert len(caplog.text.splitlines()) == 1


def _catalog() -> dict[str, object]:
    return {"backends": {"gigachat-corp": {"kind": "gigachat_gopro", "base_url": _HOST}}, "models": []}


def test_adapter_reads_allowlist_from_sidecar_when_yaml_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """При пустом load_manifests (нет PyYAML) адаптер берёт allow_base_url из catalog.lock.json."""
    defaults_path = Path(gopro_adapter_mod.__file__).with_name("gigachat_gopro_defaults.json")
    defaults = json.loads(defaults_path.read_text(encoding="utf-8"))
    limits = load_gopro_limits({**defaults, "safety_cap_s": 1800.0})
    sidecar = tmp_path / "catalog.lock.json"
    sidecar.write_text(
        json.dumps(
            {
                "providers": {
                    "gigachat-corp": {
                        "allow_base_url": [
                            {"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443, "path_prefix": "/"}
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_CATALOG_LOCK", str(sidecar))
    monkeypatch.setattr(gopro_adapter_mod, "load_manifests", lambda **_kw: SimpleNamespace(manifests=[]))
    cfg: dict[str, object] = {
        "base_url": _HOST,
        "idle_timeout_s": limits.token_timeout_s,
        "safety_cap_s": limits.safety_cap_s,
        "max_concurrent": 4,
    }
    adapter = GigaChatGoProAdapter("gigachat-corp", cfg, _catalog)
    assert adapter.kind == "gigachat_gopro"
    with pytest.raises(ValueError, match="gopro_origin_denied"):
        _ = GigaChatGoProAdapter("gigachat-corp", {**cfg, "base_url": "https://evil.example.com"}, _catalog)
    with pytest.raises(ValueError, match="gopro_manifest_unavailable"):
        _ = GigaChatGoProAdapter("missing-in-sidecar", cfg, _catalog)


def test_adapter_resolves_list_format_fleet_models_and_reserve_order() -> None:
    """Адаптер читает list-формат models; отключённый cloudru отсутствует в маршрутах."""
    from adapters import ADAPTER_KINDS
    from core.fleet_compiler import compile_from_disk

    compiled = compile_from_disk(kinds=ADAPTER_KINDS)
    adapter = GigaChatGoProAdapter("gigachat-corp", {"base_url": _HOST}, lambda: compiled.fleet)
    model = next(x for x in compiled.fleet["models"] if x["id"] == "gigachat-4-708b-a41")
    assert model["backend"] == "gigachat-corp"
    assert "routing" not in model
    assert compiled.fleet["backends"]["cloudru"]["enabled"] is False
    resolved = adapter._model({"model": "gigachat-4-708b-a41"})  # pyright: ignore[reportPrivateUsage]
    assert resolved["backend"] == "gigachat-corp"
    assert resolved["upstream_model"] == "GigaChat-4-708B-A41B"
def test_adapter_resolves_rewritten_upstream_model_and_zero_canon_default() -> None:
    """Регрессия Bug 7/8: upstream_model после prepare_route_request и Zero-Canon без явного флага."""
    from adapters import ADAPTER_KINDS
    from core.fleet_compiler import compile_from_disk

    compiled = compile_from_disk(kinds=ADAPTER_KINDS)
    models_dict = {m["id"]: m for m in compiled.fleet["models"]}
    adapter = GigaChatGoProAdapter("gigachat-corp", {"base_url": _HOST}, lambda: {"models": models_dict})
    resolved = adapter._model({"model": "GigaChat-4-708B-A41B"})  # pyright: ignore[reportPrivateUsage]
    assert resolved["id"] == "gigachat-4-708b-a41"
    assert resolved["backend"] == "gigachat-corp"
    assert resolved["upstream_model"] == "GigaChat-4-708B-A41B"
    body = {"model": "GigaChat-4-708B-A41B", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 16}
    sid, sclass, _rid, canonical, _payload, _stream, transcoder, _requested = adapter._prepare(  # pyright: ignore[reportPrivateUsage]
        body, {"X-Review-Profile": "Zero-Canon"},
    )
    assert canonical == "gigachat-4-708b-a41"
    assert sclass == "zc" and sid.startswith("bridge-zc-")
    assert transcoder._model == "gigachat-4-708b-a41"  # pyright: ignore[reportPrivateUsage]
def test_resolve_ca_file_priority_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CA-бандл выбирается: явный путь -> env SSOT -> SSL_CERT_FILE -> fallback SSOT."""
    from core.gopro_limits import load_gopro_limits
    from core.gopro_token_manager import resolve_ca_file

    fb = tmp_path / "ca.pem"
    fb.write_text("dummy", encoding="utf-8")
    raw = json.loads((Path(__file__).resolve().parents[2] / "adapters" / "gigachat_gopro_defaults.json").read_text(encoding="utf-8"))
    raw["safety_cap_s"] = 1800.0
    raw["ca_file_fallbacks"] = [str(tmp_path / "missing.pem"), str(fb)]
    limits = load_gopro_limits(raw)

    monkeypatch.delenv(limits.ca_file_env, raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    assert resolve_ca_file(None, limits) == str(fb)

    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/ssl-cert.pem")
    assert resolve_ca_file(None, limits) == "/tmp/ssl-cert.pem"

    monkeypatch.setenv(limits.ca_file_env, "/tmp/bridge-ca.pem")
    assert resolve_ca_file(None, limits) == "/tmp/bridge-ca.pem"
    assert resolve_ca_file("/tmp/explicit.pem", limits) == "/tmp/explicit.pem"
